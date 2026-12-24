# LLM gateway

One API in front of several LLM providers. Work in progress: each step arrives as a pull request.

It speaks OpenAI's chat API, so the official SDK works by changing the base URL and the key:

```python
from openai import OpenAI

client = OpenAI(base_url="http://127.0.0.1:8000/v1", api_key="gw_...")
client.chat.completions.create(model="demo", messages=[{"role": "user", "content": "hi"}])
```

`model` is a route from [config/gateway.yaml](config/gateway.yaml), such as `auto`, or one model by its full name, such as `groq/gpt-oss-20b`. A setting that no model on the route supports is a 400 that names the setting. If you set no output limit, the gateway uses 1024 tokens.

## Run it

Needs [uv](https://docs.astral.sh/uv/) and a Postgres. On Windows, `scripts/pg.py` starts one without Docker.

```
uv sync
uv run python scripts/pg.py start
uv run alembic upgrade head
uv run uvicorn gateway.main:create_app --factory --no-access-log
uv run pytest
```

Settings are listed in [.env.example](.env.example).
