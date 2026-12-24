"""The routing config, checked at startup.

`Config.models_for` and `Config.can_serve` decide which models may answer a request, and in what
order. The gateway and the release gate both call them, so the gate tests the rules that really run.
"""

from __future__ import annotations

import math
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Annotated, Any, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, model_validator

# Every optional setting the gateway knows. A model lists the ones it supports.
SETTINGS = frozenset(
    {
        "temperature",
        "top_p",
        "stop",
        "seed",
        "response_format",
        "tools",
        "tool_choice",
        "parallel_tool_calls",
        "presence_penalty",
        "frequency_penalty",
        "logit_bias",
        "logprobs",
        "top_logprobs",
        "reasoning_effort",
        "user",
        "messages.name",
    }
)

# Every request is private unless the caller marks it public.
DataClass = Literal["private", "public"]

Seconds = Annotated[float, Field(gt=0, le=600)]


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class Timeouts(Strict):
    connect_s: Seconds
    first_token_s: Seconds  # streaming only: a whole reply gives no earlier sign of life
    total_s: Seconds  # one reply from one model
    request_s: Seconds  # everything, including retries and other models
    # A reservation outlives the longest possible call by this much. If one expired while its call
    # was still running, its budget could be spent twice.
    reservation_margin_s: Seconds = 30

    @property
    def reservation_s(self) -> float:
        return self.request_s + self.total_s + self.reservation_margin_s


class Retries(Strict):
    tries_per_model: int = Field(default=2, ge=1, le=5)
    backoff_s: float = Field(default=0.25, ge=0)
    backoff_max_s: float = Field(default=4, ge=0)
    max_wait_s: float = Field(default=30, ge=0)  # the longest wait for a rate limit to pass
    unknown_limit_wait_s: float = Field(default=5, gt=0)  # for a 429 that does not say
    breaker_failures: int = Field(default=5, ge=1)
    breaker_cooldown_s: float = Field(default=30, gt=0)


class FakeReply(Strict):
    """What the fake provider does for one call. See providers/fake.py."""

    text: str = "A fake reply."
    status: int = 200
    headers: dict[str, str] = {}
    body: dict[str, Any] | None = None
    connect_s: float = 0
    first_token_s: float = 0
    per_token_s: float = 0
    cut_after: int | None = None
    error_after: int | None = None
    report_usage: bool = True


class Terms(Strict):
    """Where a provider says what it does with submitted content, and when that was last read."""

    url: str = Field(pattern=r"^https://")
    read_on: date


class Provider(Strict):
    kind: Literal["openai", "fake"] = "openai"
    base_url: str = "http://fake"
    api_key_env: str | None = None
    max_tokens_field: Literal["max_tokens", "max_completion_tokens"] = "max_tokens"
    extra_body: dict[str, Any] = {}
    # The free plan's limit. Only the recorder paces itself by it; the gateway reacts to 429s.
    requests_per_minute: float = Field(default=60, gt=0)
    limits_shared_by: Literal["model", "provider"] = "model"
    # May the provider train on, review or otherwise use what is sent to it? If so it only gets
    # public requests. A real provider has no default here: someone has to read the terms.
    may_use_content: bool | None = None
    terms: Terms | None = None

    @model_validator(mode="after")
    def _real_providers_need_a_url_and_a_key(self) -> Provider:
        if self.kind == "openai" and not (
            self.api_key_env and self.base_url.startswith(("https://", "http://127.0.0.1"))
        ):
            raise ValueError("needs an https base_url and an api_key_env")
        if self.kind == "openai" and (self.may_use_content is None or self.terms is None):
            raise ValueError("needs may_use_content and the terms it comes from")
        return self


class Price(Strict):
    """Dollars per million tokens."""

    input: float = Field(ge=0)
    output: float = Field(ge=0)

    def nusd(self, prompt_tokens: int, completion_tokens: int) -> int:
        """Cost in billionths of a dollar, rounded up. $1 per million tokens is 1000 a token."""
        cost = prompt_tokens * self.input * 1000 + completion_tokens * self.output * 1000
        return math.ceil(round(cost, 6))


