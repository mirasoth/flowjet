# Design Draft: Linux os_sandbox Egress Relay (Sidecar)

- **Kind**: Design draft (BRAINSTORM output — not an RFC yet)
- **Status**: Draft — updated 2026-12-02 to the RFC-CORE-013 contract shipped in soothe-nano 2.1.9 (RFC-CORE-012 is archived)
- **Created**: 2026-12-02
- **Target repo**: `flowjet` (this file lives in `flowjet/.platonic/drafts/`)
- **Related**: [RFC-005](../../specs/RFC-005-arcbox-tool-sandbox.md) (sandbox placement context only); soothe-nano RFC-CORE-013 (`security.sandbox.network` tiers + relay enforcement)
- **Decision recorded**: relay runs as a **sidecar container in the same pod**, exposed to the sandbox over a Unix domain socket (UDS); soothe-nano owns policy evaluation and client-side env binding, flowjet only passes the operator config through and hosts the sidecar.

---

## 1. Problem

Linux tiers cannot express **public egress allowed, loopback and local network denied** with kernel primitives alone: bwrap's `--unshare-net` gives a loopback-only netns (no egress path), while the Landlock fallback shares the host stack (unrestricted, including private ranges). RFC-CORE-012 explicitly left user-mode relaying as a follow-up non-goal.

soothe-nano 2.1.9 (flowjet floor `soothe>=1.4.4`) closed the **contract** gap: `security.sandbox.network` now carries `classes: {loopback, lan, public, metadata, multicast}` and `enforcement: {mode: relay, relay: {socket, shim, fail_closed}}`, and nano binds the UDS/shim plus the client env (`FLOWJET_EGRESS_RELAY_SOCKET`, `FLOWJET_EGRESS_RELAY_MODE`, `LD_PRELOAD`) into bwrap. What is still missing at the deployment layer is the **relay process itself**: the flowspace chart runs no sidecar and writes no `security.sandbox.network`, so sandboxed tools either have no public access (bwrap tier default) or unrestricted access (Landlock fallback).

This design closes that gap **without privileged pods** and without weakening the unprivileged-netns property that makes bwrap the full tier.

## 2. Goals

1. Enforce `classes: {loopback: deny, lan: deny, public: allow}` for sandboxed tool calls on Linux, with the same operator-facing semantics already used on macOS Seatbelt.
2. Keep enforcement **fail-closed**: no path from a sandbox to the public network that bypasses policy evaluation.
3. Keep trust boundaries small: the policy engine runs in a separate sidecar; flowjet and the agent loop make no policy decisions.
4. Preserve honest posture reporting — nano reports *how* a policy is enforced (`network_posture.enforced_by="relay"`), not merely that one was requested.
5. Make `network.domains` meaningful (hostname allowlisting) in relay mode.

## 3. Non-goals

- Changing the macOS Seatbelt tier (already enforces the target policy).
- ArcBox backend network semantics (NIC derived from the negotiated plan).
- Inbound network policy, multicast/group addresses, and per-user quotas.
- Re-implementing the relay contract in flowjet. `NetworkPolicyConfig`, env injection and posture live in soothe-nano 2.1.9; flowjet forwards the config and supplies the sidecar only.
- Making raw-socket or statically linked binaries proxy-aware. Such tools fail closed instead of bypassing the relay.

## 4. Architecture

```
┌─────────────────────────────── pod ───────────────────────────────┐
│                                                                   │
│  flowjet container                     egress-relay sidecar       │
│  ┌──────────────────────┐             ┌───────────────────────┐   │
│  │ SandboxSettingsLoader│             │ policy engine         │   │
│  │  validates + forwards│             │  resolve → classify   │   │
│  │  network{} to nano   │             │  → allow/deny → dial  │   │
│  └─────────┬────────────┘             └──────────┬────────────┘   │
│            │ create_sandbox_backend(network=…)     │ listen       │
│  ┌─────────▼────────────────────┐                 │               │
│  │ bwrap netns (loopback only)  │                 │               │
│  │  tool → LD_PRELOAD shim ─────┼── UDS ──────────┘               │
│  │  (connect/getaddrinfo hook)  │                                 │
│  └──────────────────────────────┘                                 │
│            ▲                                                      │
│            └── emptyDir: /var/run/flowjet-egress/relay.sock        │
└───────────────────────────────────────────────────────────────────┘
```

### 4.1 Component: `egress-relay` (sidecar)

- Shipped in the **existing flowjet image**, launched with a different
  entrypoint (`flowjet-egress-relay`) so no second image build/push pipeline is
  needed.
- Listens only on a UDS at `/var/run/flowjet-egress/relay.sock`, provided by an
  `emptyDir` volume shared with the flowjet container. No TCP listener, no
  loopback dependency — the sandbox netns cannot route to pod localhost.
- Protocol: length-prefixed frames carrying `{op: health|resolve|connect, host,
  port, session_id}`. `health` is used by nano's creation-time UDS probe;
  an allowed `connect` is followed by raw byte streaming. The shim never sends
  the resolved IP as authoritative; the relay resolves and pins it.
