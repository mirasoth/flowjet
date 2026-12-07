"""FastAPI application factory."""

from __future__ import annotations

import logging
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING, Any

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from flowjet import __version__
from flowjet.core.agent.wiring import ServerRuntimeBuilder
from flowjet.core.protocol import RuntimeBackend
from flowjet.server.acp import FlowJetAcpServer, build_acp_agent_factory, create_acp_router
from flowjet.server.config import Settings
from flowjet.server.http.auth import require_api_key
from flowjet.server.openai_compat.errors import OpenAIError, error_body
from flowjet.server.openai_compat.routes import create_router
from flowjet.server.openai_compat.service import ResponseService
from flowjet.server.openai_compat.store import InMemoryRunStore

logger = logging.getLogger(__name__)

if TYPE_CHECKING:
    from flowjet.core.runtime.isolation.workspace import (
        SyncAwareWorkspaceResolver,
        WorkspaceResolver,
    )
    from flowjet.core.sandbox.arbox import ToolSandboxManager
    from flowjet.core.sandbox.resolver import SandboxAwareWorkspaceResolver


def build_backend(settings: Settings) -> RuntimeBackend:
    """Build the runtime backend based on the resolved server backend.

    Assembly (sandbox manager, workspace resolver, isolating runtime) lives in
    :class:`~flowjet.core.agent.wiring.ServerRuntimeBuilder`; this is the
    Settings → primitives translation shim.
    """
    return ServerRuntimeBuilder.build(
        models=settings.model_ids(),
        config_path=settings.nano_config,
        home=settings.home_path(),
        sync_source=settings.workspace_sync_source,
        sync_config_path=settings.workspace_sync_config,
        allow_external_workspace=settings.allow_external_workspace,
        pool_settings=settings.pool_settings(),
        checkpointer_policy=settings.server_checkpointer,
        checkpointer_pool_max_size=settings.checkpointer_pool_max_size or None,
        watched_subdirs=settings.workspace_watched_subdirs_list(),
        sandbox_mode=settings.sandbox_mode,
    )


def build_sandbox_manager(
    settings: Settings,
) -> ToolSandboxManager | None:
    """Build the tool-sandbox manager from nano.yml ``security.sandbox``.

    Returns ``None`` when the sandbox is disabled — behavior is then identical
    to a host-side tools deployment. ``sandbox_mode=off`` (the default)
    disables the sandbox; ``sandbox_mode=auto`` enables the os_sandbox backend
    when no explicit ``security.sandbox`` section is present in the nano.yml.
    """
    return ServerRuntimeBuilder.sandbox_manager(
        settings.nano_config, sandbox_mode=settings.sandbox_mode
    )


def build_workspace_resolver(
    settings: Settings,
    sandbox_manager: ToolSandboxManager | None = None,
) -> WorkspaceResolver | SyncAwareWorkspaceResolver | SandboxAwareWorkspaceResolver | None:
    """Construct the workspace resolver based on sync and sandbox settings.

    When ``workspace_sync_source`` is set, a
    :class:`SyncAwareWorkspaceResolver` backed by an fsspec sync backend is
    built; otherwise the resolver is the default local-only
    :class:`WorkspaceResolver`. When the tool sandbox is enabled, the resolver
    is wrapped in a :class:`~flowjet.core.sandbox.resolver.SandboxAwareWorkspaceResolver`
    so the host↔guest workspace staging runs inside the session lifecycle
    (guest pull before the sync checkpoint).
    """
    return ServerRuntimeBuilder.workspace_resolver(
        home=settings.home_path(),
        sync_source=settings.workspace_sync_source,
        sync_config_path=settings.workspace_sync_config,
        allow_external_workspace=settings.allow_external_workspace,
        sandbox_manager=sandbox_manager,
        watched_subdirs=settings.workspace_watched_subdirs_list(),
    )


def create_app(
    settings: Settings | None = None,
    backend: RuntimeBackend | None = None,
    session_store: Any | None = None,
) -> FastAPI:
    settings = settings or Settings()
    backend = backend or build_backend(settings)
    run_store = InMemoryRunStore()
    service = ResponseService(
        backend=backend,
        store=run_store,
        clarification_format=settings.clarification_format,
    )

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        yield
        # Tear down the ACP server's connection registry.
        acp_server = getattr(app.state, "acp_server", None)
        if acp_server is not None:
            await acp_server.registry.close_all()
        # The session store may be injected (or attached to the backend);
        # close it without letting a failure disrupt the rest of teardown.
        close_store = getattr(store, "close", None)
        if callable(close_store):
            try:
                result = close_store()
                if hasattr(result, "__await__"):
                    await result
            except Exception:
                logger.exception("failed to close session store")
        shutdown = getattr(app.state.backend, "shutdown", None)
        if shutdown is not None:
            result = shutdown()
            if hasattr(result, "__await__"):
                await result

    app = FastAPI(title="flowjet-server", version=__version__, lifespan=lifespan)
    app.state.settings = settings
    app.state.api_key = settings.api_key
    app.state.backend = backend
    app.state.service = service

    # CORS — browser-based OpenAI-compatible clients (e.g. Airi) issue
    # cross-origin fetch() calls to /v1/models, /v1/chat/completions, and
    # /v1/responses. Without permissive CORS headers the browser blocks
    # every request, surfacing as "Failed to fetch" in the client.
    #
    # When ``allow_credentials`` is True the CORS spec forbids ``"*"`` for
    # ``Access-Control-Allow-Origin`` and ``Access-Control-Expose-Headers``.
    # Starlette reflects the request Origin for credentials, but a literal
    # ``"*"`` in ``expose_headers`` is emitted verbatim — browsers ignore
    # it and hide response headers from JS, which can break clients that
    # read streaming headers.  Listing the headers explicitly is the safe
    # pattern that works with credentials.
    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.cors_origins,
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
        expose_headers=[
            "content-type",
            "x-request-id",
            "x-accel-buffering",
            "cache-control",
            "connection",
        ],
    )

    auth = require_api_key if settings.api_key else None
    app.include_router(create_router(auth_dependency=auth))

    # ACP (Agent Client Protocol) over WebSocket at /acp.
    store = session_store if session_store is not None else getattr(backend, "session_store", None)
    acp_agent_factory = build_acp_agent_factory(
        backend,
        clarification_format=settings.clarification_format,
        store=store,
        use_unstable_protocol=settings.acp_unstable_protocol,
        approval_timeout=settings.acp_approval_timeout,
        session_page_size=settings.acp_session_page_size,
    )
    acp_server = FlowJetAcpServer(
        acp_agent_factory, use_unstable_protocol=settings.acp_unstable_protocol
    )
    app.state.acp_server = acp_server
    app.include_router(create_acp_router(acp_server, api_key=settings.api_key))

    @app.get("/")
    async def root() -> dict:
        return {"service": "flowjet-server", "version": __version__}

    @app.get("/health")
    async def health() -> dict:
        body: dict = {"status": "ok"}
        metrics = getattr(backend, "pool_metrics", None)
        if callable(metrics):
            body["pool"] = metrics()
        return body

    @app.exception_handler(OpenAIError)
    async def openai_error_handler(_request: Request, exc: OpenAIError) -> JSONResponse:
        return JSONResponse(status_code=exc.status_code, content=error_body(exc))

    return app


# Default ASGI app for `uvicorn flowjet.server.http.app:app`
app = create_app()
