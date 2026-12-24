"""One chat call, from the checked request to the reply."""

from __future__ import annotations

import asyncio
import logging
import time
import uuid
from collections.abc import AsyncGenerator, AsyncIterator, Awaitable, Callable
from dataclasses import dataclass
from typing import Any

import anyio
from anyio import to_thread
from fastapi.responses import JSONResponse
from starlette.responses import Response

from gateway import sse
from gateway.auth import ApiKey
from gateway.chat import ChatRequest
from gateway.config import Config, DataClass
from gateway.errors import GatewayError
from gateway.ledger import BudgetRefused, Ledger, Outcome, refusal_code
from gateway.logs import request_id_var
from gateway.providers.base import Failure, ProviderError
from gateway.providers.fake import FakeTransport
from gateway.providers.openai_api import OpenAIProvider
from gateway.reliability import Attempts, Health, first_success
from gateway.settings import secret_from_env
from gateway.usage import Tally, has_output, most_prompt_tokens, prompt_text

log = logging.getLogger("gateway.proxy")
Json = dict[str, Any]


def build_providers(config: Config) -> dict[str, OpenAIProvider]:
    """Only providers that can be called: a real one without a key is left out."""
    built = {}
    for name, provider in config.providers.items():
        transport = None
        if provider.kind == "fake":
            transport = FakeTransport(
                {m.id: m.fake for m in config.models.values() if m.provider == name}
            )
        key = secret_from_env(provider.api_key_env) if provider.api_key_env else ""
        if provider.kind == "openai" and not key:
            log.warning("provider has no key", extra={"fields": {"provider": name}})
            continue
        built[name] = OpenAIProvider(
            name,
            provider.base_url,
            key,
            max_tokens_field=provider.max_tokens_field,
            extra_body=provider.extra_body,
            transport=transport,
        )
    return built


def public_error(exc: ProviderError) -> GatewayError:
    """What the caller is told. Only a complaint about their own request is passed on verbatim."""
    if exc.failure is Failure.BAD_REQUEST:
        return GatewayError(400, exc.message, code="provider_rejected_request")
    if exc.failure in {Failure.RATE_LIMITED, Failure.QUOTA_USED_UP}:
        headers = {"Retry-After": str(int(exc.retry_after) + 1)} if exc.retry_after else {}
        message = "The provider's rate limit is reached. Try again shortly."
        if exc.failure is Failure.QUOTA_USED_UP:
            message = "The provider's quota for the day is used up."
            headers["x-should-retry"] = "false"  # the OpenAI SDK would otherwise retry at once
        return GatewayError(
            429, message, code=exc.failure, type_="rate_limit_error", headers=headers
        )
    if exc.failure is Failure.CIRCUIT_OPEN:
        return GatewayError(
            503, "Every model for this request is failing. Try again shortly.",
            code="no_provider_available", type_="server_error",
        )  # fmt: skip
    status = 504 if exc.failure.endswith("timeout") else 502
    return GatewayError(
        status, f"The provider failed: {exc.failure}.", code=exc.failure, type_="server_error"
    )


def _budget_error(refused: BudgetRefused) -> GatewayError:
    def show(amount: int) -> str:
        return f"${amount / 1e9:.6f}" if refused.unit == "cost" else str(amount)

    message = (
        f"This key's daily {refused.unit} limit is {show(refused.limit)}. "
        f"{show(refused.used)} is used, {show(refused.held)} is held by calls in progress, "
        f"and this call could need {show(refused.needed)}."
    )
    # When the budget is only held, trying again soon can work. Otherwise it cannot before tomorrow.
    headers = {"Retry-After": "2"} if refused.only_held else {"x-should-retry": "false"}
    return GatewayError(
        429, message, code=refusal_code(refused), type_="insufficient_quota", headers=headers
    )


class Call:
    """Follows one call so that it is always recorded, exactly once."""

    def __init__(self, ledger: Ledger, call_id: uuid.UUID, tally: Tally) -> None:
        self._ledger = ledger
        self._id = call_id
        self._started = time.perf_counter()
        self._closed = False
        self.tally = tally
        self.outcome = Outcome()
        self.attempts = Attempts(self.outcome.attempts)

    def _ms(self) -> int:
        return round((time.perf_counter() - self._started) * 1000)

    def first_token(self) -> None:
        self.outcome.first_token_ms = self._ms()

    def failed(self, code: str) -> None:
        self.outcome.status, self.outcome.error_code = "error", code

    async def close(self, config: Config) -> None:
        if self._closed:
            return
        self._closed = True
        out = self.outcome
        out.total_ms = self._ms()
        out.prompt_tokens, out.completion_tokens = self.tally.tokens()
        out.usage_estimated = self.tally.estimated
        if out.model:
            price = config.models[out.model].price
            out.cost_nusd = price.nusd(out.prompt_tokens, out.completion_tokens)
        with anyio.CancelScope(shield=True):
            await to_thread.run_sync(self._ledger.close_or_log, self._id, out)
        log.info("call", extra={"fields": {"call_id": self._id, **vars(out)}})


