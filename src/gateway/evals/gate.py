"""The release gate: does a change to the routing rules make answers worse?

    python -m gateway.evals.gate --old released.yaml --new config/gateway.yaml

Applies both sets of rules to the recorded replies and compares them case by case, without calling
anyone. It does so for private and public requests, with everything up, and again with the first
choice down, so that a bad fallback is found before it is needed.

"First choice down" is worked out for each set of rules on its own. Taking the same model away from
both would always block a fair swap, because only one of them relies on it.

Exit code 1 blocks the release. That happens unless the data shows that any drop is under 5 points.
"""

from __future__ import annotations

import argparse
import random
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from pydantic import ValidationError

from gateway.config import Config, DataClass, load_config
from gateway.evals.cases import MAX_TOKENS, SETTINGS, Case, load_cases
from gateway.evals.recordings import RECORDINGS, load

MARGIN = 0.05
RESAMPLES = 10_000
CLASSES: tuple[DataClass, ...] = ("private", "public")

Target = tuple[str, str]  # provider and its model ID: what was recorded, whatever we call it


@dataclass(frozen=True)
class Scenario:
    data_class: DataClass
    # Model: one model's quota is used up, the commonest outage on free plans. Provider: all of its
    # models are gone at once, which catches a fallback that stays with the same provider.
    down: Literal["nothing", "first model", "first provider"] = "nothing"

    def __str__(self) -> str:
        return f"{self.data_class}, {self.down} down"


SCENARIOS = [Scenario(c, d) for c in CLASSES for d in ("nothing", "first model", "first provider")]


@dataclass(frozen=True)
class Result:
    scenario: Scenario
    changed: int  # cases answered by a different model than before
    drop: float  # positive is worse
    worst_drop: float  # the bad end of the 95% interval
    drop_by_job: dict[str, float]

    @property
    def passed(self) -> bool:
        # The interval covers all cases together. One job must not hide behind the other, but half
        # the cases are too few for an interval of their own, so there the plain average counts.
        return self.worst_drop < MARGIN and all(d < MARGIN for d in self.drop_by_job.values())


class NotRecorded(Exception):
    def __init__(self, missing: dict[Target, int]) -> None:
        super().__init__("replies are missing")
        self.missing = missing


def answers(config: Config, case: Case, scenario: Scenario) -> Target | None:
    """Which model answers this case, or None if the gateway would refuse it."""
    names = config.models_for(case.job, case.features, scenario.data_class) or ()
    models = [
        config.models[n] for n in names if config.can_serve(n, frozenset(SETTINGS), MAX_TOKENS)
    ]
    if models and scenario.down == "first model":
        models = [m for m in models if (m.provider, m.id) != (models[0].provider, models[0].id)]
    elif models and scenario.down == "first provider":
        models = [m for m in models if m.provider != models[0].provider]
    return (models[0].provider, models[0].id) if models else None


def compare(
    old: Config | None, new: Config, cases: Sequence[Case], folder: Path = RECORDINGS
) -> list[Result]:
    recorded: dict[Target, dict[str, int]] = {}
    missing: dict[Target, set[str]] = {}

    def score(target: Target | None, case: Case) -> int:
        if target is None:
            return 0  # a refused call helps nobody
        if target not in recorded:
            rows = load(*target, cases, folder)
            recorded[target] = {case_id: row.score for case_id, row in rows.items()}
        if case.id not in recorded[target]:
            missing.setdefault(target, set()).add(case.id)
        return recorded[target].get(case.id, 0)

    results = []
    for scenario in SCENARIOS:
        normal = Scenario(scenario.data_class)
        changes: list[int] = []
        changed = 0
        for case in cases:
            after = answers(new, case, scenario)
            before = answers(old, case, scenario) if old else None
            if after and not before:
                # Newly answered. A wrong answer is no better than the refusal it replaces, so
                # hold it to what callers get on a normal day.
                before = (answers(old, case, normal) if old else None) or answers(new, case, normal)
            if after == before:
                changes.append(0)  # nothing to look up: the same model gives the same answer
                continue
            changed += 1
            changes.append(score(after, case) - score(before, case))
        by_job: dict[str, list[int]] = {}
        for case, change in zip(cases, changes, strict=True):
            by_job.setdefault(case.job, []).append(change)
        results.append(
            Result(
                scenario=scenario,
                changed=changed,
                drop=-_mean(changes),
                worst_drop=-_low_end(changes),
                drop_by_job={job: -_mean(values) for job, values in by_job.items()},
            )
        )
    if missing:
        raise NotRecorded({target: len(ids) for target, ids in missing.items()})
    return results


def _mean(values: Sequence[float]) -> float:
    return sum(values) / len(values)


def _low_end(changes: Sequence[int]) -> float:
    """The lower end of a 95% interval for the average change, by paired bootstrap.

    Each resample draws whole cases, so a case's old and new score stay together. The seed is fixed:
    the same data must always give the same verdict.
    """
    if not any(changes):
        return 0.0
    rng = random.Random(0)
    n = len(changes)
    means = sorted(sum(rng.choices(changes, k=n)) / n for _ in range(RESAMPLES))
    return means[int(RESAMPLES * 0.025)]


def report(results: Sequence[Result], cases: Sequence[Case]) -> str:
    passed = all(r.passed for r in results)
    lines = [
        f"## Release gate: {'PASSED' if passed else 'BLOCKED'}",
        "",
        "Points out of 100. A positive drop is worse. A row fails unless its worst likely drop is "
        "under 5 points, and the average drop in each job is too.",
        "",
        "| Requests | Cases rerouted | Drop | Worst likely drop | Drop by job | |",
        "|---|---|---|---|---|---|",
    ]
    for r in results:
        jobs = ", ".join(f"{job} {_points(drop)}" for job, drop in sorted(r.drop_by_job.items()))
        lines.append(
            f"| {r.scenario} | {r.changed}/{len(cases)} | {_points(r.drop)} | "
            f"{_points(r.worst_drop)} | {jobs} | {'ok' if r.passed else '**fails**'} |"
        )
    unchecked = sum(not case.reviewed for case in cases)
    if unchecked:
        lines += ["", f"{unchecked} of {len(cases)} cases have not been checked by a person yet."]
    return "\n".join(lines)


def _points(share: float) -> str:
    return f"{share * 100 + 0:.1f}"  # + 0 turns -0.0 into 0.0


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--old", type=Path, help="the released config; leave out for a first release"
    )
    parser.add_argument("--new", type=Path, default=Path("config/gateway.yaml"))
    parser.add_argument("--recordings", type=Path, default=RECORDINGS)
    args = parser.parse_args(argv)
    cases = load_cases()
    try:
        old = load_config(args.old) if args.old else None
        results = compare(old, load_config(args.new), cases, args.recordings)
    except ValidationError as exc:
        print(f"## Release gate: BLOCKED\n\nA config is not valid:\n\n{exc}")
        return 1
    except NotRecorded as exc:
        print("## Release gate: BLOCKED\n\nThe change needs replies that are not recorded yet:\n")
        for (provider, model_id), count in sorted(exc.missing.items()):
            print(f"- {provider}, {model_id}: {count} cases")
        return 1
    print(report(results, cases))
    return 0 if all(r.passed for r in results) else 1


if __name__ == "__main__":
    sys.exit(main())
