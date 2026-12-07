# flowjet-server RFC Change History

This document tracks all RFC lifecycle events in chronological order (newest first).

---

## Event Types

| Event | Description |
|-------|-------------|
| **Created** | New RFC document created |
| **Updated** | Draft or Review RFC modified |
| **Frozen** | RFC status changed to Frozen |
| **Version Released** | New version of frozen RFC created |
| **Deprecated** | RFC deprecated |
| **Reference Updated** | Supporting doc (index, namings, etc.) updated |

---

## Change History

| Date | Event | RFC / Document | Summary |
|------|-------|----------------|---------|
| 2026-12-07 | Updated | [RFC-006](RFC-006-acp-agent-surface.md) | §5.3 makes `loadSession` conditional on session store; §5.3/§A.1 clarify client capability gates for the core `session/request_permission` method (resolves the IG-004 compliance conflict) |
| 2026-12-07 | Reference Updated | [IG-004](../impl/IG-004-acp-agent-surface.md), [rfc-namings](rfc-namings.md) | impl-validate-guide fixes: spec-compliance wording, `loadSession` conformance, stop reasons, capability gates, RFC requirement mapping; `Session Index` term registered |
| 2026-12-07 | Frozen | [RFC-004](RFC-004-unified-package.md) | Status normalization: non-standard "Accepted" replaced by Frozen; §6 dead document links replaced with prose |
| 2026-12-07 | Updated | [RFC-002](RFC-002-isolated-thread-pool-runtime.md) | Removed the unresolvable external RFC-221 identifier from Abstract, §3 and §10 |
| 2026-12-07 | Updated | [RFC-005](RFC-005-arcbox-tool-sandbox.md) | Added required metadata (Authors, Last Updated, Supersedes); normalized Depends on |
| 2026-12-07 | Reference Updated | [rfc-index](rfc-index.md), [rfc-namings](rfc-namings.md), [rfc-history](rfc-history.md), [IG-003](../impl/IG-003-production-isolation-hardening.md), [draft](../drafts/2026-12-02-os-sandbox-egress-relay-design.md) | Retired all broken document links; status/date metadata synced |
| 2026-12-07 | Created | [RFC-006](RFC-006-acp-agent-surface.md) | ACP agent surface contract: full SDK-routed method surface, honest capability advertisement, persisted session history/listing, host-gate tool approval via `session/request_permission`, loud MCP rejection |
| 2026-12-07 | Created | [IG-004](../impl/IG-004-acp-agent-surface.md) | Complete ACP support implementation guide: session registry/store, owned connection seam, approval coordinator, projection and tests |
| 2026-11-26 | Updated | [RFC-002](RFC-002-isolated-thread-pool-runtime.md) | §5.6: sync-mode run_id resolution (bare ACP-cwd workspace id) and turn-scoped sync lifecycle delegated to soothe's `TurnScopedWorkspaces` facade (IG-CORE-009) — resolver keeps session→run_id mapping and backend construction only |
| 2026-10-24 | Updated | [RFC-005](RFC-005-arcbox-tool-sandbox.md) | §5.1 two-tier readiness probe + sandbox-id agent cache key; §5.2 crash/restart recovery (daemon orphan deadline, heartbeat, orphan adoption); bounded control-plane RPCs; orphan deadline derives when unset |
| 2026-10-18 | Created | [RFC-005](RFC-005-arcbox-tool-sandbox.md) | ArcBox tool sandbox via soothe-nano 2.0; whole-worker arcbox isolation removed |
| 2026-07-31 | Reference Updated | [IG-003 §11 Testing](../impl/IG-003-production-isolation-hardening.md#11-testing) | Feature → test attachment for RFC-001–003 (inline test map, no separate matrix document) |
| 2026-07-31 | Created | [IG-003](../impl/IG-003-production-isolation-hardening.md) | Production isolation hardening guide for RFC-003 |
| 2026-07-31 | Created | [RFC-003](RFC-003-production-isolation-hardening.md) | Production-ready ThreadPool lifecycle, bridge, and policy |
| 2026-07-31 | Created | [IG-002](../impl/IG-002-isolated-thread-pool-runtime.md) | Thread-pool isolation implementation guide for RFC-002 |
| 2026-07-31 | Created | [RFC-002](RFC-002-isolated-thread-pool-runtime.md) | Isolated thread-pool runtime behind RuntimeBackend |
| 2026-07-31 | Created | [IG-001](../impl/IG-001-openai-compatible-server.md) | Phase-1 implementation guide for RFC-001 |
| 2026-07-31 | Created | [RFC-001](RFC-001-openai-compatible-api.md) | Architecture for OpenAI-compatible API, Agent Runtime Protocol, and nano bridge |
| 2026-07-31 | Reference Updated | rfc-index, rfc-namings, rfc-history | Initial Platonic Coding scaffold and terminology |

---

## Version Update Records

_No versioned RFC updates yet._

---

## Related Documents

- `rfc-standard.md` (Platonic Coding skill asset, not vendored in this repo) - RFC process and conventions
- [rfc-index.md](rfc-index.md) - RFC index
- [rfc-namings.md](rfc-namings.md) - Terminology reference