- Policy engine checks, in order:
  1. `domains` allowlist (when non-null): exact host or `*.suffix`,
     case-insensitive. Default `null` = no hostname restriction.
  2. Resolve hostname with the relay's own resolver; deny if resolution fails
     (fail-closed). For IP literals skip DNS.
  3. Classify every resolved address. Deny loopback (`127/8`, `::1`), private
     and link-local (`10/8`, `172.16/12`, `192.168/16`, `169.254/16`, `100.64/10`,
     `fc00::/7`, `fe80::/10`), cloud metadata addresses, and IPv4-mapped IPv6
     forms that wrap a denied IPv4 address. Allow only public addresses.
  4. Dial the **pinned resolved IP** (never re-resolve) and relay bytes
     bidirectionally.
- Emits one structured JSON audit record per decision: session id, requested
  host, resolved IP, port, decision, reason code. Never logs headers, bodies,
  or credentials.

### 4.2 Component: flowjet config adapter

- `SandboxSettingsLoader` reads `security.sandbox` (top-level `sandbox:` and
  backend `network`/`egress` are load-time errors), validates the policy shape
  against nano's `NetworkPolicyConfig`, keeps it in `ToolSandboxSettings`, and
  **passes it to `create_sandbox_backend(backend_cfg, network=…)`**. It does not
  interpret classes, relay settings or env bindings — nano owns all of that.
- Current config surface (RFC-CORE-013, under `security.sandbox`):

```yaml
security:
  sandbox:
    enabled: true
    backend: {type: os_sandbox, os_sandbox: {linux_tier: bwrap}}
    network:
      classes: {loopback: deny, lan: deny, public: allow}
      domains: null          # or ["api.example.com", "*.pypi.org"]
      enforcement:
        mode: relay
        relay:
          socket: /var/run/flowjet-egress/relay.sock
          shim: /usr/lib/flowjet/libegressrelay.so
          fail_closed: true
```

- Validation rules (flowjet fails loud at load; nano fails loud at negotiation):
  - `network` is an object with `classes`; boolean shortcuts and the old
    `local_network` class name are rejected (`local_network` → `lan`).
  - `network` on a disabled sandbox is a dead key and is rejected.
  - `enforcement.mode: relay` requires `relay.socket`; nano probes the UDS when
    the backend is created and refuses the sandbox when it is absent.
  - `enforcement` without a written `network` block is a dead key (nano).
- Injection into the sandbox environment is **nano's job**, derived from
  `enforcement.relay`: `FLOWJET_EGRESS_RELAY_SOCKET`,
  `FLOWJET_EGRESS_RELAY_MODE=enforce`, `LD_PRELOAD=<relay.shim>`.
- flowjet does **not** implement policy, resolve names, or keep a fallback
  direct socket path.

### 4.3 Component: LD_PRELOAD shim

- Intercepts `getaddrinfo()` and `connect()` for `AF_INET`/`AF_INET6`.
- `getaddrinfo()` returns a deterministic placeholder address and records the
  original hostname in a thread-local table keyed by the returned address.
- `connect()` on a placeholder opens a UDS session to the relay, sends
  `{op: connect, host, port, session_id}`, and on allow transparently proxies
  bytes. On deny it returns `-1` with `ECONNREFUSED` and the tool receives a
  stable error carrying `EGRESS_DENIED`.
- Tools that bypass libc (static binaries, hand-rolled syscalls, raw sockets)
  have no route out of the netns and therefore fail closed.

### 4.4 soothe-nano contract (already shipped in 2.1.9)

- `NetworkPolicyConfig` accepts explicit `classes` plus `enforcement.mode:
  relay` on the bwrap tier; mode-less explicit network is still refused for
  tiers that cannot enforce it.
- Nano binds the relay UDS and shim into the bwrap mount namespace, retaining
  `--unshare-net` (no direct egress path), and injects the client env from
  `enforcement.relay`.
- `network_posture` reports `enforced_by="relay"`, `loopback=deny`,
  `lan=deny`, `public=allow`, plus the limitation that private-range denial
  depends on the relay policy engine rather than kernel filters.

## 5. Data flow

1. Agent tool call (`shell`, `run_python`) triggers sandbox creation with the
   resolved `backend` config and the validated `network` policy forwarded by
   flowjet's manager.
2. Nano negotiates the policy with the bwrap tier, healthchecks the UDS and
   binds env/shim; flowjet does not touch the sandbox environment.
3. Tool calls `curl https://example.com` → shim hooks `getaddrinfo` →
   placeholder IP + hostname recorded → `connect` → UDS frame to relay.
4. Relay checks `domains`, resolves, classifies, pins the IP, dials, streams.
5. Denied request → `EGRESS_DENIED` error returned to the tool and an audit
   record emitted; no retry path bypasses the relay.
6. Sandbox teardown closes UDS sessions; relay keeps no per-session state
   beyond the audit counter.

## 6. Failure semantics