class Model(Strict):
    provider: str
    id: str
    context: int = Field(gt=0)
    max_output: int = Field(gt=0)
    price: Price
    supports: frozenset[str]
    fake: FakeReply = FakeReply()

    @model_validator(mode="after")
    def _known_settings(self) -> Model:
        if unknown := self.supports - SETTINGS:
            raise ValueError(f"unknown settings in supports: {sorted(unknown)}")
        return self


class When(Strict):
    """Conditions on a rule. All that are set must hold."""

    max_input_chars: int | None = None
    json_output: bool | None = None

    def matches(self, features: Features) -> bool:
        if self.max_input_chars is not None and features.input_chars > self.max_input_chars:
            return False
        return self.json_output is None or self.json_output == features.json_output


class Rule(Strict):
    when: When = When()
    models: tuple[str, ...] = Field(min_length=1)


@dataclass(frozen=True)
class Features:
    """What a rule may look at."""

    input_chars: int
    json_output: bool = False

    @classmethod
    def of(cls, messages: list[dict[str, Any]], settings: Mapping[str, Any]) -> Features:
        chars = 0
        for message in messages:
            content = message.get("content")
            if isinstance(content, str):
                chars += len(content)
            elif isinstance(content, list):
                chars += sum(len(part.get("text", "")) for part in content)
        wanted = (settings.get("response_format") or {}).get("type", "text")
        return cls(input_chars=chars, json_output=wanted != "text")


class Config(Strict):
    default_max_tokens: int = Field(gt=0)
    timeouts: Timeouts
    retries: Retries = Retries()
    providers: dict[str, Provider]
    models: dict[str, Model]
    routes: dict[str, tuple[Rule, ...]]

    @model_validator(mode="after")
    def _names_resolve(self) -> Config:
        for name, model in self.models.items():
            if model.provider not in self.providers:
                raise ValueError(f"model {name} names an unknown provider: {model.provider}")
        for name, rules in self.routes.items():
            if name in self.models:
                raise ValueError(f"{name} is both a route and a model")
            for rule in rules:
                if missing := [m for m in rule.models if m not in self.models]:
                    raise ValueError(f"route {name} names unknown models: {missing}")
            if not rules or rules[-1].when != When():
                raise ValueError(f"the last rule of route {name} must match everything")
            if self._mixes_fake_and_real(rules):
                raise ValueError(f"route {name} mixes fake and real models")
        return self

    def _mixes_fake_and_real(self, rules: tuple[Rule, ...]) -> bool:
        kinds = {self.provider_of(m).kind for rule in rules for m in rule.models}
        return len(kinds) > 1

    def may_receive(self, model: str, data_class: DataClass) -> bool:
        return data_class == "public" or not self.provider_of(model).may_use_content

    def can_serve(self, model: str, used: frozenset[str], max_tokens: int) -> bool:
        """Does the model support these settings and this much output?"""
        return used <= self.models[model].supports and max_tokens <= self.models[model].max_output

    def provider_of(self, model: str) -> Provider:
        return self.providers[self.models[model].provider]

    def models_for(
        self, name: str, features: Features, data_class: DataClass
    ) -> tuple[str, ...] | None:
        """The models to try, in order.

        None if there is no such route or model. Empty if none of them may receive the request.
        """
        rules = (Rule(models=(name,)),) if name in self.models else self.routes.get(name, ())
        for rule in rules:
            if rule.when.matches(features):
                return tuple(m for m in rule.models if self.may_receive(m, data_class))
        return None


def parse_config(text: str) -> Config:
    return Config.model_validate(yaml.safe_load(text))


def load_config(path: Path) -> Config:
    return parse_config(path.read_text(encoding="utf-8"))
