# Design Draft: Linux os_sandbox Egress Relay (Sidecar)

- **Kind**: Design draft (BRAINSTORM output — not an RFC yet)
- **Status**: Draft
- **Created**: 2026-12-02
- **Target repo**: `flowjet` (this file lives in `flowjet/.platonic/drafts/`)
- **Related**: [RFC-005](../../specs/RFC-005-arcbox-tool-sandbox.md) (sandbox placement context only); soothe-nano RFC-CORE-012 (`os_sandbox.network` tiers) and its reserved follow-up "egress relay" RFC
- **Decision recorded**: relay runs as a **sidecar container in the same pod**, exposed to the sandbox over a Unix domain socket (UDS); flowjet only injects the client-side configuration and never makes policy decisions.

---

## 1. Problem

`os_sandbox` on Linux currently has two tiers, and neither expresses the
operator policy **public egress allowed, loopback and local network denied**:

| Tier | Structural network | Explicit `network` |
|---|---|---|
| bwrap + seccomp | `--unshare-net` → loopback-only netns (no egress path) | rejected with `OsSandboxConfigError` |
| Landlock | no network boundary (shares host stack) | rejected with `OsSandboxConfigError` |

soothe-nano 2.1.8 encodes this in `_resolve_network_policy` and documents it as
a non-goal of RFC-CORE-012: user-mode networking has no in-kernel target
filter, and veth + host nftables needs `CAP_NET_ADMIN`. The `domains` field is
reserved for a follow-up relay RFC.

Practical consequence in the `flowspace` deployment: the flowjet pod runs
`flowjet-server:2.3.11` with `soothe-nano 2.1.8`, `os_sandbox` enabled,
`linux_tier: auto`, `allow_degraded: true`, and **no `network` key** — the
generator strips it for Linux. Sandboxed tools therefore either have no public
access (bwrap) or have unrestricted access including loopback/private networks
(Landlock fallback). Neither meets the target posture.

This design closes that gap **without privileged pods** and without weakening
the unprivileged-netns property that makes bwrap the full tier.

## 2. Goals

1. Enforce `network: {loopback: false, local_network: false, public: true}` for
   sandboxed tool calls on Linux, with the same semantics operators already
   configure for macOS Seatbelt.
2. Keep the enforcement **fail-closed**: no path from a sandbox to the public
   network that bypasses policy evaluation.
3. Keep trust boundaries small: the policy engine runs in a separate sidecar
   process; flowjet and the agent loop never see or enforce network policy.
4. Preserve honest posture reporting — the sandbox must report *how* a policy
   is enforced, not merely that one was requested.
5. Make the RFC-CORE-012 `domains` reserved field meaningful (hostname
   allowlisting) in relay mode.

## 3. Non-goals

- Changing the macOS Seatbelt tier (already enforces the target policy).
- ArcBox backend network semantics (separate boolean `network` model).
- Inbound network policy, multicast/group addresses, and per-user quotas.
- Implementing the soothe-nano side of the contract inside this repo. This
  draft specifies the **interface flowjet consumes**; the backend change
  (`network` accepted on bwrap in relay mode, UDS bind, posture value) lands in
  soothe-nano's relay RFC.
- Making raw-socket or statically linked binaries proxy-aware. Such tools fail
  closed instead of bypassing the relay.

## 4. Architecture

```
┌─────────────────────────────── pod ───────────────────────────────┐
│                                                                   │
│  flowjet container                     egress-relay sidecar       │
│  ┌──────────────────────┐             ┌───────────────────────┐   │
│  │ SandboxSettingsLoader│             │ policy engine         │   │
│  │  reads network{}     │             │  resolve → classify   │   │
│  │  injects client env  │             │  → allow/deny → dial  │   │
│  └─────────┬────────────┘             └──────────┬────────────┘   │
│            │ spawn bwrap                          │ listen        │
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
  port, session_id}`. `health` is used by flowjet's creation-time UDS probe;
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

