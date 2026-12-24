"""Scoring by code: 1 for a right answer, 0 for a wrong one.

An extraction needs every field right, because one wrong field buys the wrong thing.
"""

from __future__ import annotations

import json
import re
from typing import Any

NOT_COVERED = "the document doesn t seem to cover that"
MAX_ANSWER_WORDS = 30


def score(job: str, reply: str, expected: Any) -> int:
    if job == "shopping-extract":
        return int(_extraction(reply, expected))
    if job == "doc-qa":
        return int(_answer(reply, expected))
    raise ValueError(f"no scorer for {job}")


def _extraction(reply: str, expected: dict[str, Any]) -> bool:
    # Models often wrap JSON in a code fence. Any other text around it is a failure.
    text = re.sub(r"^```(?:json)?\s*|\s*```$", "", reply.strip())
    try:
        got = json.loads(text)
    except ValueError:
        return False
    if not isinstance(got, dict) or got.keys() != expected.keys():
        return False
    # True == 1 in Python, and a boolean is not a size.
    return all(got[k] == v and not isinstance(got[k], bool) for k, v in expected.items())


def _normalise(text: str) -> str:
    text = re.sub(r"(?<=\d),(?=\d)", "", text.lower())
    return " ".join(re.findall(r"[^\W_]+", text))


def _answer(reply: str, answers: list[str]) -> bool:
    """Right if a short reply contains an accepted answer as whole words.

    The length limit stops a model from scoring by copying out the passage.
    """
    said = _normalise(reply)
    refused = NOT_COVERED in said
    if not answers:
        return refused
    if refused or len(said.split()) > MAX_ANSWER_WORDS:
        return False
    return any(f" {_normalise(answer)} " in f" {said} " for answer in answers)
