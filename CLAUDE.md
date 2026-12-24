# LLM gateway

One API in front of several LLM providers. It picks a model, falls back when one fails, enforces budgets, records every call, and refuses to release a routing change that makes answers worse.

**Domain:** AI companies and developer tools. In every other domain it is the second project for software roles.
**Roles it supports:** LLM Engineer, Agentic AI Engineer, AI SWE, SDE, SE.

**What makes it different:** open-source gateways already do routing and fallback, and the README should say so. This one treats a routing change like a code change: it has to pass a test on recorded answers before release (step 5).

## Stack

Python 3.12, FastAPI, httpx, Postgres (SQLAlchemy Core, Alembic, psycopg). No LangChain or LiteLLM, because writing this layer is the point.

Use the same habits as Sriyansh's AgentGuard project:
- API keys are stored hashed and have roles
- the app refuses to start in production with a missing or default secret
- JSON logs carry a request ID
- tests run on real Postgres, never SQLite
- CI builds the container and uses it

## What to reuse

- https://github.com/Sriyansh-28/Agentic-Commerce-Control-Plane (AgentGuard) turns a shopping request into structured fields. Use its requests as a starting point for the first set of cases in step 5.
- https://github.com/Sriyansh-28/docuask answers questions from a passage. Use it for the second set.
- Don't build on Automated-Test-Evaluation-Pipeline-for-LLM-Systems. It only checks whether keywords appear in an answer.

## Needed now

**1. Proxy.** `POST /v1/chat/completions`, with and without streaming, over two real providers and one fake provider for tests.
- Errors use OpenAI's format.
- A setting that a provider doesn't support returns a clear 400. It is never dropped silently.

Done when the official OpenAI SDK works against it by changing only the base URL and key.

**2. Reliability.** Separate time limits for connecting, the first token and the whole reply. Retries with jitter that respect `Retry-After`. A circuit breaker. A fallback order.
- Never retry or switch provider after the first token has reached the caller.
- On free plans, "too many requests" is normal. Treat a per-minute limit (wait or fall back) differently from a used-up day (skip that provider until it resets).

Done when tests with the fake provider cover slow, failing, rate-limited and cut-off replies.

**3. Budgets.** Token and cost limits per key. Reserve the worst case before the call and correct it afterwards, under a row lock.
- A reservation expires, so a crash can't hold it forever.
- If the caller disconnects halfway, charge for what was generated.

Done when 50 calls at once can't pass a limit, and killing the server mid-call doesn't leak a reservation.

**4. Data rules.** Every request is `private` unless the caller marks it `public`. Every provider in the config says whether it may use submitted content, with a link to the terms and the date they were read. Private requests never reach a provider that may. If no allowed provider is available, the call fails with a clear error. Done when tests show that fallback can't break this.

**5. Release gate.** This is the part to be known for.
- **Cases:** at least 150, from two real jobs: turning a shopping request into structured fields, and answering a question from a passage. Code scores them, not another LLM.
- **Recording:** a job runs every case once per model and saves the reply, score, tokens, latency, model ID, date, settings and prompt hash to a file in the repo. It stops when the day's free quota is used and carries on the next day.
- **Gate:** CI applies the old and the new routing rules to the recorded scores and compares them case by case with a paired bootstrap. It needs no API calls and no secrets. It blocks the release unless the data shows that any drop is smaller than 5 points.
- **Outages:** score the rules again with each provider removed, so a fallback that gives bad answers is caught before it is needed.
- A new model means recording one more column. A changed prompt no longer matches its hash, so it has to be recorded again.

With 150 cases, and two sets of rules that disagree on about 10% of them, the result is uncertain by about 5 points either way. So a change that alters many answers needs more cases before it can pass. Say this in the README.

Done when CI blocks a deliberately bad rule and passes a harmless one.

**6. Deploy and measure.** API on Render, database on Neon. Measure the delay the gateway adds, using the fake provider with a fixed delay. Done when a smoke test passes against the live URL and the README has the load test, with the hardware stated.

## Later

- Connect AgentGuard and DocuAsk as real clients. Both must call a provider directly if the gateway is asleep.
- A small daily live check that notices when a provider changes or retires a model
- Cache: exact match first. Similar-question matching only after measuring how often it returns a wrong answer, and publish that rate either way
- Dashboard for cost, latency and fallbacks. Prompt text is not stored unless a key opts in
- AWS version

## Free limits, checked 23 December 2026

Check them again before relying on them. The Gemini numbers came from users, not from Google.

| Provider | Free limit | Note |
|---|---|---|
| Groq | 10 requests a minute, 100 a day, 200,000 tokens a day, per model | Shared by the whole organization |
| OpenRouter free models | 20 a minute, 50 a day | |
| Gemini | About 20 a day on Flash and 500 on Flash-Lite | Google may use what you send to improve its products, and people may read it. Public data only |
| Render | 750 hours a month, 512 MB of memory | Sleeps after 15 idle minutes, about a minute to wake. Its free Postgres expires after 30 days, so use Neon |
| Neon | 1 GB per project | |

At these limits, recording 150 cases takes 2 days on a Groq model and 3 days for one OpenRouter model. Start recording as soon as the cases are ready.

**The live demo must not become a free LLM API for strangers.** Every call needs a key, there is no public sign-up, and the public demo uses the fake provider or a few fixed prompts. Read each provider's terms on sharing access first.

## Rules

- Reproduce a problem with a failing test before fixing it.
- Every number in the README comes from a script in this repo that anyone can rerun. No estimates, no rounding up. Publish results that look bad too.
- Do not call something production-ready in the README. Show the tests, limits and load results instead.
- No secrets in git, and never ask for one in the chat. Sriyansh types them into the dashboard himself.
- Zero cost. Never add a card or a paid plan without asking.
- One step at a time. Finish and check each one before starting the next.

## Working with Sriyansh

He has to defend this code in interviews. After each step, write in `NOTES.md` what changed, why, one alternative you rejected, and three questions an interviewer would ask, with good answers. Keep `NOTES.md` out of git.
