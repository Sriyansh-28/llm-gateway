"""The release gate, on the real cases with made-up replies.

"good" answers everything, "worse" and "bad" get some or most wrong. Nothing here is a measurement.
"""

import json
import re
from dataclasses import replace

import pytest

from gateway.config import parse_config
from gateway.evals.cases import SETTINGS, load_cases
from gateway.evals.gate import Scenario, _low_end, answers, compare, main
from gateway.evals.recordings import Recording, path_for, save
from gateway.evals.score import score

CASES = load_cases()
CONFIG = """
default_max_tokens: 1024
timeouts: {{ connect_s: 1, first_token_s: 1, total_s: 1, request_s: 1 }}
providers:
  safe: {{ kind: fake }}
  other: {{ kind: fake }}
  open: {{ kind: fake, may_use_content: true }}
models:
  good: &m {{ provider: safe, id: good, context: 9, max_output: 2048, supports: [temperature],
             price: {{ input: 0, output: 0 }} }}
  twin: {{ <<: *m, id: twin }}
  worse: {{ <<: *m, id: worse }}
  bad: {{ <<: *m, id: bad }}
  other-good: {{ <<: *m, provider: other }}
  other-bad: {{ <<: *m, provider: other, id: bad }}
  open-good: {{ <<: *m, provider: open }}
  new: {{ <<: *m, id: new }}
  no-settings: {{ <<: *m, id: bad, supports: [] }}
routes:
  shopping-extract: [{shopping}]
  doc-qa: [{qa}]
"""


def rules(shopping: str, qa: str | None = None) -> str:
    def rule(models: str) -> str:
        return models if models.startswith("{") else f"{{ models: [{models}] }}"

    return CONFIG.format(shopping=rule(shopping), qa=rule(qa or shopping))


@pytest.fixture(scope="module")
def recordings(tmp_path_factory):
    """How many of every 20 cases each model gets wrong. Both jobs have 80 cases."""
    folder = tmp_path_factory.mktemp("recordings")
    wrong = {"good": 0, "twin": 0, "worse": 2, "bad": 12}
    for provider, model_id in [
        ("safe", "good"), ("safe", "twin"), ("safe", "worse"), ("safe", "bad"),
        ("other", "good"), ("other", "bad"), ("open", "good"),
    ]:  # fmt: skip
        rows = []
        for i, case in enumerate(CASES):
            right = i % 20 >= wrong[model_id]
            answer = case.expected
            if case.job == "doc-qa":
                answer = answer[0] if answer else "The document doesn't seem to cover that."
            reply = (answer if isinstance(answer, str) else json.dumps(answer)) if right else ""
            rows.append(
                Recording(
                    case_id=case.id, provider=provider, model_id=model_id, model_reported=None,
                    reply=reply, finish_reason="stop", score=score(case.job, reply, case.expected),
                    prompt_tokens=None, completion_tokens=None, latency_ms=0, recorded_at="",
                    settings=SETTINGS, fingerprint=case.fingerprint,
                )
            )  # fmt: skip
        save(provider, model_id, rows, folder)
    return folder


@pytest.fixture
def gate(recordings, tmp_path, capsys):
    """Runs the command that CI runs. Returns whether it passed, and what it printed."""

    def run(old: str | None, new: str) -> tuple[bool, str]:
        (tmp_path / "new.yaml").write_text(new, encoding="utf-8")
        args = ["--new", str(tmp_path / "new.yaml"), "--recordings", str(recordings)]
        if old:
            (tmp_path / "old.yaml").write_text(old, encoding="utf-8")
            args += ["--old", str(tmp_path / "old.yaml")]
        code = main(args)
        printed = capsys.readouterr().out
        assert ("PASSED" in printed) == (code == 0)
        return code == 0, printed

    return run


def failing(printed: str) -> set[str]:
    return set(re.findall(r"^\| ([^|]+) \|.*\*\*fails\*\*", printed, re.MULTILINE))


def test_a_harmless_change_passes(gate):
    passed, printed = gate(rules("good"), rules("twin"))
    assert passed
    assert "| private, nothing down | 160/160 | 0.0 | 0.0 |" in printed


