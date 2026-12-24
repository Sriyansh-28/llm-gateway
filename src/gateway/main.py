"""The app."""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from anyio import to_thread
from fastapi import FastAPI
from sqlalchemy.exc import SQLAlchemyError

from gateway import __version__, api, db
from gateway.auth import KeyStore
from gateway.config import Config, load_config
from gateway.errors import GatewayError, install_error_handlers
from gateway.ledger import Ledger
from gateway.logs import RequestContextMiddleware, configure_logging
from gateway.proxy import Gateway
from gateway.settings import Settings

log = logging.getLogger("gateway")


def create_app(settings: Settings | None = None, config: Config | None = None) -> FastAPI:
    settings = settings or Settings()
    configure_logging(settings.log_level)
    config = config or load_config(settings.gateway_config)
    engine = db.make_engine(settings.sqlalchemy_url, settings.db_pool_size)
    keys = KeyStore(engine, settings.gateway_secret.get_secret_value())
    gateway = Gateway(config, Ledger(engine))

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        if settings.gateway_admin_key:
            admin_key = settings.gateway_admin_key.get_secret_value()
            await to_thread.run_sync(keys.sync_bootstrap_admin, admin_key)
        log.info("started", extra={"fields": {"env": settings.env, "version": __version__}})
        yield
        await gateway.aclose()
        engine.dispose()

    app = FastAPI(title="LLM gateway", version=__version__, lifespan=lifespan)
    app.add_middleware(RequestContextMiddleware)
    app.state.keys = keys
    app.state.gateway = gateway
    install_error_handlers(app)
    app.include_router(api.router)

    @app.get("/healthz")
    async def healthz() -> dict[str, str]:
        """Is the process up? Leaves the database alone: polling it would keep Neon awake."""
        return {"status": "ok", "version": __version__}

    @app.get("/readyz")
    async def readyz() -> dict[str, str]:
        """Can it serve calls? This one does ask the database."""
        try:
            await to_thread.run_sync(db.ping, engine)
        except SQLAlchemyError as exc:
            log.warning("database unreachable", extra={"fields": {"error": type(exc).__name__}})
            raise GatewayError(
                503,
                "The database is unreachable.",
                code="database_unavailable",
                type_="server_error",
            ) from exc
        return {"status": "ready"}

    return app