- `SandboxSettingsLoader` already passes `sandbox.backend` verbatim to
  soothe-nano's factory; it gains read-only accessors for the `network` mapping
  used to validate the relay mode and to build the injection payload.
- New config surface (all under `sandbox.backend.os_sandbox`):

```yaml
network:
  loopback: false
  local_network: false
  public: true
  domains: null          # or ["api.example.com", "*.pypi.org"]
  relay:
    socket: /var/run/flowjet-egress/relay.sock
```

- Validation rules (fail loud at config load or sandbox creation):
  - `network` present on bwrap requires `network.relay.socket` and a reachable
    UDS; otherwise `OsSandboxConfigError`.
  - `loopback` or `local_network` true in relay mode is rejected — the relay
    exists specifically to keep those off.
  - `relay` present with `network` omitted is a dead key and is rejected.
- Injection into the sandbox environment:
  - `FLOWJET_EGRESS_RELAY_SOCKET=<socket path>`
  - `LD_PRELOAD=/usr/lib/flowjet/libegressrelay.so` (shim shipped in the image,
    bind-mounted read-only by soothe-nano alongside the UDS)
  - `FLOWJET_EGRESS_RELAY_MODE=enforce`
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

### 4.4 soothe-nano contract (external prerequisite)

To be delivered in soothe-nano's relay RFC:

- Accept an explicit `network` object on the bwrap tier **only** when relay
  mode is declared; keep loud refusal for the mode-less explicit case.
- Bind the relay UDS and the shim library into the bwrap mount namespace;
  retain `--unshare-net` (no direct egress path).
- Report `network_posture`: `enforced_by="relay"`, `loopback=false`,
  `local_network=false`, `public=true`, plus a limitation note that private
  range denial depends on the relay policy engine rather than kernel filters.

## 5. Data flow

1. Agent tool call (`shell`, `run_python`) triggers sandbox creation with the
   resolved `backend` config.
2. flowjet validates relay config, binds env into the sandbox, spawns bwrap.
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
| Relay UDS absent / healthcheck fails at sandbox creation | Loud `OsSandboxConfigError`; session not created |
| Relay crashes mid-turn | In-flight UDS sessions reset; subsequent connects denied; no direct-egress fallback |
| Policy violation | `EGRESS_DENIED` surfaced to the tool; audit record with reason; agent may report it, not override it |
| DNS resolution failure | Deny (fail-closed) |
| `network` explicit without relay config | Config-time loud error in both flowjet and soothe-nano |
| `relay` key without `network` | Config-time loud error (dead key) |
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
- **Unit (config adapter)**: `network` + relay validation matrix, dead-key and
  contradictory-switch rejection, env injection payload.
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

1. Land relay code and unit tests in flowjet with the feature off by default.
2. Land the soothe-nano contract; bump flowjet's soothe floor to the release
   that contains it.
3. In flowspace, set `flowjet.nano.sandbox.network` (or the `fromFiles`
   equivalent), add the sidecar container and shared `emptyDir`, then roll the
   deployment.
4. Rollback: remove the `network` block (returns to documented tier defaults)
   or disable `sandbox`; the sidecar becoming idle is harmless.

Existing Seatbelt users are unaffected: `relay` is only read for the bwrap tier
and is rejected if supplied on Seatbelt.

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

- soothe-nano `src/soothe_nano/sandbox/os_local.py` — `_resolve_network_policy`,
  `_BwrapSession.build_argv` (`--unshare-net`), `network_posture`.
- soothe-nano `src/soothe_nano/config/models.py` — `OsNetworkConfig`,
  `OsLocalSandboxConfig._reject_legacy_egress_key`.
- soothe `.platonic/specs/coreagent/RFC-CORE-012-os-sandbox-network-tiers.md`
  §2.2 non-goals, §8 follow-up relay.
- flowjet `src/flowjet/core/sandbox/settings.py` — `ToolSandboxSettings`,
  `SandboxSettingsLoader`.
- flowspace `charts/flowspace/values.yaml` / `charts/flowspace/templates/flowjet.yaml`
  — current deployment shape and the dormant `network` declaration.
