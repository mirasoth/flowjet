"""Workspace env binding and checkpointer opening."""

from __future__ import annotations

import logging
import os
import threading
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from soothe_nano.utils.resolver import resolve_checkpointer

logger = logging.getLogger(__name__)

# Treatments of the checkpointer policy that mean "do not persist".
_OFF_VALUES = frozenset({"", "off", "disabled", "none", "false", "0"})

# Database provisioning is a process-level concern (one DDL pass), independent
# of how many loop-affine pools exist.
_databases_ready = False
_databases_lock = threading.Lock()


def checkpointer_policy_enabled(policy: str | None) -> bool:
    """Whether a checkpointer policy string enables persistence."""
    return str(policy or "").strip().lower() not in _OFF_VALUES


class Workspaces:
    """Bind the workspace root used by file/shell tools."""

    @staticmethod
    def ensure(workspace: Path | None = None) -> Path:
        """Use ``workspace`` or cwd as ``SOOTHE_WORKSPACE`` for file/shell tools."""
        root = (workspace or Path.cwd()).resolve()
        os.environ.setdefault("SOOTHE_WORKSPACE", str(root))
        try:
            from soothe_nano.workspace import FrameworkFilesystem

            FrameworkFilesystem.set_current_workspace(root)
        except Exception:  # pragma: no cover - optional API surface
            logger.debug("Could not set FrameworkFilesystem workspace", exc_info=True)
        return root


class Checkpointers:
    """Side persistence: an ``AsyncSqliteSaver`` on nano's sqlite data path."""

    @staticmethod
    @asynccontextmanager
    async def open_sqlite(config: Any) -> AsyncIterator[Any | None]:
        """Yield an ``AsyncSqliteSaver`` using nano's default sqlite data path.

        Path: ``$SOOTHE_DATA_DIR/databases/checkpoints.db`` (default
        ``~/.soothe/data/databases/checkpoints.db``). The config copy forces
        the sqlite backend so this works regardless of the durability settings
        (the CLI always runs sqlite).
        """
        sqlite_cfg = config.model_copy(
            update={
                "agent": config.agent.model_copy(
                    update={
                        "protocols": config.agent.protocols.model_copy(
                            update={
                                "durability": config.agent.protocols.durability.model_copy(
                                    update={
                                        "backend": "sqlite",
                                        "checkpointer": "sqlite",
                                    }
                                )
                            }
                        )
                    }
                )
            }
        )
        result = resolve_checkpointer(sqlite_cfg)
        db_path = _sqlite_db_path(result)
        if not db_path:
            logger.warning("SQLite checkpointer path unresolved; running without persistence")
            yield None
            return

        saver = await _connect_sqlite(db_path)
        try:
            yield saver
        finally:
            await saver.conn.close()

    @staticmethod
    @asynccontextmanager
    async def open(config: Any) -> AsyncIterator[Any | None]:
        """Yield a checkpointer for the config's resolved durability backend.

        Thin wrapper over :meth:`open_loop_affine` for callers with no pool
        ceiling to declare. See that method for the ownership rules.
        """
        async with Checkpointers.open_loop_affine(config, owner="unscoped") as cp:
            yield cp

    @staticmethod
    @asynccontextmanager
    async def open_loop_affine(
        config: Any,
        *,
        owner: str = "unscoped",
        max_size: int | None = None,
    ) -> AsyncIterator[Any | None]:
        """Yield a checkpointer whose resources belong to the calling event loop.

        Server-surface counterpart of :meth:`open_sqlite`: honors
        ``agent.protocols.durability.checkpointer`` (which inherits
        ``persistence.default_backend``), so a deployment that asks for
        ``sqlite`` **or** ``postgresql`` gets thread state that survives across
        turns, pool workers and restarts.

        PostgreSQL builds a **private** ``AsyncConnectionPool`` on the calling
        loop and closes it on exit. A psycopg async pool binds its internal
        asyncio primitives (lock, queue, scheduler, worker tasks) to the loop
        that opens it, so a pool shared across loops deadlocks or times out —
        and every flowjet pool worker owns a private loop. Per-loop ownership is
        therefore the only correct shape here; nano's process-wide singleton
        pool is deliberately not used.

        Thread *state* is still shared: every pool points at the same
        ``checkpoints`` database, so ``conversation_key`` continuity and
        recovery from an executor restart keep working. LangGraph schema setup
        stays process-once under nano's advisory lock, so parallel workers
        cannot race the DDL. Failure is degraded, not fatal: a warning is logged
        and ``None`` is yielded.
        """
        try:
            backend = str(config.resolve_checkpointer_backend()).strip().lower()
        except Exception:  # noqa: BLE001 - unknown config shape → sqlite default
            backend = "sqlite"

        if backend == "postgresql":
            try:
                pool, saver = await _open_loop_affine_postgres(
                    config, owner=owner, max_size=max_size
                )
            except Exception:  # noqa: BLE001 - persistence is degraded, not fatal
                logger.warning(
                    "PostgreSQL checkpointer unavailable (owner=%s); thread state "
                    "will not persist across turns",
                    owner,
                    exc_info=True,
                )
                yield None
                return
            try:
                yield saver
            finally:
                # Closing before the owning loop goes away is what keeps the
                # pool's loop-bound waiters from outliving it.
                await _close_pool(pool, owner=owner)
            return

        if backend != "sqlite":
            logger.warning(
                "Checkpointer backend %r is not wired for the flowjet server "
                "surface; thread state will not persist across turns",
                backend,
            )
            yield None
            return

        result = resolve_checkpointer(config)
        db_path = _sqlite_db_path(result)
        if not db_path:
            logger.warning("SQLite checkpointer path unresolved; running without persistence")
            yield None
            return

        saver = await _connect_sqlite(db_path)
        try:
            yield saver
        finally:
            await saver.conn.close()


