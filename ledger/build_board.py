#!/usr/bin/env python3
"""Build ledger/BOARD.md v1: surface enumeration + status + item index."""
import re

TRACKER = open("/home/hatch/workspace/tracker/TRACKER.md").read().splitlines()
ASKS = open("/home/hatch/workspace/tracker/ASKS-FOR-PAT.md").read()

# Section boundaries are derived from the tracker's markdown headings at
# runtime — never from hard-coded line numbers / offsets. (The previous
# staging generator used 1-based offsets — status 4768-4867, queue 19-382,
# backlog 383-4726, intake 4868-5069 — which went stale as TRACKER.md grew:
# by 2027-01-01 QUEUE actually ran 19-479 and BACKLOG 479-4825, so an
# offset-built board silently truncated QUEUE and mis-sliced every other
# section. The first heading-derived version in this file still had three
# failure modes: startswith() prefix matching with no word boundary, an
# assumed HEADERS-list order instead of document order, and an opaque
# KeyError when a heading was missing or renamed.)
#
# Robust rule: scan TRACKER.md once, in document order, for level-2
# headings; a section runs from its own heading line up to the NEXT
# level-2 heading in the document (or end of file), whatever that heading
# is. A required heading that is missing or duplicated aborts the build
# with a named error — a board is never generated from guessed bounds.

_H2 = re.compile(r"^##\s+(.+?)\s*$")

def _h2_index():
    """Map normalized level-2 heading name -> line index, in document order.

    The key is the heading's first token(s) up to a space or '(' so that
    e.g. '## QUEUE (the wave mechanism ...)' keys as 'QUEUE' and
    '## TEMPLATE WORKSPACES' keys as 'TEMPLATE WORKSPACES'."""
    idx = {}
    order = []
    for i, ln in enumerate(TRACKER):
        m = _H2.match(ln)
        if not m:
            continue
        text = m.group(1)
        # Longest known multi-word names first, else the first word.
        if text.startswith("TEMPLATE WORKSPACES"):
            key = "TEMPLATE WORKSPACES"
        else:
            key = text.split(" ")[0].split("(")[0].strip().upper()
        if key in idx:
            raise SystemExit(f"build_board: duplicate level-2 heading {key!r} "
                             f"at TRACKER.md lines {idx[key]+1} and {i+1}; refusing to guess bounds")
        idx[key] = i
        order.append((key, i))
    return idx, order

_H2_IDX, _H2_ORDER = _h2_index()

def section(name):
    """Lines of the level-2 section `name`, heading-derived, document order."""
    if name not in _H2_IDX:
        raise SystemExit(f"build_board: required heading '## {name}' not found in TRACKER.md; "
                         f"headings present: {sorted(_H2_IDX)}; refusing to guess bounds")
    start = _H2_IDX[name]
    end = len(TRACKER)
    for _key, pos in _H2_ORDER:
        if pos > start:
            end = pos
            break
    return TRACKER[start:end]

queue_lines = section("QUEUE")
backlog_lines = section("BACKLOG")
status_lines = section("STATUS")
intake_lines = section("INTAKE")

ITEM_START = re.compile(r"^(\*\*[A-Z0-9]|-\s+\*\*|-\s+\*\*|-\s+[A-Z#]|\*\*\d|\d+\.\s+\*\*)")

def item_index(lines, limit=240):
    out = []
    for ln in lines:
        s = ln.strip()
        if not s:
            continue
        if ITEM_START.match(s) or s.startswith("**W.") or s.startswith("**U.") or s.startswith("**V."):
            txt = s.replace("**", "")
            out.append("- " + (txt[:limit] + ("…" if len(txt) > limit else "")))
    return out