def test_a_bad_rule_is_blocked(gate):
    passed, printed = gate(rules("good"), rules("bad"))
    assert not passed
    assert {"private, nothing down", "public, nothing down"} <= failing(printed)


def test_a_change_that_makes_answers_better_passes(gate):
    assert gate(rules("bad"), rules("good"))[0]


def test_a_drop_of_ten_points_is_blocked(gate):
    assert not gate(rules("good"), rules("worse"))[0]


def test_one_job_cannot_hide_behind_the_other(gate):
    passed, printed = gate(rules("good"), rules("good", qa="worse"))
    assert not passed
    assert "| private, nothing down | 80/160 | 5.0 |" in printed
    assert "doc-qa 10.0, shopping-extract 0.0" in printed


def test_a_bad_fallback_is_caught_while_everything_is_up(gate):
    passed, printed = gate(rules("good, other-good"), rules("good, other-bad"))
    assert not passed
    assert failing(printed) == {
        "private, first model down", "private, first provider down",
        "public, first model down", "public, first provider down",
    }  # fmt: skip


def test_a_new_fallback_must_be_good_too(gate):
    assert gate(rules("good"), rules("good, other-good"))[0]
    passed, printed = gate(rules("good"), rules("good, other-bad"))
    assert not passed
    assert "private, nothing down" not in failing(printed)


def test_a_fallback_at_the_same_provider_does_not_cover_a_provider_outage(gate):
    passed, printed = gate(rules("good, other-good"), rules("good, twin"))
    assert not passed
    assert failing(printed) == {"private, first provider down", "public, first provider down"}


def test_swapping_first_choice_and_fallback_passes(gate):
    assert gate(rules("good, other-good"), rules("other-good, good"))[0]


def test_removing_a_fallback_is_blocked(gate):
    assert not gate(rules("good, other-good"), rules("good"))[0]


def test_leaving_private_requests_without_a_model_is_blocked(gate):
    passed, printed = gate(rules("good, open-good"), rules("open-good, good"))
    assert passed, printed
    passed, printed = gate(rules("good, open-good"), rules("open-good"))
    assert not passed
    assert "private, nothing down" in failing(printed)
    assert "public, nothing down" not in failing(printed)


def test_the_first_release_checks_its_own_fallbacks(gate):
    assert gate(None, rules("good, other-good"))[0]
    assert not gate(None, rules("good, other-bad"))[0]


def test_a_model_without_recordings_is_blocked(gate):
    passed, printed = gate(rules("good"), rules("new"))
    assert not passed
    assert "safe, new: 160 cases" in printed


def test_unchanged_rules_pass_without_any_recordings(gate):
    assert gate(rules("new"), rules("new"))[0]


def test_an_invalid_config_is_blocked(gate):
    passed, printed = gate(rules("good"), rules("nope"))
    assert not passed
    assert "unknown models" in printed


def test_a_model_that_cannot_take_the_request_is_passed_over():
    config = parse_config(rules("no-settings, good"))
    assert answers(config, CASES[0], Scenario("private")) == ("safe", "good")


def test_a_changed_prompt_makes_the_recordings_useless(recordings):
    from gateway.evals.gate import NotRecorded

    changed = [replace(c, messages=[*c.messages, {"role": "user", "content": "x"}]) for c in CASES]
    with pytest.raises(NotRecorded):
        compare(parse_config(rules("good")), parse_config(rules("twin")), changed, recordings)


def test_ten_percent_disagreement_is_uncertain_by_about_five_points():
    """The README says this. Two rule sets, equally good, that differ on 16 of 160 cases."""
    changes = [1] * 8 + [-1] * 8 + [0] * 144
    assert 0.043 < -_low_end(changes) < 0.056


def test_the_verdict_never_changes_between_runs():
    changes = [-1] * 5 + [1] * 2 + [0] * 153
    assert _low_end(changes) == _low_end(changes)


def test_file_names_are_safe():
    name = path_for("openrouter", "google/gemma-4-31b-it:free").name
    assert name == "openrouter_google_gemma-4-31b-it_free.jsonl"
