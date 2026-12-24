import json
from collections import Counter
from dataclasses import replace
from pathlib import Path

import pytest
from conftest import TEST_CONFIG

from gateway.config import FakeReply, load_config, parse_config
from gateway.evals.cases import load_cases
from gateway.evals.record import evaluated_models, record_model
from gateway.evals.recordings import load, path_for
from gateway.evals.score import score
from gateway.proxy import build_providers

GOOD = {"category": "shoes", "size": 9, "max_amount": 4000, "currency": "INR"}


@pytest.mark.parametrize(
    ("reply", "expected"),
    [
        (json.dumps(GOOD), 1),
        (f"```json\n{json.dumps(GOOD)}\n```", 1),
        (json.dumps({**GOOD, "size": 9.0}), 1),
        (json.dumps({**GOOD, "size": "9"}), 0),
        (json.dumps({**GOOD, "max_amount": None}), 0),
        (json.dumps({**GOOD, "note": "x"}), 0),
        (f"Here you go: {json.dumps(GOOD)}", 0),
        ("[]", 0),
        ("", 0),
    ],
)
def test_extraction_needs_every_field(reply, expected):
    assert score("shopping-extract", reply, GOOD) == expected


def test_true_is_not_one():
    assert score("shopping-extract", '{"size": true}', {"size": 1}) == 0


@pytest.mark.parametrize(
    ("reply", "answers", "expected"),
    [
        ("₹37,000.", ["37000"], 1),
        ("It is 9.8 cm", ["9.8 cm"], 1),
        ("145 days", ["45 days"], 0),
        ("30 days", ["45 days"], 0),
        ("The document doesn\u2019t seem to cover that.", [], 1),
        ("The document doesn't seem to cover that.", ["45 days"], 0),
        ("Yes, 45 days", [], 0),
        ("word " * 40 + "45 days", ["45 days"], 0),
        ("", ["45 days"], 0),
    ],
)
def test_answers(reply, answers, expected):
    assert score("doc-qa", reply, answers) == expected


def test_there_are_enough_cases_and_each_can_be_answered():
    cases = load_cases()
    assert len({c.id for c in cases}) == len(cases) >= 150
    assert len({c.fingerprint for c in cases}) == len(cases)
    assert Counter(c.job for c in cases) == {"shopping-extract": 80, "doc-qa": 80}
    for case in cases:
        if case.job == "shopping-extract":
            assert score(case.job, json.dumps(case.expected), case.expected) == 1
        else:
            best = case.expected[0] if case.expected else "The document doesn't seem to cover that."
            assert score(case.job, best, case.expected) == 1


def test_every_evaluated_job_has_a_route_of_the_same_name():
    config = load_config(Path("config/gateway.yaml"))
    assert len(evaluated_models(config, load_cases())) >= 2


@pytest.fixture
def recorder(tmp_path):
    """Records three cases with a fake model, at a pace that does not slow the tests."""
    config = parse_config(
        TEST_CONFIG.replace(
            "alpha: { kind: fake }", "alpha: { kind: fake, requests_per_minute: 1e6 }"
        )
    )
    provider = build_providers(config)["alpha"]
    cases = load_cases()[:3]

    async def run(cases=cases, **kwargs):
        return await record_model(config, "alpha/one", provider, cases, tmp_path, **kwargs)

    return run, provider.transport, cases, tmp_path


async def test_recording_saves_everything_and_skips_what_is_done(recorder):
    run, fake, cases, root = recorder
    assert await run(limit=2) == "reached --limit"
    assert await run() == "complete"
    assert await run() == "complete"
    assert len(fake.requests) == 3
    row = load("alpha", "one", cases, root)[cases[0].id]
    assert row.reply == "alpha says hello to you"
    assert (row.score, row.completion_tokens, row.model_id) == (0, 5, "one")
    assert row.settings == {"temperature": 0}


async def test_recording_stops_for_the_day_and_waits_for_a_minute(recorder):
    run, fake, cases, root = recorder
    minute = FakeReply(status=429, headers={"retry-after": "0.05"})
    day = FakeReply(status=429, body={"error": {"message": "Limit: free-models-per-day"}})
    fake.script("one", minute, FakeReply(), day)
    assert "quota" in await run()
    assert len(load("alpha", "one", cases, root)) == 1
    assert await run() == "complete"


async def test_recording_gives_up_on_a_broken_provider(recorder):
    run, fake, _, _ = recorder
    fake.script("one", *[FakeReply(status=500)] * 5)
    assert "5 failures in a row" in await run()


async def test_a_changed_prompt_has_to_be_recorded_again(recorder):
    run, fake, cases, root = recorder
    await run()
    changed = [replace(cases[0], messages=[{"role": "user", "content": "new"}]), *cases[1:]]
    assert set(load("alpha", "one", changed, root)) == {c.id for c in cases[1:]}
    assert load("alpha", "another-model-id", cases, root) == {}
    await run(changed)
    assert len(fake.requests) == 4


async def test_an_edited_score_is_caught(recorder):
    run, _, cases, root = recorder
    await run()
    path = path_for("alpha", "one", root)
    path.write_text(path.read_text(encoding="utf-8").replace('"score": 0', '"score": 1'), "utf-8")
    with pytest.raises(ValueError, match="does not match"):
        load("alpha", "one", cases, root)


async def test_two_models_whose_file_names_clash_are_never_mixed_up(recorder):
    run, _, cases, root = recorder
    await run()
    path_for("alpha", "one", root).rename(path_for("alpha", "a/b", root))
    assert path_for("alpha", "a/b", root) == path_for("alpha", "a_b", root)
    with pytest.raises(ValueError, match="another model"):
        load("alpha", "a_b", cases, root)
