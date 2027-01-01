# Programmatic Access Inventory & Batch Token-Scope Audit

**Board provenance:** `BOARD.md` §6 INTAKE (`2026-12-30`, *Programmatic-access follow-up for ALL services* — Pat's direction: *"we do need to follow up on access for all services"*).

## Purpose

Browser-only service dependencies break autonomous workflows whenever an upstream provider enforces Turnstile/CAPTCHA, OIDC, or interactive SSO challenges. `scripts/audit_service_access.py` provides a deterministic, secret-safe auditor that:

1. Reads a declarative JSON service-access manifest (kept off-repo or per-environment; never stores secret values).
2. Runs non-destructive live probes (`env_var`, `file_exists`, `command`, `http_health`, or `manual`) against every configured service.
3. Enforces credential-file hygiene (`0600` / no group or world permission bits) and redacts token-like substrings from all diagnostics.
4. Generates a deterministic `ACCESS-INVENTORY.md` snapshot recording each service's access class, live probe status, and dated decisions.
5. Emits one consolidated `ASKS-FOR-PAT.md` batch section proposing minimal API token scopes for every `browser_only_api_available` gap that does not yet have a token on file or a dated operator decision — eliminating one-off interruptions.

## Access Classes

| Class | Meaning | Included in Token Batch Ask? |
|---|---|---|
| `api_token` | Scoped API token available via environment or secret file | No (probed for liveness) |
| `connector_on_file` | Managed MCP / OAuth connector already configured | No (probed for liveness) |
| `creds_on_box` | Local service credentials file on host (checked for `0600`) | No (probed + mode-checked) |
| `browser_only_api_available` | Currently browser-only, but provider offers an API token | **Yes**, unless a dated decision is recorded |
| `browser_only_no_api` | Browser-only and provider offers no programmatic API | No — recorded as `KNOWN_FRAGILE` |

## Usage

```bash
python3 scripts/audit_service_access.py \
  --manifest /path/to/services-manifest.json \
  --inventory-out /path/to/ACCESS-INVENTORY.md \
  --asks-out /path/to/batch-asks.md \
  --json
```

Add `--strict` to exit non-zero (`1`) whenever any live probe fails, any credential file has overly broad POSIX permissions, or any `browser_only_api_available` service lacks both an active token and a dated operator decision.

## Secret-Safety Invariants

- Manifests declare **references** (environment variable names, file paths, or read-only status commands), never raw secret values.
- `env_var` probes record only presence and byte length, never the value itself.
- `command` probes execute with `shell=False` and scrub common token prefixes (`ghp_`, `github_pat_`, `sk-`, `Bearer `) from stdout/stderr snippets before reporting.
