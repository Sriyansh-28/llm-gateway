"""Run every case once per model and save the replies.

    python -m gateway.evals.record              # every model the evaluated routes use
    python -m gateway.evals.record --limit 3    # a quick check

Stops a model when its free quota for the day is used. The next run carries on from there.
"""

from __future__ import annotations

import argparse
import asyncio
import time
from datetime import UTC, datetime
from pathlib import Path

from gateway.config import Config, load_config
from gateway.evals.cases import SETTINGS, Case, load_cases
from gateway.evals.recordings import RECORDINGS, Recording, load, save
from gateway.evals.score import score
from gateway.providers.base import Failure, ProviderError
from gateway.providers.openai_api import OpenAIProvider
from gateway.proxy import build_providers

GIVE_UP_AFTER = 5  # failures in a row


def evaluated_models(config: Config, cases: list[Case]) -> list[str]:
    jobs = {case.job for case in cases}
    return sorted({m for job in jobs for rule in config.routes[job] for m in rule.models})


async def record_model(
    config: Config,
    name: str,
    provider: OpenAIProvider,
    cases: list[Case],
    folder: Path = RECORDINGS,
    limit: int | None = None,
) -> str:
    """Returns why it stopped."""
    model = config.models[name]
    done = load(model.provider, model.id, cases, folder)
    pause = 60 / config.providers[model.provider].requests_per_minute
    todo = [case for case in cases if case.id not in done][:limit]
    failures = 0
    while todo:
        case = todo[0]
        started = time.perf_counter()
        try:
            reply = await provider.complete(
                model.id,
                case.payload,
                connect_s=config.timeouts.connect_s,
                total_s=config.timeouts.total_s,
            )
        except ProviderError as exc:
            if exc.failure is Failure.QUOTA_USED_UP:
                return "today's free quota is used"
            if exc.failure in {Failure.REFUSED_KEY, Failure.MODEL_GONE}:
                return f"stopped: {exc.failure} (status {exc.status})"
            failures += 1
            if failures == GIVE_UP_AFTER:
                return f"stopped after {failures} failures in a row, the last was {exc.failure}"
            await asyncio.sleep(max(pause, exc.retry_after or 0))
            continue
        failures = 0
        todo.pop(0)
        choice, usage = reply["choices"][0], reply.get("usage") or {}
        text = choice["message"].get("content") or ""
        done[case.id] = Recording(
            case_id=case.id,
            provider=model.provider,
            model_id=model.id,
            model_reported=reply.get("model"),
            reply=text,
            finish_reason=choice.get("finish_reason"),
            score=score(case.job, text, case.expected),
            prompt_tokens=usage.get("prompt_tokens"),
            completion_tokens=usage.get("completion_tokens"),
            latency_ms=round((time.perf_counter() - started) * 1000),
            recorded_at=datetime.now(UTC).isoformat(timespec="seconds"),
            settings=SETTINGS,
            fingerprint=case.fingerprint,
        )
        save(
            model.provider, model.id, done.values(), folder
        )  # after every reply, so a crash loses nothing
        await asyncio.sleep(pause)
    return "complete" if len(done) == len(cases) else "reached --limit"


async def main(limit: int | None) -> None:
    config = load_config(Path("config/gateway.yaml"))
    cases = load_cases()
    providers = build_providers(config)
    names = evaluated_models(config, cases)
    ready = [n for n in names if config.models[n].provider in providers]
    results = await asyncio.gather(
        *(
            record_model(config, n, providers[config.models[n].provider], cases, limit=limit)
            for n in ready
        )
    )
    reasons = dict(zip(ready, results, strict=True))
    print("| Model | Recorded | Status |\n|---|---|---|")
    for name in names:
        model = config.models[name]
        count = len(load(model.provider, model.id, cases))
        print(f"| {name} | {count}/{len(cases)} | {reasons.get(name, 'no key')} |")
    for provider in providers.values():
        await provider.aclose()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--limit", type=int, help="new cases per model")
    asyncio.run(main(parser.parse_args().limit))