| Failure | Behavior |
|---|---|
| Relay UDS absent / healthcheck fails at sandbox creation | Loud backend creation error (`OsSandboxConfigError`); session not created |
| Relay crashes mid-turn | In-flight UDS sessions reset; subsequent connects denied; no direct-egress fallback |
| Policy violation | `EGRESS_DENIED` surfaced to the tool; audit record with reason; agent may report it, not override it |
| DNS resolution failure | Deny (fail-closed) |
| `network` explicit without relay config | Config-time loud error in flowjet (shape) and nano (negotiation) |
| Boolean `network` / backend `network` / top-level `sandbox:` | Load-time migration error in both flowjet and nano |
| Tool ignores `LD_PRELOAD` | No route out of the bwrap netns; fails closed |

## 7. Security considerations

- The relay holds no LLM credentials, object-store keys, or agent tokens; it
  sees only destination metadata and stream bytes.
- UDS is bind-mounted read-write only for the socket path; the shim library is
  read-only. No host path is exposed to the sandbox beyond existing workspace
  and scratch binds.
- DNS rebinding is prevented by dialing the pinned resolved address, not the
  hostname.
- IPv4-mapped IPv6 and alternate textual forms are normalized before
  classification so they cannot smuggle a private address past the policy.
- Audit logs are append-only JSON lines to the sidecar's stdout; no request
  bodies are captured.
- The relay sidecar itself is constrained by the pod NetworkPolicy (public
  egress only, explicit internal exceptions for the workspace object store and
  DNS), so even a policy bug cannot reach arbitrary cluster services.

## 8. Testing plan

- **Unit (policy engine)**: every denied/allowed address class, IPv4-mapped
  IPv6, `100.64/10`, metadata endpoint, domain exact/suffix matching, DNS
  failure, rebinding (resolution result differs from dial target).
- **Unit (config adapter)**: RFC-CORE-013 shape acceptance, boolean/dead-key
  rejection, and an assertion that the manager forwards `network=` to
  `create_sandbox_backend` (flowjet `tests/unit/server/test_tool_sandbox.py`).
- **Unit (shim)**: `getaddrinfo`/`connect` interception with a fake UDS server;
  denial error propagation; no-leak of original hostname into audit logs.
- **Integration (Linux container with bwrap)**: real `curl`/`python` through
  the sandbox — public HTTPS succeeds; `127.0.0.1`, `169.254.169.254`, `10.x`
  denied; `network_posture.enforced_by == "relay"`.
- **Failure injection**: kill sidecar mid-turn → all new connects denied; no
  silent fallback.
- **Deployment e2e**: flowspace chart renders sidecar + emptyDir + shim mount;
  helm template asserts UDS path consistency; browser/API smoke on flowspace.

## 9. Rollout and compatibility

1. Flowjet already has the forwarding path and soothe floor `>=1.4.4` (nano
   2.1.9); no further upstream contract work is required.
2. In flowspace, set `security.sandbox.network` in the nano.yml supplied via
   `fromFiles` (not the old `flowjet.nano.sandbox.network` shape), add the
   sidecar container and shared `emptyDir`, then roll the deployment.
3. Rollback: remove the `network` block (returns to documented tier defaults)
   or disable `sandbox`; the sidecar becoming idle is harmless.

Existing Seatbelt users are unaffected: `relay` is only negotiated by the bwrap
tier and is rejected where it cannot be enforced.

## 10. Decisions fixed in this draft

- Relay placement: **sidecar in the same pod**, UDS over `emptyDir`.
- Image: **reuse the flowjet image** with an alternate entrypoint.
- Client transport: **LD_PRELOAD shim**, because standard proxy environment
  variables cannot address a UDS and the target policy forbids opening IP
  loopback.
- Domain allowlist: `domains: null` means no hostname restriction; non-null
  means exact or `*.suffix` match, still subject to public-IP classification.
- Failure posture: **fail-closed everywhere**; there is deliberately no
  fallback to direct egress.

## 11. References

- soothe-nano `src/soothe_nano/config/models.py` — `NetworkPolicyConfig`,
  `NetworkEnforcement`, `SandboxConfig._reject_legacy_network_keys`.
- soothe-nano `src/soothe_nano/sandbox/network.py` — `negotiate`,
  `project_enforced`; `src/soothe_nano/sandbox/factory.py` —
  `create_sandbox_backend(config, *, network=…)`.
- soothe-nano `src/soothe_nano/sandbox/os_local.py` — bwrap `--unshare-net`,
  relay UDS/shim bind, `network_posture`.
- soothe `.platonic/specs/coreagent/RFC-CORE-013` — unified `security.sandbox`
  network policy (RFC-CORE-012 archived).
- flowjet `src/flowjet/core/sandbox/settings.py` — `ToolSandboxSettings`,
  `SandboxSettingsLoader`; `src/flowjet/core/sandbox/arbox.py` — manager
  forwarding.
- flowspace `charts/flowspace/values.yaml` / `charts/flowspace/templates/flowjet.yaml`
  — current deployment shape and the sidecar slot to be added.
