"""Tool sandbox — run agent tool calls in a microVM via soothe-nano 2.0.

Enabled by ``security.sandbox`` in nano.yml. AgentRuntime
isolation is unchanged; only the *execution surface* moves into a per-workspace
sandbox. The agent loop, LLM calls and credentials stay on the host.

Lifecycle is owned by soothe-nano; flowjet manages the pool (LRU, idle reaping,
staging, disk watermark). No backend SDK symbols are imported here.

``settings`` — config loader; ``arbox`` — pool + staging; ``resolver`` —
workspace-resolver decorator.
"""

from flowjet.core.sandbox.arbox import (
    SandboxDiskFullError,
    ToolSandboxManager,
    WorkspaceStager,
)
from flowjet.core.sandbox.resolver import SandboxAwareWorkspaceResolver
from flowjet.core.sandbox.settings import (
    SandboxSettingsLoader,
    ToolSandboxSettings,
)

__all__ = [
    "ToolSandboxManager",
    "SandboxAwareWorkspaceResolver",
    "SandboxDiskFullError",
    "SandboxSettingsLoader",
    "ToolSandboxSettings",
    "WorkspaceStager",
]
