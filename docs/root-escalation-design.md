# Root-Need Escalation as an Application Path — Design & Trust Modes

- **Board Reference:** `BOARD.md` §5 BACKLOG (*Product surface / trust — Pat's design sketch, 2026-12-15: Root-need escalation as an APPLICATION path*)
- **Layer Classification (`INTAKE #21` / `#22`):** `product_core` (`freetalon/fleet/root_escalation.py`) — generic fleet mechanism with zero project- or domain-specific identifiers.
- **Standing Constraints:**
  - **Surfacing is NOT a gate ("no imagining gates").** Recording and surfacing a root need to the user inbox never blocks routine work or introduces approval ceremony.
  - **Signature-or-nothing on nodes (Ask 0l).** The node console remains deliberately dumb: it verifies cryptographic signatures on `node-admin` bundles and applies them, never making trust policy decisions on-node.
  - **Zero interactive `sudo` on fleet nodes.**

## 1. Problem Statement

Today, when a fleet job needs root privileges (clock-sync config, durable system units, framebuffer capture, device access), it has no application-level way to declare that need. It fails with `EACCES`/`EPERM`, and external operator scaffolding (Stewbert) must notice the failure, decide what to do, author a signed bundle, and push it.

That path belongs inside the FreeTalon application itself.

## 2. Architecture

```
Unprivileged Fleet Job / Runner
  │  (explicit RootNeedRequest or detect_permission_failure(rc, stderr))
  ▼
Application Layer: RootEscalationRouter (`freetalon/fleet/root_escalation.py`)
  │  Consults standing user TrustPolicy (atomic JSON, 0600)
  ├── SURFACE_ONLY     ──► Append to non-blocking User Inbox (`SURFACED`)
  ├── ALLOWLISTED_OPS  ──► Auto-authorize if op in allowlist; else `SURFACED`
  ├── SIGNED_AUTO      ──► Auto-authorize any closed-vocab `node-admin` op; else `SURFACED`
  └── ROOT_YOLO [RED]  ──► Auto-authorize all ops (incl. raw_shell) w/ red warning + audit
  │
  ▼ (when AUTO_AUTHORIZED or USER_APPROVED)
Signed `node-admin` Bundle Publisher (host-side signing key)
  │
  ▼
Deliberately Dumb Root Node Console (verifies signature, applies, reports)
```

## 3. Standing Trust Mode Spectrum

| Mode | Visual Badge | Auto-Authorized Ops | Behaviour for Other Ops | Activation Guard |
|---|---|---|---|---|
| `surface_only` (default) | `NEUTRAL` | None | Non-blocking `SURFACED` in user inbox | Default |
| `allowlisted_ops` | `INFO` | User-specified subset of closed `node-admin` ops | Non-blocking `SURFACED` in user inbox | Explicit `allowlisted_ops` validated against closed vocabulary |
| `signed_auto` | `AMBER` | All closed-vocabulary `node-admin` ops (`ntp_config`, `systemd_unit`, `framebuffer_capture`, `sysctl_dropin`, `package_install`) | Non-blocking `SURFACED` (raw shell never auto-authorized here) | Explicit mode selection |
| `root_yolo` | `RED_DANGER` | **All ops** (including `raw_shell` / unrestricted root ops) | N/A — always logged to append-only `audit.jsonl` with `red_warning=true` | Requires explicit `acknowledge_red_warning=True` |

## 4. Non-Blocking Surface-to-User Inbox

- The server-side inbox (`state.json`) is the first-class product surface (ready to be rendered by the dashboard UI without schema changes).
- Submitting a root need returns an immediate `EscalationDecision` (`surfaced`, `auto_authorize_bundle`, or `rejected_invalid`). No caller blocks waiting on a human prompt.
- Users (or the dashboard UI) inspect pending items via `list_surfaced()` and resolve them via `resolve_need(request_id, decision="approve" | "dismiss")`, after which the bundle publisher marks applied items via `mark_applied(request_id, bundle_id=...)`.
- Every policy change, submission, auto-authorization, user resolution, and bundle application is recorded in append-only `audit.jsonl`. Payload keys matching secret/credential/token patterns are rejected at submission time so secrets never enter the escalation store.
