# Signed-Bundle Node-Admin Payload Design (`node-admin.v1`)

**Status:** Design slice + Phase 1 implementation (`freetalon/fleet/node_admin.py`)
**Board reference:** `BOARD.md` §5 BACKLOG — *ROOT-CHANNEL DOWNSTREAM LEGS* (Pat's Ask 0l resolution, 2026-12-29: extend the signed-bundle channel with node-admin payloads, signature-or-nothing).

## 1. Purpose & Trust Boundary

Fleet compute nodes have **no interactive `sudo` by design**. Privileged node configuration changes flow exclusively through the signed-bundle channel consumed by the root `node_console` daemon, which is deliberately dumb:

1. **Signature-or-nothing:** Every `NodeAdminBundle` must carry a valid cryptographic signature over its canonical payload digest (`payload_sha256`) verified against a pinned local keyring. Unsigned bundles, unknown `key_id`s, digest mismatches, or tampered fields are rejected before any filesystem write or service command executes.
2. **No arbitrary shell execution:** Operations are restricted to an explicit, schema-validated kind allowlist (`ntp_config`, `systemd_unit`, `framebuffer_capture`) with strict destination-path allowlists.
3. **Anti-replay & freshness:** Each node persists a strictly monotonic `last_sequence` counter in `applied_state.json`. Any bundle with `sequence <= last_sequence` or past `expires_at_utc` is rejected.
4. **Fresh per-bundle `capture_detail`:** Every successful bundle apply overwrites `capture_detail` in `applied_state.json` (explicitly resetting it to `null` when the bundle contains no `framebuffer_capture` operation), structurally preventing stale `capture_detail` from poisoning a subsequent bundle's applied-detail record.

## 2. Canonical Envelope (`node-admin.v1`)

```json
{
  "schema_version": "node-admin.v1",
  "bundle_id": "2027.01.01-ntp-leg2-01",
  "sequence": 42,
  "issued_at_utc": "2027-01-01T15:00:00Z",
  "expires_at_utc": "2027-01-02T15:00:00Z",
  "target_nodes": ["*"],
  "operations": [
    {
      "kind": "ntp_config",
      "params": { "...": "..." }
    }
  ],
  "payload_sha256": "<hex sha256 of canonical JSON of envelope fields above>",
  "signature": {
    "algorithm": "hmac-sha256",
    "key_id": "fleet-root-2027-q1",
    "sig_hex": "<hex signature over payload_sha256>"
  }
}
```

- **Canonical digest:** `json.dumps(payload_dict, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("utf-8")` hashed with SHA-256.
- **Pluggable verifier:** Phase 1 ships pure-stdlib `hmac-sha256` with multi-key rotation (`key_id -> secret` keyring) and a pluggable `verifier(bundle, payload_sha256)` hook so Ed25519/minisign verification plugs in without changing the envelope or applier contract.

## 3. Downstream Payload Kinds (Legs 1–3)

### Leg 1 — `ntp_config` (Per-Node Fleet Clock Sync)
- **Allowed destinations:**
  - `/etc/systemd/timesyncd.conf.d/<name>.conf` (daemon `timesyncd`)
  - `/etc/chrony/conf.d/<name>.conf` (daemon `chrony`)
- **Validated fields:** `daemon` (`timesyncd` | `chrony`), `filename` (safe `[A-Za-z0-9._-]+.conf`), `servers` (non-empty list of hostnames or IPv4/IPv6 literals with zero whitespace/control/shell characters), optional `fallback_servers`, `reload_service` (default `true`).
- **Apply action:** Atomically renders and writes the drop-in file (`temp` + `os.replace`) and reloads/restarts `systemd-timesyncd.service` or `chrony.service`.

### Leg 2 — `systemd_unit` (Durable `pool-rpc` / `llama-server` Services)
- **Allowed destinations:** `/etc/systemd/system/<unit_name>` where `<unit_name>` matches `[A-Za-z0-9@._-]+\.(service|timer|socket|target)` or a drop-in `/etc/systemd/system/<unit>.d/<name>.conf`.
- **Validated fields:** `unit_name`, `content` (must contain `[Unit]` and `[Service]` headers for `.service` units; bounded size; no null bytes), `actions` (subset of `daemon-reload`, `enable`, `restart`, `reload`).
- **Apply action:** Atomically writes the system unit so `pool-rpc` / `llama-server` survives node reboots without depending on user-session `Linger=yes`, then executes the requested `systemctl` actions in deterministic order (`daemon-reload` first).

### Leg 3 — `framebuffer_capture` (Read-Only Console Snapshot)
- **Allowed sources:** `/dev/fb[0-9]+` (or an explicitly configured mock device under `root_dir` in hermetic tests).
- **Validated fields:** `device` (default `/dev/fb0`), `max_bytes` (`1 <= max_bytes <= 33_554_432`, default `8_388_608`), `output_name` (safe `[A-Za-z0-9._-]+`).
- **Apply action:** Reads at most `max_bytes` from `device`, writes atomically under `/run/freetalon/captures/<bundle_id>-<output_name>`, and records fresh `capture_detail` (`bundle_id`, `device`, `output_path`, `bytes_captured`, `sha256`, `captured_at_utc`) in `applied_state.json`.

## 4. Rollback & Idempotency Rules

- Every file write uses same-directory temporary file + `fsync` + `os.replace`.
- `applied_state.json` is written atomically only after all operations in the bundle succeed, ensuring a failed mid-bundle operation never advances `last_sequence`.
- `capture_detail` is freshly constructed per apply (`None` if no `framebuffer_capture` operation ran), guaranteeing zero cross-bundle contamination.
