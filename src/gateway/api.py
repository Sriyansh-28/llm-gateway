"""The HTTP routes."""

from __future__ import annotations

from dataclasses import asdict
from decimal import Decimal
from typing import Annotated, Any

from anyio import to_thread
from fastapi import APIRouter, Depends, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, ConfigDict, Field
from starlette.responses import Response

from gateway.auth import ApiKey, KeyStore, Role
from gateway.chat import MAX_BODY_BYTES, parse_chat, parse_data_class
from gateway.errors import GatewayError
from gateway.proxy import Gateway

router = APIRouter()
_bearer = HTTPBearer(auto_error=False)


async def _any_key(
    request: Request,
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(_bearer)],
) -> ApiKey:
    keys: KeyStore = request.app.state.keys
    key = await to_thread.run_sync(keys.find, credentials.credentials) if credentials else None
    if key is None:
        raise GatewayError(
            401, "Missing or invalid API key.", code="invalid_api_key",
            headers={"WWW-Authenticate": "Bearer"},
        )  # fmt: skip
    return key


async def _caller(key: Annotated[ApiKey, Depends(_any_key)]) -> ApiKey:
    # Admin keys manage keys. They cannot make calls, so a leaked caller key and a leaked admin key
    # do different damage.
    if key.role != "caller":
        raise GatewayError(403, "This key cannot make calls.", code="wrong_role")
    return key


async def _admin(key: Annotated[ApiKey, Depends(_any_key)]) -> ApiKey:
    if key.role != "admin":
        raise GatewayError(403, "This needs an admin key.", code="wrong_role")
    return key


async def _read_body(request: Request) -> bytes:
    raw = bytearray()
    async for part in request.stream():
        raw += part
        if len(raw) > MAX_BODY_BYTES:
            raise GatewayError(
                413, f"The body is larger than {MAX_BODY_BYTES} bytes.", code="body_too_large"
            )
    return bytes(raw)


@router.post("/v1/chat/completions")
async def chat_completions(request: Request, key: Annotated[ApiKey, Depends(_caller)]) -> Response:
    gateway: Gateway = request.app.state.gateway
    data_class = parse_data_class(request.headers.getlist("x-data-class"))
    return await gateway.chat(parse_chat(await _read_body(request), data_class), key)


@router.get("/v1/models")
async def models(request: Request, _: Annotated[ApiKey, Depends(_caller)]) -> dict[str, Any]:
    config = request.app.state.gateway.config
    names = [*config.routes, *config.models]
    entries = [{"id": n, "object": "model", "created": 0, "owned_by": "gateway"} for n in names]
    return {"object": "list", "data": entries}


class NewKey(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=100)
    role: Role = "caller"
    daily_tokens: int | None = Field(default=None, ge=0)
    daily_cost_usd: Decimal | None = Field(default=None, ge=0, le=1_000_000)


@router.post("/admin/keys", status_code=201)
async def create_key(
    new: NewKey, request: Request, _: Annotated[ApiKey, Depends(_admin)]
) -> dict[str, Any]:
    keys: KeyStore = request.app.state.keys
    cost = None if new.daily_cost_usd is None else int(new.daily_cost_usd * 10**9)
    key_id, key = await to_thread.run_sync(keys.create, new.name, new.role, new.daily_tokens, cost)
    return {"id": key_id, "key": key, **new.model_dump(mode="json")}


@router.get("/admin/keys")
async def list_keys(
    request: Request, _: Annotated[ApiKey, Depends(_admin)]
) -> list[dict[str, Any]]:
    keys: KeyStore = request.app.state.keys
    return [asdict(key) for key in await to_thread.run_sync(keys.list)]


@router.delete("/admin/keys/{key_id}", status_code=204)
async def revoke_key(key_id: int, request: Request, _: Annotated[ApiKey, Depends(_admin)]) -> None:
    keys: KeyStore = request.app.state.keys
    if not await to_thread.run_sync(keys.revoke, key_id):
        raise GatewayError(404, "There is no active key with that ID.", code="not_found")