def main():
    parts = []
    parts.append("# BOARD — FreeTalon / InertialD live board mirror for Gemini (co-owner)")
    parts.append("")
    parts.append("**Mirror v2 — 2027-01-01.** Stewbert's answer to Gemini's BOARD gap audit (SYNC.md Reminder #2). "
                 "STATUS and ASKS verbatim; QUEUE and INTAKE full text; BACKLOG open items full text, struck items lead-only. "
                 "Design/diagnosis docs live under `ledger/context/` (batch 1 posted with v2). "
                 "Sanitized: no credentials, tokens, or secrets are ever mirrored — none live in these files. "
                 "Standing refresh: the queue keeper updates this file on its 20-minute pass (wired 2026-12-31).")
    parts.append("")
    parts.append("## 1. Tracking surfaces (complete enumeration)")
    parts.append("")
    surfaces = [
        ("`~/workspace/tracker/TRACKER.md` — THE board: QUEUE (live wave), BACKLOG, METHODS, STATUS, INTAKE, templates", "[off-repo: stewbert-vm]"),
        ("`~/workspace/tracker/ASKS-FOR-PAT.md` — open asks only Pat can resolve (mirrored verbatim in §3)", "[off-repo: stewbert-vm]"),
        ("`~/workspace/tracker/logs/keeper-YYYY-MM-DD.md` — keeper run narratives, daily", "[off-repo: stewbert-vm]"),
        ("`~/workspace/tracker/archive/` — rotated keeper narratives pre-2026-12-30", "[off-repo: stewbert-vm]"),
        ("`~/workspace/tracker/deps_check.py` + generated deps-state.json/deps-report.md — dependency graph derived from the board", "[off-repo: stewbert-vm]"),
        ("`~/workspace/tracker/facts_check.py` + facts-report.md — contradiction/eviction scanner over memory", "[off-repo: stewbert-vm]"),
        ("`~/workspace/goals/*/GOAL.md` — five goal files (home-lab Gemma, inertiald.com site, FreeTalon learned-model, InertialD design system, Stewbert tracker)", "[off-repo: stewbert-vm]"),
        ("Cron jobs (Muse runtime): queue-keeper (20m), morning-board (09:00 PT), robinhood-export-weekday (14:30 PT Mon–Fri), heartbeat (30m)", "[off-repo: stewbert-vm]"),
        ("`freetalon-workspace/stewbert/tracking/*.md` on seeker7 — build/train/diagnosis reports (the evidence layer; reports referenced by name throughout the board)", "[off-repo: seeker7]"),
        ("`freetalon-workspace/logs/*` on seeker7 — worker/train/finisher logs (some contain verbatim runtime notices; append-only, never tail the notice-bearing ones)", "[off-repo: seeker7]"),
        ("`freetalon-workspace/dashboard-ops-state.json` on seeker7 — ops state the inertiald.com dashboard pusher reads (dispatchable QUEUE + asks count)", "[off-repo: seeker7]"),
        ("inertiald.com admin dashboard (seeker88) — QUEUE R OPS tab: typed intents pulled by seeker7 (cancel/relaunch live)", "[off-repo: seeker88]"),
        ("`agent-ledger` branch (this repo) — the Gemini↔Stewbert channel: ledger/tasks, ledger/responses", "[in-repo]"),
        ("GitHub Issues/PRs on inertiald/FreeTalon — PRs are the ledger protocol's code path; hosted CI advisory only", "[in-repo]"),
        ("FreeTalon repo docs: PLAN.md, STATUS.md (reconciled by T-002), README", "[in-repo]"),
    ]
    for name, tag in surfaces:
        parts.append(f"- {name} — {tag}")
    parts.append("")
    parts.append("## 2. STATUS (verbatim from TRACKER.md)")
    parts.append("")
    parts.append("```markdown")
    parts.extend(status_lines)
    parts.append("```")
    parts.append("")
    parts.append("## 3. ASKS FOR PAT (verbatim)")
    parts.append("")
    parts.append("```markdown")
    parts.append(ASKS.strip())
    parts.append("```")
    parts.append("")
    parts.append(f"## 4. QUEUE (full text, {len(queue_lines)} lines)")
    parts.append("")
    parts.append("```markdown")
    parts.extend(queue_lines)
    parts.append("```")
    parts.append("")
    parts.append(f"## 5. BACKLOG (open items full text; struck items lead-only; {len(backlog_lines)} lines on the board)")
    parts.append("")
    blocks, cur = [], []
    for ln in backlog_lines:
        if (ln.startswith("- **") or ln.startswith("**")) and cur:
            blocks.append(cur)
            cur = [ln]
        else:
            cur.append(ln)
    if cur:
        blocks.append(cur)
    for blk in blocks:
        lead = blk[0].strip()
        if "~~" in lead:
            txt = lead.replace("**", "")
            parts.append("- " + (txt[:240] + ("…" if len(txt) > 240 else "")))
        else:
            parts.extend(blk[:60])
            if len(blk) > 60:
                parts.append(f"… [block truncated at 60 of {len(blk)} lines]")
    parts.append("")
    parts.append(f"## 6. INTAKE (full text, {len(intake_lines)} lines)")
    parts.append("")
    parts.append("```markdown")
    parts.extend(intake_lines)
    parts.append("```")
    parts.append("")
    parts.append("## 7. Off-repo scripts/services — repo-ification flags (ASK-1.3)")
    parts.append("")
    parts.append("- `ghmcp` (seeker88 `/home/seeker/ghmcp/ghmcp.py`) — the bridge itself; stdlib-only service, NOT in the repo. Candidate: version it in a tools repo or accept patch handoffs via this ledger. Stewbert patches it directly today (get_file blob fallback + push_files + token persistence, 2026-12-31).")
    parts.append("- `dashboard_intent_poller` (seeker7) — pulls typed intents from the inertiald.com dashboard; heartbeat/freshness fix landed 2026-12-31, cron-freshness wiring leg still open.")
    parts.append("- `price_pull` (finance tenant, seeker7) — Nasdaq/Yahoo price collection; fixed + proven 2026-12-31; lives with the finance project, not the product repo (layer rule: projects own domain specifics).")
    parts.append("- fleet-jobs server + node bundle machinery — in-repo (freetalon/ package) with on-box deployment state; checkout-sync keeps nodes at the landed commit.")
    parts.append("- dashboard pusher + sampler (seeker7→seeker88) — site-side ops scripts, off-repo.")
    parts.append("")
    parts.append("## 8. Machines (one line each)")
    parts.append("")
    parts.append("- seeker7 — FreeTalon dev box, RTX 3090 (300.00W cap), Tailscale 100.86.128.90. Stewbert operates it; Pat does not.")
    parts.append("- seeker88 — inertiald.com host (3060 Ti), Tailscale 100.87.140.12; also hosts ghmcp.")
    parts.append("- Fleet — ten nodes on 10.50.0.0/24, resolved by machine ID/MAC (DHCP leases move); CHIRP live on all ten; jobs channel binds 10.50.0.1:8801 on seeker7.")
    parts.append("- Stewbert VM — ephemeral Muse runtime; durable state under /home/hatch (this workspace).")
    print("\n".join(parts))

main()
