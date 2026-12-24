"""The cases, and the exact request each one becomes."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from functools import cached_property
from pathlib import Path
from typing import Any

from gateway.config import Features

Json = dict[str, Any]
EVALS = Path("evals")
SETTINGS: Json = {"temperature": 0}
MAX_TOKENS = 1024


@dataclass(frozen=True)
class Case:
    id: str
    job: str  # also the name of the route that serves it
    messages: list[Json]
    expected: Any
    reviewed: bool

    @property
    def payload(self) -> Json:
        return {"messages": self.messages, **SETTINGS, "max_tokens": MAX_TOKENS}

    @property
    def features(self) -> Features:
        return Features.of(self.messages, SETTINGS)

    @cached_property
    def fingerprint(self) -> str:
        """Changes with the prompt, the case text or the settings, which makes a recording stale."""
        canonical = json.dumps(self.payload, sort_keys=True, ensure_ascii=False)
        return hashlib.sha256(canonical.encode()).hexdigest()[:16]


def load_cases(root: Path = EVALS) -> list[Case]:
    prompts = {p.stem: p.read_text(encoding="utf-8").strip() for p in root.glob("prompts/*.txt")}
    passages = json.loads((root / "cases/passages.json").read_text(encoding="utf-8"))
    cases = []
    for path in sorted(root.glob("cases/*.jsonl")):
        for line in path.read_text(encoding="utf-8").splitlines():
            row = json.loads(line)
            if row["job"] == "shopping-extract":
                question, expected = row["request"], row["expected"]
            else:
                question = f"Passage:\n{passages[row['passage']]}\n\nQuestion: {row['question']}"
                expected = row["answers"]
            messages = [
                {"role": "system", "content": prompts[row["job"]]},
                {"role": "user", "content": question},
            ]
            cases.append(Case(row["id"], row["job"], messages, expected, row["reviewed"]))
    return cases