class Gateway:
    def __init__(self, config: Config, ledger: Ledger) -> None:
        self.config = config
        self.ledger = ledger
        self.providers = build_providers(config)
        self.health = Health(config)

    async def aclose(self) -> None:
        for provider in self.providers.values():
            await provider.aclose()

    def candidates(self, request: ChatRequest) -> list[str]:
        """The models that can take this request, in the order to try them."""
        names = self.config.models_for(request.model, request.features, "public")
        if names is None:
            raise GatewayError(
                404, f"There is no model or route called '{request.model}'.",
                code="model_not_found", param="model",
            )  # fmt: skip
        able = [n for n in names if self.config.can_serve(n, request.used, max_tokens=1)]
        if not able:
            # Report what the first choice lacks: that is the model the caller expected.
            missing = sorted(request.used - self.config.models[names[0]].supports)
            missing = missing or sorted(request.used)
            raise GatewayError(
                400,
                f"No model on '{request.model}' supports this combination of settings. "
                f"{names[0]} does not support: {', '.join(missing)}.",
                code="unsupported_parameter",
                param=missing[0],
            )
        limit = request.max_tokens or self.config.default_max_tokens
        roomy = [n for n in able if self.config.can_serve(n, request.used, limit)]
        if not roomy:
            most = max(self.config.models[n].max_output for n in able)
            raise GatewayError(
                400, f"The output limit is {limit} tokens, but '{request.model}' allows {most}.",
                code="invalid_value", param="max_tokens",
            )  # fmt: skip
        allowed = [n for n in roomy if self.config.may_receive(n, request.data_class)]
        if not allowed:
            providers = ", ".join(sorted({self.config.models[n].provider for n in roomy}))
            raise GatewayError(
                403,
                f"This request is private, and {providers} may use what it is sent. "
                "If the content is public, send the header 'X-Data-Class: public'.",
                code="data_policy",
                param="X-Data-Class",
            )
        ready = [n for n in allowed if self.config.models[n].provider in self.providers]
        if not ready:
            raise GatewayError(
                503, f"No provider for '{request.model}' is set up on this gateway.",
                code="no_provider_available", type_="server_error",
            )  # fmt: skip
        return ready

    def _others_may_use_content(self, request: ChatRequest) -> bool:
        names = self.config.models_for(request.model, request.features, "public") or ()
        return not all(self.config.may_receive(n, "private") for n in names)

    async def chat(self, request: ChatRequest, key: ApiKey) -> Response:
        candidates = self.candidates(request)
        call_id = await self._reserve(request, candidates, key)
        payload = request.payload(self.config.default_max_tokens)
        call = Call(self.ledger, call_id, Tally(prompt_text(payload)))
        try:
            if request.stream:
                return await self._stream(request, candidates, call)
            return await self._complete(request, candidates, call)
        except ProviderError as exc:
            error = public_error(exc)
            if request.data_class == "private" and self._others_may_use_content(request):
                error.message += " Other providers were not tried, because this request is private."
            call.failed(error.code)
            await call.close(self.config)
            raise error from exc
        except BaseException:
            call.failed("internal_error")
            await call.close(self.config)
            raise

    async def _reserve(self, request: ChatRequest, names: list[str], key: ApiKey) -> uuid.UUID:
        """Reserve the most this call could use, at the price of its dearest candidate."""
        prompt = most_prompt_tokens(request.payload(self.config.default_max_tokens))
        output = request.max_tokens or self.config.default_max_tokens
        cost = max(self.config.models[n].price.nusd(prompt, output) for n in names)
        try:
            return await to_thread.run_sync(
                lambda: self.ledger.open(
                    request_id=request_id_var.get() or "",
                    key_id=key.id,
                    asked_for=request.model,
                    stream=request.stream,
                    data_class=request.data_class,
                    tokens=prompt + output,
                    cost_nusd=cost,
                    ttl_s=self.config.timeouts.reservation_s,
                )
            )
        except BudgetRefused as refused:
            raise _budget_error(refused) from refused

    async def _first_success[T](
        self,
        names: list[str],
        data_class: DataClass,
        call: Call,
        attempt: Callable[[OpenAIProvider, str, float], Awaitable[T]],
    ) -> tuple[str, T]:
        """`attempt` gets the provider, its model ID and the time by which the reply must end."""
        timeouts = self.config.timeouts
        deadline = time.monotonic() + timeouts.request_s

        async def one_try(name: str) -> T:
            model = self.config.models[name]
            if not self.config.may_receive(name, data_class):
                # `candidates` has already seen to this. It is checked again at the last moment
                # because a mistake here cannot be taken back.
                raise RuntimeError(f"private request about to be sent to {name}")
            reply_by = min(deadline, time.monotonic() + timeouts.total_s)
            return await attempt(self.providers[model.provider], model.id, reply_by)

        return await first_success(
            names,
            one_try,
            health=self.health,
            retries=self.config.retries,
            deadline=deadline,
            attempts=call.attempts,
        )

    async def _complete(self, request: ChatRequest, names: list[str], call: Call) -> Response:
        payload = request.payload(self.config.default_max_tokens)

        async def attempt(provider: OpenAIProvider, model_id: str, reply_by: float) -> Json:
            limit = reply_by - time.monotonic()
            return await provider.complete(
                model_id, payload, connect_s=self.config.timeouts.connect_s, total_s=limit
            )

        name, reply = await self._first_success(names, request.data_class, call, attempt)
        self.health.succeeded(name)
        call.outcome.model = name
        call.tally.add(reply)
        call.outcome.status = "ok"
        await call.close(self.config)
        return JSONResponse({**reply, "model": name}, headers=self._headers(name, call))

    async def _stream(self, request: ChatRequest, names: list[str], call: Call) -> Response:
        payload = request.payload(self.config.default_max_tokens)
        timeouts = self.config.timeouts

        async def attempt(provider: OpenAIProvider, model_id: str, reply_by: float) -> _Started:
            chunks = provider.stream(model_id, payload, connect_s=timeouts.connect_s)
            token_by = min(reply_by, time.monotonic() + timeouts.first_token_s)
            try:
                return _Started(await _until_first_token(chunks, token_by), chunks, reply_by)
            except BaseException:
                await chunks.aclose()
                raise

        # The HTTP status waits for real output, so an early failure is a real error status.
        name, started = await self._first_success(names, request.data_class, call, attempt)
        call.outcome.model = name
        call.first_token()
        for chunk in started.held:  # counted now, in case the caller has already left
            call.tally.add(chunk)

        async def on_close() -> None:
            await started.chunks.aclose()
            if call.outcome.status == "disconnected":
                self.health.abandoned(name)
                call.attempts.end_last("disconnected")
            await call.close(self.config)

        return sse.EventStream(
            self._relay(started, name, request, call),
            on_close,
            max_seconds=timeouts.total_s + 5,
            headers=self._headers(name, call),
        )

    async def _relay(
        self,
        started: _Started,
        name: str,
        request: ChatRequest,
        call: Call,
    ) -> AsyncIterator[bytes]:
        def outgoing(chunk: Json) -> bytes | None:
            chunk = {**chunk, "model": name}
            if not request.include_usage:
                # The gateway always asks for usage, but this caller did not.
                chunk.pop("usage", None)
                if not chunk.get("choices"):
                    return None
            return sse.event(chunk)

        for early in started.held:
            if data := outgoing(early):
                yield data
        try:
            while chunk := await _next_before(started.chunks, started.reply_by):
                call.tally.add(chunk)
                if data := outgoing(chunk):
                    yield data
        except ProviderError as exc:
            # The caller already has part of this answer, so another model must not finish it.
            self.health.failed(name, exc)
            call.attempts.end_last(exc.failure)
            error = public_error(exc)
            call.failed(error.code)
            yield sse.event(error.body())
            return
        self.health.succeeded(name)
        call.attempts.end_last("ok")
        call.outcome.status = "ok"
        yield sse.DONE

    @staticmethod
    def _headers(name: str, call: Call) -> dict[str, str]:
        return {"X-Gateway-Model": name, "X-Gateway-Tries": str(len(call.outcome.attempts))}


@dataclass
class _Started:
    """A stream whose first token has arrived. Nothing has been sent to the caller yet."""

    held: list[Json]
    chunks: AsyncGenerator[Json]
    reply_by: float


async def _until_first_token(chunks: AsyncGenerator[Json], token_by: float) -> list[Json]:
    held = []
    while chunk := await _next_before(chunks, token_by, Failure.FIRST_TOKEN_TIMEOUT):
        held.append(chunk)
        if has_output(chunk):
            break
    return held


async def _next_before(
    chunks: AsyncGenerator[Json], deadline: float, failure: Failure = Failure.TOTAL_TIMEOUT
) -> Json | None:
    """The next chunk, or None at the end."""
    try:
        async with asyncio.timeout(deadline - time.monotonic()):
            return await anext(chunks, None)
    except TimeoutError as exc:
        raise ProviderError(failure, "the reply took too long") from exc
