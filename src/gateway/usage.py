"""Counting tokens for a reply, whether or not the provider said how many there were."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any

Json = dict[str, Any]
TEXT_FIELDS = ("content", "reasoning", "reasoning_content", "refusal")


def estimate_tokens(text: str) -> int:
    """About four bytes to a token. A guess, and recorded as one."""
    return -(-len(text.encode()) // 4)


def prompt_text(payload: Json) -> str:
    """Everything in a request that the model reads, so that counts as prompt tokens."""
    parts = {k: v for k, v in payload.items() if k in {"messages", "tools", "response_format"}}
    return json.dumps(parts, ensure_ascii=False)


def most_prompt_tokens(payload: Json) -> int:
    """More tokens than the prompt can be: a token is at least one byte of it.

    The allowance covers the text a provider wraps around the messages. Real counts are three to
    five times lower, but a tokenizer for every model would be needed to say how much.
    """
    return len(prompt_text(payload).encode()) + 256


def has_output(chunk: Json) -> bool:
    """Does this chunk carry anything generated? The opening role-only chunk does not."""
    for choice in chunk.get("choices") or []:
        delta = choice.get("delta") or {}
        if delta.get("tool_calls") or any(delta.get(name) for name in TEXT_FIELDS):
            return True
    return False


@dataclass
class Tally:
    """What one reply used. A provider's own count wins over the estimate."""

    prompt: str  # from prompt_text
    _reported: tuple[int, int] | None = None
    _bytes: int = 0
    _pieces: int = 0
    _seen: bool = field(default=False)

    def add(self, reply: Json) -> None:
        """Take in a stream chunk or a whole reply."""
        self._seen = True
        usage = reply.get("usage")
        if isinstance(usage, dict) and isinstance(usage.get("completion_tokens"), int):
            self._reported = (int(usage.get("prompt_tokens") or 0), usage["completion_tokens"])
        for choice in reply.get("choices") or []:
            part = choice.get("delta") or choice.get("message") or {}
            text = "".join(part.get(name) or "" for name in TEXT_FIELDS)
            if part.get("tool_calls"):
                text += json.dumps(part["tool_calls"])
            if text:
                self._bytes += len(text.encode())
                self._pieces += 1

    @property
    def estimated(self) -> bool:
        return self._reported is None

    def tokens(self) -> tuple[int, int]:
        """(prompt, completion)."""
        if self._reported:
            return self._reported
        if not self._seen:
            return 0, 0
        prompt = estimate_tokens(self.prompt)
        # A stream sends at least one token per piece, so the pieces are a floor.
        return prompt, max(self._pieces, -(-self._bytes // 4))
