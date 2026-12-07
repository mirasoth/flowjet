"""Server settings from environment."""

from __future__ import annotations

from pathlib import Path
from typing import Literal

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict

from flowjet.core.runtime.isolation.pool import PoolSettings


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="FLOWJET_", extra="ignore")

    api_key: str | None = None
    models: str = "default"
    # Bind to ``::`` (IPv6 wildcard) instead of ``0.0.0.0`` so the server
    # accepts connections on both IPv4 and IPv6.  On macOS, ``localhost``
    # resolves to ``::1`` (IPv6) first; a server bound to ``0.0.0.0`` only
    # listens on IPv4, so browser fetch() calls to
    # ``http://localhost:<port>`` fail with "Failed to fetch" before CORS
    # even applies.  Binding to ``::`` with the default dual-stack socket
    # accepts both address families.
    host: str = "::"
    port: int = 8618

    # CORS — origins allowed to call the API from a browser.  Use a
    # comma-separated list in FLOWJET_CORS_ORIGINS, or "*" for all.
    # Default is permissive so browser-based OpenAI-compatible clients
    # (e.g. Airi) work out of the box.
    cors_origins: list[str] = Field(default=["*"])

    home: str = Field(default="~/.flowjet")
    thread_pool_min: int = 2
    thread_pool_max: int = 8
    thread_pool_idle_timeout: float = 300.0
    max_requests_per_worker: int = 100
    reuse_runner: bool = True
    request_timeout: float = 0.0
    ready_timeout: float = 30.0
    # Workspace resolution is client-driven by default: an ACP client (e.g. a
    # desktop app) sends the project directory it wants the session to run in,
    # and `metadata.workspace` is honoured even when it sits outside
    # FLOWJET_HOME. Set FLOWJET_ALLOW_EXTERNAL_WORKSPACE=false to force every
    # session into its own hashed workspace under FLOWJET_HOME instead.
    #
    # This is not a sandbox escape: tools stay confined to whichever workspace
    # is selected (SERVER_PROFILE.allow_paths_outside_workspace is False), so
    # the workspace boundary moves with the caller's choice rather than
    # disappearing.
    allow_external_workspace: bool = True
    nano_config: str | None = None

    # Workspace sync (Phase 2) — when set, sessions materialize from / persist
    # to this fsspec-backed object store. Empty = local-only (Phase 1 behavior).
    # Example: "s3://bucket/flowjet", "gs://bucket/flowjet", "az://container/pfx"
    workspace_sync_source: str | None = None
    workspace_sync_config: str | None = None
    # Single-writer contract (IG-CORE-011): hosts must serialize turns per
    # workspace (agentspace enforces this at its prompt gate).

    # Workspace-relative subtrees tracked by the dirty tracker (and
    # pre-created at workspace open), as a comma-separated list, e.g.
    # "input,working,output,deliverables". Empty/None = engine defaults
    # (input/working/output). Unsafe entries fail loud at workspace open.
    workspace_watched_subdirs: str | None = None

    # Server-surface thread-state checkpointer. "auto" resolves from the
    # nano.yml durability config (sqlite → $SOOTHE_DATA_DIR/databases/
    # checkpoints.db, one connection per pool worker, shared file) so one ACP
    # session's conversation stays continuous across turns, workers and
    # restarts — and ``ask_user`` pauses become resumable. "off" restores the
    # legacy behavior (every turn starts a fresh conversation).
    server_checkpointer: str = "auto"

    # Per-loop ceiling for the PostgreSQL checkpointer pool. Every pool worker
    # plus the server-loop session handle owns its own loop-affine pool, so the
    # configured process ceiling is split across them. 0 derives the split; an
    # explicit value is clamped to the configured ceiling.
    checkpointer_pool_max_size: int = 0

    # Clarification (``ask_user`` pause) egress format. ``markdown`` (default)
    # renders the questions as a Markdown agent message — byte-identical to
    # the historical wire, so generic ACP hosts see no change. ``json``
    # delivers the structured payload instead (ACP: embedded JSON resource
    # block in an ``agent_message_chunk``; OpenAI-compatible surface:
    # ``response.flowjet.clarification`` SSE event) so frontends can render
    # interactive option widgets. ``both`` sends the Markdown block plus the
    # structured payload (frontends dedupe via the envelope ``interrupt_ids``).
    # The answer direction never changes: the next prompt text resumes the
    # paused graph.
    clarification_format: Literal["markdown", "json", "both"] = "markdown"

    # ACP surface (RFC-006). The unstable protocol flag exposes the SDK's
    # unstable ACP methods (session/fork, session/resume, session/close);
    # approval_timeout bounds session/request_permission (0 = wait forever)
    # and session_page_size pages session/list results.
    acp_unstable_protocol: bool = True
    acp_approval_timeout: float = 300.0
    acp_session_page_size: int = 50

    # Tool sandbox mode. ``"off"`` (default) disables the sandbox entirely —
    # tools run host-side. ``"auto"`` enables the os_sandbox backend — real
    # OS-level isolation (Seatbelt on macOS, bwrap+seccomp on Linux) — when no
    # explicit ``security.sandbox`` section is present in the nano.yml. ``"os_sandbox"``
    # forces os_sandbox even when the nano.yml has a different backend (useful
    # for testing). An explicit ``security.sandbox`` section in nano.yml wins
    # over this setting.
    sandbox_mode: Literal["auto", "os_sandbox", "off"] = "off"

    def model_ids(self) -> list[str]:
        return [m.strip() for m in self.models.split(",") if m.strip()]

    def home_path(self) -> Path:
        return Path(self.home).expanduser().resolve()

    def workspace_watched_subdirs_list(self) -> list[str] | None:
        """Parse ``workspace_watched_subdirs`` into entries; None = defaults."""
        raw = self.workspace_watched_subdirs
        if not raw or not raw.strip():
            return None
        entries = [e.strip() for e in raw.split(",") if e.strip()]
        return entries or None

    def pool_settings(self) -> PoolSettings:
        return PoolSettings(
            min_size=max(1, self.thread_pool_min),
            max_size=max(self.thread_pool_min, self.thread_pool_max),
            idle_timeout_seconds=self.thread_pool_idle_timeout,
            max_requests_per_worker=self.max_requests_per_worker,
            reuse_runner=self.reuse_runner,
            request_timeout_seconds=self.request_timeout,
            ready_timeout_seconds=self.ready_timeout,
        )
