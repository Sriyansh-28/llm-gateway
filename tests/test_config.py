from pathlib import Path

import pytest
from conftest import TEST_CONFIG
from pydantic import ValidationError

from gateway.config import Features, Price, load_config, parse_config

BETA = "beta: { kind: fake, limits_shared_by: provider }"
REAL = """beta:
    base_url: https://b.example/v1
    api_key_env: K
    may_use_content: false
    terms: { url: "https://b.example/terms", read_on: 2026-12-24 }"""


def test_the_shipped_config_is_valid():
    config = load_config(Path("config/gateway.yaml"))
    assert {"shopping-extract", "doc-qa", "demo"} <= set(config.routes)


@pytest.mark.parametrize(
    ("old", "new", "message"),
    [
        ("[alpha/one, beta/one]", "[alpha/nope]", "unknown models"),
        ("provider: beta", "provider: gamma", "unknown provider"),
        ("[temperature, seed", "[temprature, seed", "unknown settings"),
        ("- models: [alpha/one, beta/one]",
         "- { when: { max_input_chars: 5 }, models: [alpha/one] }", "must match everything"),
        (BETA, REAL,
         "mixes fake and real"),
        (BETA, REAL.replace("https://b.example/v1", "http://b.example/v1"), "https"),
    ],
)  # fmt: skip
def test_mistakes_stop_the_app(old, new, message):
    assert old in TEST_CONFIG
    with pytest.raises(ValidationError, match=message):
        parse_config(TEST_CONFIG.replace(old, new))


def test_the_first_matching_rule_wins():
    rules = """
    - { when: { max_input_chars: 10, json_output: true }, models: [alpha/two] }
    - { when: { max_input_chars: 10 }, models: [beta/one] }
    - { models: [alpha/one] }"""
    config = parse_config(TEST_CONFIG.replace("- models: [alpha/one, beta/one]", rules.strip()))
    assert config.models_for("auto", Features(10, True), "public") == ("alpha/two",)
    assert config.models_for("auto", Features(10, False), "public") == ("beta/one",)
    assert config.models_for("auto", Features(11, True), "public") == ("alpha/one",)
    assert config.models_for("beta/one", Features(11), "public") == ("beta/one",)
    assert config.models_for("nope", Features(1), "public") is None


def test_features_count_text_in_every_form():
    messages = [
        {"role": "system", "content": "abc"},
        {"role": "user", "content": [{"type": "text", "text": "de"}]},
        {"role": "assistant"},
    ]
    assert Features.of(messages, {}) == Features(5, False)
    assert Features.of(messages, {"response_format": {"type": "json_object"}}) == Features(5, True)


def test_cost_is_exact_and_rounds_up():
    assert Price(input=0.17, output=0.36).nusd(1000, 100) == 206_000
    assert Price(input=0.0001, output=0).nusd(1, 0) == 1
    assert Price(input=0, output=0).nusd(5, 5) == 0


def test_the_readme_shows_the_saved_load_test():
    import bench

    readme = Path("README.md").read_text(encoding="utf-8")
    assert bench.with_results(readme) == readme, "run: python scripts/bench.py readme"
