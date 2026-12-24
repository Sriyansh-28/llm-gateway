# LLM gateway

[![CI](https://github.com/Sriyansh-28/llm-gateway/actions/workflows/ci.yml/badge.svg)](https://github.com/Sriyansh-28/llm-gateway/actions/workflows/ci.yml)

One API in front of several LLM providers. It picks a model, falls back when one fails, keeps each key inside its budget, records every call, and **blocks a routing change that makes answers worse**.

Open-source gateways such as [LiteLLM](https://github.com/BerriAI/litellm) already do routing and fallback, for far more providers. This one treats a routing change like a code change: it has to pass a test on recorded answers before release.

```python
from openai import OpenAI

client = OpenAI(base_url="http://127.0.0.1:8000/v1", api_key="gw_...")
client.chat.completions.create(model="demo", messages=[{"role": "user", "content": "hi"}])
```

The official OpenAI SDK works by changing only the base URL and the key, with and without streaming.

## The release gate

Moving a job to a cheaper model, or adding a fallback, is one line in [config/gateway.yaml](config/gateway.yaml). Nothing in a normal test suite notices if the answers get worse.

1. **Cases.** 160 cases from two real jobs: turning a shopping request into fields, and answering a question from a passage. Code scores them, not another LLM.
2. **Recording.** A daily job runs every case once per model and saves the replies in this repo. It stops when the day's free quota is used and carries on the next day.
3. **Gate.** CI applies the old and new rules to the recorded replies and compares them case by case with a paired bootstrap. It needs no API calls and no secrets.

A change is blocked unless the data shows that any drop is under 5 points out of 100. That has to hold for private and public requests, with everything up, with the first-choice model down, and with its whole provider down. So a bad fallback is caught before it is needed.

Its limits:

- With 160 cases, two sets of rules that disagree on 10% of them give a result that is uncertain by about 5 points either way. A change that alters many answers needs more cases before it can pass, even if it is a good change.
- Each change is compared with the release before it, so several small drops can add up.
- Every reply is recorded once, at temperature 0. The gate does not see how much a model varies between runs.
- **Status:** no replies from real models are recorded yet, and no person has checked the cases. Until then the gate blocks every change to the evaluated routes. Its tests use made-up replies.

## What else it does

| | |
|---|---|
| **Settings** | A setting that no model on the route supports is a 400 that names it. It is never dropped silently. |
| **Time limits** | Separate limits for connecting, the first token, one whole reply, and the whole request. |
| **Failures** | Retries with jitter that respect `Retry-After`, a circuit breaker per model, and fallback in order. Nothing is retried once the first token has reached the caller. |
| **Free limits** | A per-minute limit means fall back or wait. A used-up day means skip that model until it resets. |
| **Budgets** | Daily token and cost limits per key. The worst case is reserved under a row lock before the call and corrected afterwards. |
| **Private data** | Every request is private unless it has the header `X-Data-Class: public`. Private requests never reach a provider that may use what it is sent. |
| **Records** | One row per call: model, tries, tokens, cost, times. Prompts and replies are never stored. |

Known limits:

- State about limits and failing models is in memory, for one instance.
- A non-streaming call shows no sign of life before the whole reply, so the first-token limit cannot apply to it.
- The worst case for a prompt is its size in bytes, which is several times too high. A key close to its limit is refused early.
- If the caller leaves mid-stream, the provider reports no usage. The tokens are then estimated, and marked as such.
- If the server is killed mid-call, the reservation expires by itself, but that call's use is not charged.
- Costs use the providers' list prices. The free plans charge nothing.

## The delay it adds

A fake provider waits a fixed 200 ms. The same calls go to it directly and through the gateway, and the table shows the difference. Each row runs for 5 seconds.

<!-- bench:start -->
Measured on 2026-12-24, on a GitHub Actions runner (4 cores, AMD EPYC 7763 64-Core Processor), with the gateway limited to 1 CPU and 512 MB, and Postgres, the fake provider and the callers on the same machine.

| Measured | Callers at once | Calls a second | Added, median | Added, 95th percentile |
|---|---|---|---|---|
| whole reply | 1 | 4.8 | 8.8 ms | 8.7 ms |
| whole reply | 10 | 48.0 | 8.9 ms | 27.6 ms |
| whole reply | 50 | 97.6 | 319.6 ms | 446.7 ms |
| first token | 1 | 4.8 | 9.3 ms | 9.3 ms |
| first token | 10 | 40.2 | 48.9 ms | 72.6 ms |
| first token | 50 | 78.4 | 465.2 ms | 658.1 ms |
<!-- bench:end -->

With 50 callers at once, calls queue inside the gateway: on this setup it handles fewer than 100 a second. All calls use one key, and calls on the same key take turns to reserve their budget. Render's free plan has a tenth of a CPU, so it will be slower there; that is not measured yet.

Rerun it with the [load test workflow](.github/workflows/bench.yml), or by following [scripts/bench.py](scripts/bench.py).

## Run it

Needs [uv](https://docs.astral.sh/uv/) and Postgres. On Windows, `scripts/pg.py` starts a real Postgres without Docker.

```
uv sync
uv run python scripts/pg.py start
uv run alembic upgrade head
uv run uvicorn gateway.main:create_app --factory --no-access-log
```

Set `GATEWAY_ADMIN_KEY` first (see [.env.example](.env.example)), then create a key for calls:

```
curl -X POST http://127.0.0.1:8000/admin/keys -H "Authorization: Bearer $GATEWAY_ADMIN_KEY" \
  -H "Content-Type: application/json" -d '{"name": "my app", "daily_tokens": 100000}'
```

`model` is a route from the config, such as `auto`, or one model by its full name, such as `groq/gpt-oss-20b`, which turns fallback off. `demo` answers from a fake provider and needs no provider key. Without an output limit, the gateway uses 1024 tokens.

## Tests

`uv run pytest` runs on real Postgres and wipes the database, so it refuses any whose name does not end in `_test`. No test calls a real provider. CI also builds the container, checks that it refuses to start in production without secrets, starts it with 512 MB of memory, and runs [a smoke test](scripts/smoke.py) against it.

## Deploy

[render.yaml](render.yaml) describes the service for Render's free plan, with the database on Neon. The live gateway is not a free LLM API: every call needs a key, and there is no sign-up.
