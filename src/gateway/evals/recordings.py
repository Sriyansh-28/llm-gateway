"""Recorded replies: one JSONL file per provider and model ID, one line per case."""

from __future__ import annotations

import json
import re
from collections.abc import Iterable
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from gateway.evals.cases import EVALS, Case
from gateway.evals.score import score

RECORDINGS = EVALS / "recordings"


@dataclass(frozen=True)
class Recording:
    case_id: str
    provider: str
    model_id: str  # what the provider was asked for
    model_reported: str | None  # what the provider says answered
    reply: str
    finish_reason: str | None
    score: int
    prompt_tokens: int | None
    completion_tokens: int | None
    latency_ms: int
    recorded_at: str
    settings: dict[str, Any]
    fingerprint: str


def path_for(provider: str, model_id: str, folder: Path = RECORDINGS) -> Path:
    """Named after what was called, not our name for it, so changing a model keeps the old file."""
    return folder / (re.sub(r"[^A-Za-z0-9.-]+", "_", f"{provider}_{model_id}") + ".jsonl")


def load(
    provider: str, model_id: str, cases: Iterable[Case], folder: Path = RECORDINGS
) -> dict[str, Recording]:
    """The recordings that still match their case, by case ID.

    Scores are worked out again from the saved reply. A mismatch means the scorer changed or the
    file was edited, and either way the saved number cannot be trusted.
    """
    path = path_for(provider, model_id, folder)
    if not path.exists():
        return {}
    by_id = {case.id: case for case in cases}
    found = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        row = Recording(**json.loads(line))
        if (row.provider, row.model_id) != (provider, model_id):
            raise ValueError(f"{path.name} holds replies from another model: {row.model_id}")
        case = by_id.get(row.case_id)
        if not case or row.fingerprint != case.fingerprint:
            continue
        if row.score != score(case.job, row.reply, case.expected):
            raise ValueError(f"{path.name}: the saved score of {row.case_id} does not match")
        found[row.case_id] = row
    return found


def save(
    provider: str, model_id: str, rows: Iterable[Recording], folder: Path = RECORDINGS
) -> None:
    path = path_for(provider, model_id, folder)
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = [json.dumps(asdict(r), ensure_ascii=False) for r in sorted(rows, key=_case_id)]
    path.write_text("".join(line + "\n" for line in lines), encoding="utf-8", newline="\n")


def _case_id(row: Recording) -> str:
    return row.case_id
