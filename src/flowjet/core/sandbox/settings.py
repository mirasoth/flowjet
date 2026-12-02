"""Server-owned ``security.sandbox`` settings parsed from nano.yml.

Top-level ``sandbox:`` and backend ``network``/``egress`` keys are load-time
migration errors; flowjet mirrors the hard cut. Lifecycle and enforcement are
owned by soothe-nano — flowjet reads pool fields for its own manager and passes
both ``backend`` and the validated ``network`` policy to nano's factory.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

# When ``max_sandboxes`` is ``None``, the cap is computed from the host's
# logical CPU count and per-sandbox resource consumption. The formula reserves
# a configurable fraction of CPU headroom (default 70% usable) and divides by
# the per-sandbox vCPU allocation, then applies a hard minimum so small hosts
# still get a usable pool. The minimum also prevents pathological zero-cap
# results on single-core CI runners.
_COMPUTED_MAX_SANDBOXES_MIN = 8
_DEFAULT_CPU_USABLE_FRACTION = 0.70

# Env var names for operator overrides without editing nano.yml.
#   FLOWJET_SANDBOX_MAX          → fixed int cap (0 = unlimited)
#   FLOWJET_SANDBOX_MAX_PERCENT  → percentage of host CPU usable (1–100,
#                                  default 70); applies only when max is None.
_ENV_MAX_SANDBOXES = "FLOWJET_SANDBOX_MAX"
_ENV_MAX_SANDBOXES_PERCENT = "FLOWJET_SANDBOX_MAX_PERCENT"


def _env_cpu_usable_fraction() -> float:
    """Read ``FLOWJET_SANDBOX_MAX_PERCENT`` (1–100, default 70)."""
    raw = os.environ.get(_ENV_MAX_SANDBOXES_PERCENT)
    if not raw:
        return _DEFAULT_CPU_USABLE_FRACTION
    try:
        pct = int(raw.strip())
    except ValueError:
        return _DEFAULT_CPU_USABLE_FRACTION
    if pct < 1 or pct > 100:
        return _DEFAULT_CPU_USABLE_FRACTION
    return pct / 100.0


def compute_max_sandboxes(
    vcpus: int,
    *,
    cpu_count: int | None = None,
    usable_fraction: float | None = None,
) -> int:
    """Compute a dynamic sandbox cap from host CPU and per-sandbox vCPUs.

    The host keeps ``1 - usable_fraction`` CPU headroom (default 30%); the
    usable core budget is divided by the per-sandbox ``vcpus`` allocation to
    get the concurrent sandbox count. A hard floor of
    :data:`_COMPUTED_MAX_SANDBOXES_MIN` keeps small hosts (including CI runners)
    usable.

    >>> compute_max_sandboxes(2, cpu_count=8)
    8
    >>> compute_max_sandboxes(4, cpu_count=32)
    8
    >>> compute_max_sandboxes(2, cpu_count=32)
    11
    """
    if vcpus < 1:
        raise ValueError("vcpus must be >= 1")
    if usable_fraction is None:
        usable_fraction = _env_cpu_usable_fraction()
    if cpu_count is None:
        cpu_count = os.cpu_count() or 1
    usable = max(1, int(cpu_count * usable_fraction))
    computed = max(1, usable // vcpus)
    return max(computed, _COMPUTED_MAX_SANDBOXES_MIN)


@dataclass(slots=True)
class ToolSandboxSettings:
    """Pool fields from ``security.sandbox``; ``backend`` is passed to nano.

    Expected shape::

        security:
          sandbox:
            enabled: true
            max_sandboxes: 8       # 0=unlimited, none=compute
            min_free_bytes: 0      # 0=off
            idle_timeout_seconds: 300
            network:               # policy; nano negotiates and enforces it
              classes: {loopback: deny, public: allow}
            backend: {type: arcbox, arcbox: {...}}

    Backend fields are opaque to flowjet; ``network`` is validated here but
    negotiated and enforced by nano. The same object feeds the log-facing
    :attr:`network` summary and :attr:`network_policy_config`.
    """

    enabled: bool = False
    # Raw backend config dict — passed verbatim to nano's factory. Contains
    # ``type`` + the backend-specific sub-config (e.g. ``arcbox: {...}``).
    backend: dict[str, Any] = field(default_factory=dict)
    # Pool cap: ``0`` = unlimited (no LRU eviction), ``None`` = compute from
    # host CPU, positive int = explicit cap. Env override:
    # ``FLOWJET_SANDBOX_MAX`` (int, 0=unlimited).
    max_sandboxes: int | None = 8
    # Disk watermark: refuse to open a sandbox whose guest has less free
    # space than this (bytes) at session open. ``0`` disables the probe.
    min_free_bytes: int = 0
    # Idle reaper: destroy a sandbox whose last-used timestamp is older than
    # this (seconds). Also read from the backend config as a fallback for
    # logging when the backend defines its own idle timeout.
    idle_timeout_seconds: float = 300.0
    # Raw `security.sandbox.network` policy object. Validated at load time,
    # passed to nano's backend factory, and summarized for logs.
    network_policy: dict[str, Any] | None = None

    def __post_init__(self) -> None:
        if self.enabled and not self.backend:
            raise ValueError(
                "sandbox.enabled=true in nano.yml requires sandbox.backend "
                "(e.g. type: arcbox + arcbox: {...})"
            )
        if self.max_sandboxes is not None and self.max_sandboxes < 0:
            raise ValueError(
                "sandbox.max_sandboxes must be a non-negative int (0 = unlimited) or None"
            )
        if self.min_free_bytes < 0:
            raise ValueError("sandbox.min_free_bytes must be a non-negative int (0 = disabled)")

    # ------------------------------------------------------------------
    # Backend config accessors (read-through to the raw dict)
    # ------------------------------------------------------------------

    @property
    def backend_type(self) -> str:
        """The backend type discriminator (e.g. ``"arcbox"``, ``"os_sandbox"``)."""
        return str(self.backend.get("type", "arcbox"))

    @property
    def is_os_sandbox(self) -> bool:
        """True when the backend is ``os_sandbox`` (identity path mapping).

        os_sandbox binds the real host workspace directory as-is — guest paths
        are host paths — so the host↔guest push/pull staging is a no-op and the
        guest workspace *is* the host workspace path. This flag lets the manager
        skip staging and report the correct workspace to the adapter.
        """
        return self.backend_type == "os_sandbox"

    @property
    def _backend_config(self) -> dict[str, Any]:
        """The backend-specific sub-config (e.g. ``arcbox: {...}``)."""
        sub = self.backend.get(self.backend_type, {})
        return dict(sub) if isinstance(sub, dict) else {}

    @property
    def image(self) -> str | None:
        """Guest image reference from the backend config (for logging)."""
        return self._backend_config.get("image")

    @property
    def vcpus(self) -> int:
        """Per-sandbox vCPU allocation from the backend config (for logging/cap)."""
        return int(self._backend_config.get("vcpus", 2))

    @property
    def mem_mib(self) -> int:
        """Per-sandbox memory (MiB) from the backend config (for logging)."""
        return int(self._backend_config.get("mem_mib", 2048))

    @property
    def network(self) -> str | None:
        """Log summary of ``network.classes`` (e.g. ``"lan=deny public=allow"``).

        ``None`` when no policy was written; nano owns negotiation/enforcement.
        """
        if not isinstance(self.network_policy, dict):
            return None
        classes = self.network_policy.get("classes")
        if not isinstance(classes, dict) or not classes:
            return None
        return " ".join(f"{key}={value}" for key, value in sorted(classes.items()))

    @property
    def network_policy_config(self) -> Any:
        """Validated nano policy object for ``create_sandbox_backend(network=...)``.

        ``None`` means no operator intent (nano applies its tier default).
        Validation errors are re-raised with the config path so an invalid
        policy fails loudly at sandbox creation rather than being ignored.
        """
        if self.network_policy is None:
            return None
        from soothe_nano.config.models import NetworkPolicyConfig

        try:
            return NetworkPolicyConfig.model_validate(self.network_policy)
        except ValueError as exc:
            raise ValueError(f"security.sandbox.network is invalid: {exc}") from exc

    @property
    def workspace_root(self) -> str:
        """Guest workspace root path from the backend config (for staging).

        For ``arcbox`` this is the in-guest mount point (default ``/workspace``).
        For ``os_sandbox`` the workspace is bound with identity mapping — guest
        path == host path — so this value is only a placeholder; the real guest
        workspace is the host workspace path reported per-lease.
        """
        return str(self._backend_config.get("workspace_root", "/workspace"))

    @property
    def default_timeout(self) -> int:
        """Fallback execute timeout from the backend config."""
        return int(self._backend_config.get("default_timeout", 120))

    @property
    def connect_timeout(self) -> float:
        """Connect timeout from the backend config."""
        return float(self._backend_config.get("connect_timeout", 60.0))

    @property
    def backend_idle_timeout_seconds(self) -> float:
        """Idle timeout from the backend config (for the reaper)."""
        return float(self._backend_config.get("idle_timeout_seconds", self.idle_timeout_seconds))

    def effective_max_sandboxes(self, *, cpu_count: int | None = None) -> int:
        """Resolve the sandbox cap: env override, explicit int, None, or unlimited.

        Resolution order (highest priority first):
        1. ``FLOWJET_SANDBOX_MAX`` env var (int; ``0`` = unlimited → returns 0)
        2. Explicit ``max_sandboxes`` int (``0`` = unlimited → returns 0)
        3. ``None`` → computed from host CPU and per-sandbox vCPUs

        Returns ``0`` when the cap is unlimited; callers must treat ``0`` as
        "no LRU eviction" (see :meth:`ToolSandboxManager._make_room`).

        ``cpu_count`` is injectable for deterministic tests; production reads
        :func:`os.cpu_count`.
        """
        resolved = self._resolve_max_sandboxes()
        if resolved == 0:
            return 0  # unlimited
        if resolved is not None:
            return resolved
        return compute_max_sandboxes(self.vcpus, cpu_count=cpu_count)

    def _resolve_max_sandboxes(self) -> int | None:
        """Return the raw cap from env override or field, or ``None`` for compute."""
        env_raw = os.environ.get(_ENV_MAX_SANDBOXES)
        if env_raw:
            token = env_raw.strip().lower()
            if token in ("none", "null"):
                return None
            try:
                return int(token)
            except ValueError:
                pass  # fall through to field value
        return self.max_sandboxes

    @staticmethod
    def default_os_sandbox(
        *,
        max_sandboxes: int | None = 8,
        idle_timeout_seconds: float = 300.0,
        linux_tier: str = "auto",
        allow_degraded: bool = False,
        default_timeout: int = 120,
    ) -> ToolSandboxSettings:
        """Build production-default os_sandbox settings.

        os_sandbox uses identity path mapping (guest paths are host paths), so
        no ``workspace_root`` is set — the builder binds the effective tool
        workspace at construction time. This is the production default: real
        OS-level isolation (Seatbelt on macOS, bwrap+seccomp on Linux) without
        requiring hardware virtualization or a guest image.
        """
        return ToolSandboxSettings(
            enabled=True,
            backend={
                "type": "os_sandbox",
                "os_sandbox": {
                    "workspace_root": None,
                    "linux_tier": linux_tier,
                    "allow_degraded": allow_degraded,
                    "default_timeout": default_timeout,
                },
            },
            max_sandboxes=max_sandboxes,
            idle_timeout_seconds=idle_timeout_seconds,
            min_free_bytes=0,
        )


class SandboxSettingsLoader:
    """Load :class:`ToolSandboxSettings` from the nano config file."""

    @staticmethod
    def parse_section(section: Any) -> ToolSandboxSettings:
        """Read ``security.sandbox``: pool keys + backend + validated network.

        ``on_deny`` / placement keys stay with soothe-nano's ``SootheConfig``.
        """
        if not isinstance(section, dict):
            return ToolSandboxSettings()
        backend = section.get("backend")
        if isinstance(backend, dict):
            for backend_name in ("arcbox", "os_sandbox"):
                sub = backend.get(backend_name)
                if isinstance(sub, dict) and ("network" in sub or "egress" in sub):
                    raise ValueError(
                        f"security.sandbox.backend.{backend_name}.network/egress is a "
                        "legacy key; move the policy to "
                        "security.sandbox.network.classes"
                    )
        network_policy = section.get("network")
        if network_policy is not None:
            if not isinstance(network_policy, dict):
                raise ValueError(
                    "security.sandbox.network must be an object with `classes`; "
                    "boolean shortcuts are no longer accepted"
                )
            from soothe_nano.config.models import NetworkPolicyConfig

            try:
                NetworkPolicyConfig.model_validate(network_policy)
            except ValueError as exc:
                raise ValueError(f"security.sandbox.network is invalid: {exc}") from exc
            if not section.get("enabled", False):
                raise ValueError(
                    "security.sandbox.network requires security.sandbox.enabled: true; "
                    "drop the network block or enable the sandbox"
                )
        # Pool-management fields owned by flowjet.
        pool_keys = {"max_sandboxes", "min_free_bytes", "idle_timeout_seconds"}
        values: dict[str, Any] = {}
        for k in ("enabled", "backend", *pool_keys):
            if k in section:
                values[k] = section[k]
        if network_policy is not None:
            values["network_policy"] = network_policy
        # ``max_sandboxes: None`` in YAML parses as the string "none"; map
        # that to ``None`` so :meth:`effective_max_sandboxes` computes the cap.
        # ``max_sandboxes: 0`` means unlimited (no LRU eviction).
        if isinstance(values.get("max_sandboxes"), str):
            token = values["max_sandboxes"].strip().lower()
            if token in ("none", "null"):
                values["max_sandboxes"] = None
            else:
                # Accept a numeric string for YAML robustness (incl. 0).
                values["max_sandboxes"] = int(token)
        return ToolSandboxSettings(**values)

    @classmethod
    def load(cls, config_path: str | Path | None) -> ToolSandboxSettings:
        """Load the tool-sandbox settings from the nano config file.

        Resolution mirrors :meth:`flowjet.core.agent.config.FlowJetConfigLoader.load`:
        an explicit path must exist; without one the default
        ``$FLOWJET_HOME/config/nano.yml`` is used when present. No config file
        at all means the sandbox is disabled.
        """
        if config_path is not None:
            path = Path(config_path).expanduser()
            if not path.is_file():
                raise FileNotFoundError(f"Config not found: {path}")
        else:
            from flowjet.home import default_config_path

            path = default_config_path()
            if not path.is_file():
                return ToolSandboxSettings()

        import yaml

        try:
            with path.open() as f:
                raw = yaml.safe_load(f)
        except yaml.YAMLError as exc:
            raise ValueError(f"Invalid YAML in {path}: {exc}") from exc

        if not isinstance(raw, dict):
            return ToolSandboxSettings()
        if "sandbox" in raw:
            raise ValueError(
                "top-level `sandbox:` in nano.yml was moved under `security:`; "
                "no dual-read is available"
            )
        security = raw.get("security")
        if not isinstance(security, dict):
            return ToolSandboxSettings()
        return cls.parse_section(security.get("sandbox"))


__all__ = ["SandboxSettingsLoader", "ToolSandboxSettings"]