def _checkpoints_pool_ceiling(config: Any) -> int:
    """Configured per-process ceiling for the ``checkpoints`` pool."""
    try:
        from soothe_nano.persistence.postgres_pool_registry import PostgresPoolRegistry

        return int(PostgresPoolRegistry.resolve_checkpoints_pool_size(config))
    except Exception:  # noqa: BLE001 - older nano / unknown config shape
        return 1


def derive_owner_pool_max_size(config: Any, *, owners: int) -> int:
    """Split the process ceiling across the loops that own a pool.

    ``owners`` counts every loop that may hold a checkpointer pool: the pool
    workers plus the server-loop session handle. The sum of the per-owner
    ceilings therefore stays within the configured ceiling.
    """
    ceiling = max(1, _checkpoints_pool_ceiling(config))
    if owners <= 1:
        return ceiling
    return max(1, -(-ceiling // owners))


def _effective_pool_max_size(config: Any, max_size: int | None) -> int:
    """Clamp a requested per-owner ceiling to the configured process ceiling."""
    ceiling = max(1, _checkpoints_pool_ceiling(config))
    if max_size is None or max_size <= 0:
        return ceiling
    if max_size > ceiling:
        logger.warning(
            "checkpointer pool max_size %d exceeds the configured checkpoints ceiling %d; clamping",
            max_size,
            ceiling,
        )
        return ceiling
    return max_size


def _ensure_databases_once(config: Any) -> None:
    """Provision the declared databases once per process (idempotent)."""
    global _databases_ready

    if _databases_ready:
        return
    with _databases_lock:
        if _databases_ready:
            return
        from soothe_nano.persistence.postgres_provisioning import PostgresProvisioning

        PostgresProvisioning.ensure_databases(config)
        _databases_ready = True


async def _open_loop_affine_postgres(
    config: Any,
    *,
    owner: str,
    max_size: int | None,
) -> tuple[Any, Any]:
    """Build and open a private checkpoints pool on the calling event loop.

    Returns ``(pool, saver)``. The caller owns ``pool`` and must close it.
    """
    from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
    from psycopg_pool import AsyncConnectionPool
    from soothe_nano.persistence.postgres_pool_lifecycle import PostgresPoolLifecycle
    from soothe_nano.utils.serde import create_soothe_serde

    _ensure_databases_once(config)
    dsn = config.resolve_postgres_dsn_for_database("checkpoints")
    effective = _effective_pool_max_size(config, max_size)
    pool_kwargs: dict[str, Any] = {
        "max_size": effective,
        "open": False,
        **PostgresPoolLifecycle.timing_from_config(config, max_size=effective),
    }
    pool = AsyncConnectionPool(dsn, **PostgresPoolLifecycle.apply_row_factory(pool_kwargs))
    await pool.open()
    try:
        saver = AsyncPostgresSaver(pool, serde=create_soothe_serde())
        await _setup_postgres(pool, saver)
    except BaseException:
        await _close_pool(pool, owner=owner)
        raise
    logger.debug(
        "PostgreSQL checkpointer ready (loop-affine pool owner=%s max_size=%d)",
        owner,
        effective,
    )
    return pool, saver


async def _close_pool(pool: Any, *, owner: str) -> None:
    """Close a loop-affine pool; never raise into the turn teardown path."""
    try:
        from soothe_nano.persistence.postgres_pool_lifecycle import PostgresPoolLifecycle

        await PostgresPoolLifecycle.close(pool, label=f"checkpointer:{owner}")
    except Exception:  # noqa: BLE001 - teardown must not mask the real error
        logger.debug("checkpointer pool close failed (owner=%s)", owner, exc_info=True)


async def _setup_postgres(pool: Any, saver: Any) -> None:
    """Run ``saver.setup()`` once per process under nano's advisory lock.

    Parallel `setup()` calls race LangGraph's DDL (``UniqueViolation`` on
    checkpoint types), so nano's helper serializes them — and it is a no-op
    after the first success in this process.
    """
    try:
        from soothe_nano.persistence.shared_checkpointer_pool import (
            SharedCheckpointerPool,
        )

        await SharedCheckpointerPool.setup_checkpointer(pool, saver.setup)
        return
    except (ImportError, AttributeError):  # pragma: no cover - older nano
        # nano without the helper (or without the method): plain setup().
        await saver.setup()


def _sqlite_db_path(result: Any) -> str | None:
    """Extract the sqlite db path from a ``resolve_checkpointer`` result."""
    if isinstance(result, tuple):
        _placeholder, pool_or_path = result
        if isinstance(pool_or_path, str):
            return pool_or_path
    return None


async def _connect_sqlite(db_path: str) -> Any:
    """Open one ``AsyncSqliteSaver`` connection on ``db_path``.

    WAL + busy timeout are load-bearing for the server: its thread pool opens
    one connection per worker onto the same file, and the default rollback
    journal would block readers behind writers and surface as
    ``database is locked``.
    """
    import aiosqlite
    from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver
    from soothe_nano.utils.serde import create_soothe_serde

    Path(db_path).parent.mkdir(parents=True, exist_ok=True)
    conn = await aiosqlite.connect(db_path)
    await conn.execute("PRAGMA journal_mode=WAL")
    await conn.execute("PRAGMA busy_timeout=5000")
    checkpointer = AsyncSqliteSaver(conn, serde=create_soothe_serde())
    await checkpointer.setup()
    logger.debug("SQLite checkpointer ready at %s", db_path)
    return checkpointer


__all__ = [
    "Checkpointers",
    "Workspaces",
    "checkpointer_policy_enabled",
    "derive_owner_pool_max_size",
]
