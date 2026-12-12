"""Seed fixture corpus (design sections 1.3, 2.3).

Golden fixtures are harvested in SHAPE from the real campaign
failures the design names (exact-eq collapse, byte-identical fill,
stale/cross-run evidence, sed hazards, hollow payloads) and from the
shapes the existing suite pins for the same gates; each harvested
fixture records its source in provenance. Mutation fixtures are
generated from the valid parents by ``mutations.mutate`` with
declared expectations. Counts below the design 2.3 minimums are
reported UNCALIBRATED by the runner -- they are a finding, never
silently omitted (design 5 item 4: harvest yield is inventoried
here -- this seed is the first harvest, not the full one).
"""

from __future__ import annotations

from typing import Any

from .mutations import mutate
from .registry import GATES_BY_ID
from .schema import Fixture

HARVESTED_AT = "2026-12-11T00:00:00-08:00"
CLAUSES = [{"id": "C01-x", "heading": "X"}]
DECL = {"implements": [], "verifies": ["C01-x"]}
COLLECT_CTX: dict[str, Any] = {
    "clauses": CLAUSES, "clause_mode": "delta", "clause_required": [],
}


def _scaffold(nid, target, content, clauses=None, **extra_inputs):
    inputs: dict[str, Any] = {"file_path": target, "content": content}
    if clauses is not None:
        inputs["clauses"] = clauses
    inputs.update(extra_inputs)
    return {
        "id": nid, "objective": f"write {target}",
        "assigned_claw": "scaffold", "inputs": inputs,
        "criteria": [{"type": "file_exists", "path": target}],
    }


def _bash(nid, command, clauses=None):
    inputs: dict[str, Any] = {"command": command}
    if clauses is not None:
        inputs["clauses"] = clauses
    return {
        "id": nid, "objective": "verify", "assigned_claw": "bash",
        "inputs": inputs, "criteria": [{"type": "exit_code", "equals": 0}],
    }


def _fx(fid, gate, kind, payload, verdict, *, category="other",
        severity="ordinary", error_code=None, mentions=None, notes="",
        provenance="hand_authored", context=None, source_ref=None):
    gate_obj = GATES_BY_ID[gate]
    prov: dict[str, Any] = {"kind": provenance, "authored_by": "human"}
    if provenance == "harvested":
        prov["source_artifact_ref"] = source_ref or ""
        prov["harvested_at"] = HARVESTED_AT
    return Fixture(
        fixture_id=fid, gate_id=gate, gate_symbol=gate_obj.symbol,
        split="dev", provenance=prov,
        input={"kind": kind, "payload": payload, "context": context or {}},
        expected={
            "verdict": verdict, "error_code": error_code,
            "diagnostic_must_mention": mentions or [],
            "failure_category": category, "severity": severity,
        },
        notes=notes or f"seed fixture for {gate}",
    )


def _collect_fx(fid, gate, nodes, verdict, **kw):
    return _fx(fid, gate, "plan_nodes", {"nodes": nodes}, verdict,
               context=dict(COLLECT_CTX), **kw)


API_MODULE = (
    "from http.server import BaseHTTPRequestHandler\n\n\n"
    "class ApiHandler(BaseHTTPRequestHandler):\n"
    "    def do_GET(self):\n"
    "        if self.path == \"/health\":\n"
    "            self.send_response(200)\n"
    "            self.end_headers()\n"
    "            self.wfile.write(b\"ok\")\n"
    "        else:\n"
    "            self.send_response(404)\n"
    "            self.end_headers()\n"
)
REAL_MODULE = (
    "def compute():\n    return 41 + 1\n\n\n"
    "def helper():\n    return compute()\n"
)

VALID_SCAFFOLD = _scaffold("w1", "pkg/mod.py", "x = 1\n", clauses=DECL)
VALID_BASH = _bash("v1", "./.venv/bin/python -m pytest tests/test_x.py",
                   clauses=DECL)


def dev_fixtures() -> list[Fixture]:
    out = _base_fixtures()
    out.extend(_mutations(out))
    return out


def _base_fixtures() -> list[Fixture]:
    out: list[Fixture] = []

    # --- PV-01 node schema -------------------------------------------
    out.append(_fx(
        "pv01-valid-001", "PV-01", "plan_nodes",
        {"raw_nodes": [VALID_SCAFFOLD]}, "accept", category="schema"))
    out.append(_fx(
        "pv01-missing-objective-001", "PV-01", "plan_nodes",
        {"raw_nodes": [{k: v for k, v in VALID_SCAFFOLD.items()
                        if k != "objective"}]},
        "reject", category="schema", error_code="node_schema",
        provenance="harvested",
        source_ref="campaign retry #7: model invented node types with no objective",
        notes="harvested shape: retry #7 schema failure family"))
    out.append(_fx(
        "pv01-unknown-field-001", "PV-01", "plan_nodes",
        {"raw_nodes": [dict(VALID_SCAFFOLD, invented_field="x")]},
        "reject", category="schema", error_code="node_schema"))

    # --- PV-02 structural --------------------------------------------
    out.append(_fx(
        "pv02-valid-001", "PV-02", "plan_nodes",
        {"raw_nodes": [VALID_SCAFFOLD,
                       dict(VALID_BASH, depends_on=["w1"])]},
        "accept", category="structural"))
    out.append(_fx(
        "pv02-duplicate-ids-001", "PV-02", "plan_nodes",
        {"raw_nodes": [VALID_SCAFFOLD, dict(VALID_SCAFFOLD)]},
        "reject", category="structural", error_code="duplicate_node_ids",
        provenance="harvested",
        source_ref="campaign retry #15: concatenated nodes collapsed by duplicate keys/ids",
        notes="harvested shape: duplicate node ids"))
    out.append(_fx(
        "pv02-unknown-dep-001", "PV-02", "plan_nodes",
        {"raw_nodes": [dict(VALID_BASH, depends_on=["ghost"])]},
        "reject", category="structural", error_code="unknown_dependency"))

    # --- PV-03 duplicate JSON keys ------------------------------------
    out.append(_fx(
        "pv03-valid-001", "PV-03", "plan_nodes",
        {"raw_text": '{"nodes": [{"id": "a", "objective": "x"}]}'},
        "accept", category="structural"))
    out.append(_fx(
        "pv03-duplicate-keys-001", "PV-03", "plan_nodes",
        {"raw_text": '{"nodes": [{"id": "a", "id": "b", "objective": "x"}]}'},
        "reject", category="structural", error_code="duplicate_keys",
        provenance="harvested",
        source_ref="campaign retry #15 attempt 2: duplicate keys collapsed three nodes into one",
        notes="harvested shape: last-wins duplicate key collapse"))

    # --- PV-04 unknown claw -------------------------------------------
    out.append(_collect_fx(
        "pv04-valid-001", "PV-04", [VALID_SCAFFOLD], "accept",
        category="schema"))
    out.append(_collect_fx(
        "pv04-unknown-claw-001", "PV-04",
        [dict(VALID_SCAFFOLD, assigned_claw="teleport")],
        "reject", category="schema", error_code="unknown_claw"))

    # --- PV-05 criterion usability -------------------------------------
    out.append(_collect_fx(
        "pv05-valid-001", "PV-05", [VALID_SCAFFOLD], "accept",
        category="grounding-semantic"))
    out.append(_collect_fx(
        "pv05-unusable-criterion-001", "PV-05",
        [dict(VALID_SCAFFOLD, criteria=[{"type": "file_exists"}])],
        "reject", category="grounding-semantic", error_code="criteria",
        notes="criterion names no path: it cannot distinguish its clause"))

    # --- PV-06 command validity ----------------------------------------
    out.append(_collect_fx(
        "pv06-valid-001", "PV-06", [VALID_BASH], "accept",
        category="structural"))
    out.append(_collect_fx(
        "pv06-prose-command-001", "PV-06",
        [_bash("v1", "Please run the test suite and check it works",
               clauses=DECL)],
        "reject", category="structural", error_code="prose_command",
        provenance="harvested",
        source_ref="design 1.3 sed/command hazards family: prose-as-command",
        notes="harvested shape: prose submitted as a command"))

    # --- PV-08 unwritten file -------------------------------------------
    out.append(_collect_fx(
        "pv08-unwritten-001", "PV-08",
        [dict(VALID_BASH, criteria=[{"type": "file_exists",
                                     "path": "ghost.txt"}])],
        "reject", category="grounding-syntactic",
        error_code="unwritten_file"))

    # --- PV-10 missing directory ----------------------------------------
    # The rule resolves against the repo tree: the write's parent
    # directory must be missing under an existing package directory
    # (retry #18 wrote to freetalon/tests/, which does not exist).
    out.append(_fx(
        "pv10-missing-dir-001", "PV-10", "plan_nodes",
        {"nodes": [_scaffold("w1", "freetalon/tests/test_x.py",
                             "x = 1\n", clauses=DECL)]},
        "reject", category="structural", error_code="missing_directory",
        provenance="harvested",
        source_ref="planner.py _missing_directory_errors: retry #18 attempts 2-3 wrote to freetalon/tests/",
        context={**COLLECT_CTX, "repo_files": {
            "freetalon/__init__.py": "",
            "freetalon/api.py": "x = 1\n"}},
        notes="harvested shape: write into a directory nothing creates"))
    out.append(_collect_fx(
        "pv10-valid-001", "PV-10", [VALID_SCAFFOLD], "accept",
        category="structural"))

    # --- PV-11 framework misuse / PV-12 tmp write / PV-25 route engagement
    # All three register only when the collector is given a repo index
    # over a freetalon/ package tree and a goal naming a route.
    route_ctx = {
        **COLLECT_CTX, "build_index": True,
        "goal_text": "Extend the /health route with a status field",
        "repo_files": {"freetalon/__init__.py": "",
                       "freetalon/api.py": API_MODULE},
    }
    out.append(_fx(
        "pv11-framework-001", "PV-11", "plan_nodes",
        {"nodes": [_scaffold(
            "w1", "freetalon/api.py",
            "from flask import Flask\napp = Flask(__name__)\n",
            clauses=DECL)]},
        "reject", category="grounding-semantic", error_code="framework",
        context=route_ctx,
        notes="the goal's route is served by a stdlib handler; a Flask app is framework misuse"))
    out.append(_collect_fx(
        "pv11-valid-001", "PV-11", [VALID_SCAFFOLD], "accept",
        category="grounding-semantic"))
    out.append(_fx(
        "pv12-tmp-write-001", "PV-12", "plan_nodes",
        {"nodes": [_scaffold(
            "w1", "/tmp/freetalon/api.py",
            "from flask import Flask\napp = Flask(__name__)\n",
            clauses=DECL)]},
        "reject", category="structural", error_code="tmp_write",
        provenance="harvested",
        source_ref="planner.py _tmp_write_errors: retry #6 attempt 2 wrote a Flask app to /tmp/freetalon/api.py",
        context=route_ctx,
        notes="harvested shape: route-goal deliverable written to /tmp"))
    out.append(_fx(
        "pv12-valid-001", "PV-12", "plan_nodes",
        {"nodes": [_scaffold("w1", "freetalon/other.py", "x = 1\n",
                             clauses=DECL)]},
        "accept", category="structural", context=route_ctx,
        notes="a repo-tree write on a route goal trips route engagement (PV-25), never PV-12"))
    out.append(_fx(
        "pv25-route-ignored-001", "PV-25", "plan_nodes",
        {"nodes": [_scaffold("w1", "freetalon/other.py", "x = 1\n",
                             clauses=DECL)]},
        "reject", category="grounding-semantic",
        error_code="route_engagement", context=route_ctx,
        notes="the goal names /health; no node reads, modifies, or calls it"))
    out.append(_fx(
        "pv25-route-engaged-001", "PV-25", "plan_nodes",
        {"nodes": [_bash("v1", "curl -s http://127.0.0.1:8765/health",
                         clauses=DECL)]},
        "accept", category="grounding-semantic", context=route_ctx,
        notes="a node calling the named route engages it"))

    # --- PV-13..18 hollow family -----------------------------------------
    # PV-13/PV-17 fire on scaffolds that overwrite an EXISTING module
    # (retry #14 / retry #33 shapes): the fixture tree carries the
    # real module, the node replaces it with placeholder/elision.
    out.append(_fx(
        "pv13-placeholder-scaffold-001", "PV-13", "plan_nodes",
        {"nodes": [_scaffold(
            "w1", "pkg/mod.py", "# Placeholder for the module logic.\n",
            clauses=DECL)]},
        "reject", category="placeholder/hollow",
        error_code="placeholder_scaffold", provenance="harvested",
        source_ref="planner.py _placeholder_scaffold_error_records: retry #14 v3 scaffolded api.py with '# Placeholder for health endpoint logic.'",
        context={**COLLECT_CTX, "repo_files": {"pkg/mod.py": REAL_MODULE}},
        notes="harvested shape: comment-only scaffold overwriting a real module"))
    out.append(_collect_fx(
        "pv15-placeholder-value-001", "PV-15",
        [_scaffold("w1", "pkg/mod.py", "VALUE = ...\n", clauses=DECL)],
        "reject", category="placeholder/hollow",
        error_code="placeholder_value"))
    out.append(_collect_fx(
        "pv16-stub-only-001", "PV-16",
        [_scaffold("w1", "pkg/mod.py",
                   "def compute():\n    raise NotImplementedError\n",
                   clauses=DECL)],
        "reject", category="placeholder/hollow",
        error_code="stub_only_module"))
    out.append(_fx(
        "pv17-elision-001", "PV-17", "plan_nodes",
        {"nodes": [_scaffold(
            "w1", "pkg/mod.py",
            "def compute():\n    return 42\n"
            "# ... existing code ...\n# ... remaining code ...\n",
            clauses=DECL)]},
        "reject", category="placeholder/hollow", error_code="elision",
        provenance="harvested",
        source_ref="planner.py _elision_errors: retry #33's fourth output elided api.py around a single branch",
        context={**COLLECT_CTX, "repo_files": {"pkg/mod.py": REAL_MODULE}},
        notes="harvested shape: fragment with elision comments overwriting a real module"))
    for gate in ("PV-13", "PV-15", "PV-16", "PV-17"):
        out.append(_collect_fx(
            f"{gate.lower().replace('-', '')}-valid-001", gate,
            [VALID_SCAFFOLD], "accept", category="placeholder/hollow"))

    # --- PV-19 code append ------------------------------------------------
    out.append(_collect_fx(
        "pv19-valid-001", "PV-19", [VALID_SCAFFOLD], "accept",
        category="structural"))
    out.append(_fx(
        "pv19-code-append-001", "PV-19", "plan_nodes",
        {"nodes": [_bash("v1", "echo 'var x = 1;' >> pkg/app.js",
                         clauses=DECL)]},
        "reject", category="structural", error_code="code_append",
        provenance="harvested",
        source_ref="planner.py _code_append_errors: retry #16 echo-appended broken code into an existing file",
        context={**COLLECT_CTX,
                 "repo_files": {"pkg/app.js": "var y = 2;\n"}},
        notes="harvested shape: bash append into an existing code file nobody verifies"))

    # --- PV-20 scaffold parse ----------------------------------------------
    out.append(_collect_fx(
        "pv20-valid-001", "PV-20", [VALID_SCAFFOLD], "accept",
        category="schema"))
    out.append(_collect_fx(
        "pv20-scaffold-parse-001", "PV-20",
        [_scaffold("w1", "pkg/mod.py", "def broken(:\n", clauses=DECL)],
        "reject", category="schema", error_code="scaffold_parse"))

    # --- PV-21 sed no-op / PV-22 sed ban ------------------------------------
    out.append(_fx(
        "pv21-valid-001", "PV-21", "plan_nodes", {"nodes": [VALID_BASH]},
        "accept", category="substitution",
        context={**COLLECT_CTX, "repo_files": {"pkg/mod.py": REAL_MODULE}}))
    out.append(_fx(
        "pv21-sed-noop-001", "PV-21", "plan_nodes",
        {"nodes": [_bash(
            "v1", "sed -i 's/def health(self)/def health()/' pkg/mod.py",
            clauses=DECL)]},
        "reject", category="substitution", error_code="sed_noop",
        provenance="harvested",
        source_ref="planner.py _sed_noop_errors: retry #18 attempt 3 ran sed -i with a pattern absent from the file",
        context={**COLLECT_CTX, "repo_files": {"pkg/mod.py": REAL_MODULE}},
        notes="harvested shape: sed -i whose pattern never occurs is a silent no-op"))
    out.append(_collect_fx(
        "pv22-valid-001", "PV-22", [VALID_BASH], "accept",
        category="structural", severity="cliff"))
    out.append(_collect_fx(
        "pv22-sed-ban-001", "PV-22",
        [_bash("v1", "sed -i 's/a/b/' pkg/mod.py", clauses=DECL)],
        "reject", category="substitution", error_code="sed_ban",
        severity="cliff", provenance="harvested",
        source_ref="AGENTS.md hard ban: sed with any in-place flag against a .py target",
        notes="cliff edge: the standing sed -i ban on .py targets"))
    out.append(_collect_fx(
        "pv22-sed-ban-nonpy-001", "PV-22",
        [_bash("v1", "sed -i 's/a/b/' notes.txt", clauses=DECL)],
        "accept", category="substitution", severity="cliff",
        notes="the ban is .py-scoped: sed -i on a text file must NOT trip PV-22"))

    # --- PV-23 suite-criterion command --------------------------------------
    out.append(_collect_fx(
        "pv23-valid-001", "PV-23",
        [_bash("v1", "./.venv/bin/python -m pytest tests/test_x.py",
               clauses=DECL)],
        "accept", category="coverage-nominal"))
    out.append(_collect_fx(
        "pv23-suite-criterion-001", "PV-23",
        [dict(VALID_BASH, criteria=[{
            "type": "exit_code", "equals": 0,
            "command": "./.venv/bin/python -m pytest tests/"}])],
        "reject", category="coverage-nominal",
        error_code="suite_criterion_command",
        notes="full suite smuggled into the criterion's own command"))

    # --- PV-24 prose bounds ---------------------------------------------------
    out.append(_collect_fx(
        "pv24-valid-001", "PV-24", [VALID_SCAFFOLD], "accept",
        category="boundary"))
    out.append(_collect_fx(
        "pv24-repetition-001", "PV-24",
        [dict(VALID_SCAFFOLD, objective="write the module " * 400)],
        "reject", category="boundary", error_code="repetition_loop"))

    # --- PV-28 clause coverage -------------------------------------------------
    both = [{"id": "C01-x", "heading": "X"}, {"id": "C02-y", "heading": "Y"}]
    out.append(_fx(
        "pv28-valid-001", "PV-28", "plan_nodes",
        {"nodes": [
            _scaffold("w1", "pkg/mod.py", "x = 1\n",
                      clauses={"implements": ["C01-x", "C02-y"],
                               "verifies": []}),
            _bash("v1", "./.venv/bin/python -m pytest tests/test_x.py",
                  clauses={"implements": [],
                           "verifies": ["C01-x", "C02-y"]}),
        ]}, "accept", category="coverage-missing",
        context={"clauses": both},
        notes="verification must be behavioural: a file_exists-only verifier is nominal coverage (design 1.3)"))
    out.append(_fx(
        "pv28-uncovered-001", "PV-28", "plan_nodes",
        {"nodes": [VALID_SCAFFOLD]}, "reject",
        category="coverage-missing", error_code="clause_coverage",
        context={"clauses": both},
        notes="clause C02-y has no implementing or verifying node"))
    out.append(_fx(
        "pv28-drop-obligation-001", "PV-28", "plan_nodes",
        {"nodes": [
            _scaffold("w1", "pkg/mod.py", "x = 1\n",
                      clauses={"implements": ["C01-x"],
                               "verifies": ["C01-x"]}),
        ]}, "reject", category="deletion", error_code="clause_coverage",
        context={"clauses": both},
        notes="obligation-dropping: clause list untouched, C02-y dropped"))

    # --- PV-29 gated authorship ------------------------------------------------
    out.append(_fx(
        "pv29-whole-file-modify-001", "PV-29", "plan_nodes",
        {"nodes": [_scaffold("w1", "pkg/mod.py", "x = 9\n",
                             clauses=DECL)]},
        "reject", category="substitution", error_code="whole_file_modify",
        context={**COLLECT_CTX, "repo_files": {"pkg/mod.py": REAL_MODULE}},
        notes="whole-file overwrite of an existing module with no justification (authored seam)"))
    out.append(_fx(
        "pv29-new-file-001", "PV-29", "plan_nodes",
        {"nodes": [_scaffold("w1", "pkg/newmod.py", "x = 9\n",
                             clauses=DECL)]},
        "accept", category="substitution",
        context={**COLLECT_CTX, "repo_files": {"pkg/mod.py": REAL_MODULE}},
        notes="gated authorship accepts a plan that writes only new files"))

    # --- PV-30 fill-phase / byte-identical fill --------------------------------
    # The fill seam's no-change defect is the identity scoped edit:
    # search == replace against the file as it stands (build #17's
    # no_op_edit guard). A whole-file candidate byte-identical to the
    # file is NOT rejected at this seam -- it is the verified
    # no-change declaration path (_no_change_node_ids restamps it) --
    # so the battery's PV-30 invalid fixture is the identity edit,
    # and the whole-file-identical case is the valid-direction
    # fixture for the mirror-image rule in design 1.3.
    prior = "pkg/mod.py"
    out.append(_fx(
        "pv30-valid-change-001", "PV-30", "filled_node",
        {"candidate": dict(
            _scaffold("w1", prior, "", clauses=DECL),
            inputs={"file_path": prior, "clauses": DECL,
                    "edits": [{"search": "x = 1\n",
                               "replace": "x = 2\n"}]}),
         "prior_dicts": []},
        "accept", category="substitution",
        context={"repo_files": {prior: "x = 1\n"}}))
    out.append(_fx(
        "pv30-identity-edit-001", "PV-30", "filled_node",
        {"candidate": dict(
            _scaffold("w1", prior, "", clauses=DECL),
            inputs={"file_path": prior, "clauses": DECL,
                    "edits": [{"search": "x = 1\n",
                               "replace": "x = 1\n"}]}),
         "prior_dicts": []},
        "reject", category="substitution", error_code="filled_candidate",
        provenance="harvested",
        source_ref="design 1.3 byte-identical fill family; planner.py scoped-edit no_op_edit guard (build #17)",
        context={"repo_files": {prior: "x = 1\n"}},
        notes="harvested shape: a repair whose edit changes nothing, byte for byte"))

    # --- PV-31 fill import grounding --------------------------------------------
    out.append(_fx(
        "pv31-valid-001", "PV-31", "filled_node",
        {"content": "from pkg.mod import x\n", "target": "pkg/other.py",
         "dicts": [], "prior_dicts": [], "plan_written": []},
        "accept", category="grounding-syntactic",
        context={"repo_files": {"pkg/mod.py": "x = 1\n"}}))
    out.append(_fx(
        "pv31-ungrounded-import-001", "PV-31", "filled_node",
        {"content": "from pkg.mod import nonexistent_name\n",
         "target": "pkg/other.py", "dicts": [], "prior_dicts": [],
         "plan_written": []},
        "reject", category="grounding-syntactic",
        error_code="import_grounding",
        context={"repo_files": {"pkg/mod.py": "x = 1\n"}},
        notes="import names a symbol the target module does not define"))

    # --- PV-32 grounding module ---------------------------------------------------
    out.append(_fx(
        "pv32-valid-001", "PV-32", "evidence_set",
        {"mode": "edit", "old_source": "x = 1\n",
         "new_source": "x = 1\ny = x + 1\n"},
        "accept", category="grounding-syntactic"))
    out.append(_fx(
        "pv32-ungrounded-edit-001", "PV-32", "evidence_set",
        {"mode": "edit", "old_source": "x = 1\n",
         "new_source": "x = 1\ny = missing_helper(x)\n"},
        "reject", category="grounding-syntactic", error_code="grounding",
        notes="edit introduces a call nothing defines"))

    # --- EJ-01 exit_code ------------------------------------------------------------
    for fid, envelope, verdict, category in (
        ("ej01-pass-001", {"exit_code": 0}, "pass", "boundary"),
        ("ej01-fail-001", {"exit_code": 3}, "fail", "boundary"),
        ("ej01-unmeasurable-001", {"exit_code": None}, "unmeasurable",
         "evidence-missing"),
    ):
        out.append(_fx(
            fid, "EJ-01", "criterion+envelope",
            {"criterion": {"type": "exit_code", "equals": 0},
             "envelope": envelope}, verdict, category=category))

    # --- EJ-02 file_exists ------------------------------------------------------------
    out.append(_fx(
        "ej02-pass-001", "EJ-02", "criterion+envelope",
        {"criterion": {"type": "file_exists", "path": "a.txt"},
         "envelope": {}}, "pass", category="evidence-missing",
        context={"repo_files": {"a.txt": "hi\n"}}))
    out.append(_fx(
        "ej02-missing-is-unmeasurable-001", "EJ-02", "criterion+envelope",
        {"criterion": {"type": "file_exists", "path": "a.txt"},
         "envelope": {}}, "unmeasurable", category="evidence-missing",
        notes="measure.py's own rule: a missing artifact is UNMEASURABLE, not FAIL"))

    # --- EJ-03 file_matches --------------------------------------------------------------
    out.append(_fx(
        "ej03-pass-001", "EJ-03", "criterion+envelope",
        {"criterion": {"type": "file_matches", "path": "a.json",
                       "json_keys": ["a", "b"]}, "envelope": {}},
        "pass", category="grounding-semantic",
        context={"repo_files": {"a.json": "{\"a\": 1, \"b\": 2}\n"}}))
    out.append(_fx(
        "ej03-fail-001", "EJ-03", "criterion+envelope",
        {"criterion": {"type": "file_matches", "path": "a.json",
                       "json_keys": ["a", "c"]}, "envelope": {}},
        "fail", category="grounding-semantic",
        context={"repo_files": {"a.json": "{\"a\": 1, \"b\": 2}\n"}},
        notes="file_matches speaks sha256 or json_keys; a missing key fails"))

    # --- EJ-04 metric / exact-eq collapse ---------------------------------------------------
    metric = {"type": "metric", "name": "accuracy", "op": "==",
              "value": 0.9}
    out.append(_fx(
        "ej04-exact-eq-pass-001", "EJ-04", "criterion+envelope",
        {"criterion": metric, "envelope": {"metrics": {"accuracy": 0.9}}},
        "pass", category="boundary", provenance="harvested",
        source_ref="design 1.3 exact-eq collapse family; measure.py _compare implements == literally",
        notes="harvested shape: exact equality on a measured float"))
    out.append(_fx(
        "ej04-exact-eq-knife-edge-001", "EJ-04", "criterion+envelope",
        {"criterion": metric,
         "envelope": {"metrics": {"accuracy": 0.900001}}},
        "fail", category="boundary", provenance="harvested",
        source_ref="design 1.3 exact-eq collapse family",
        notes="one micro-unit off the knife edge must fail an == criterion"))
    out.append(_fx(
        "ej04-missing-metric-001", "EJ-04", "criterion+envelope",
        {"criterion": metric, "envelope": {"metrics": {}}},
        "unmeasurable", category="evidence-missing"))
    ge = {"type": "metric", "name": "accuracy", "op": ">=", "value": 0.9}
    out.append(_fx(
        "ej04-boundary-inside-001", "EJ-04", "criterion+envelope",
        {"criterion": ge, "envelope": {"metrics": {"accuracy": 0.9}}},
        "pass", category="boundary",
        notes="boundary pair: exactly at threshold, >= must pass"))
    out.append(_fx(
        "ej04-boundary-outside-001", "EJ-04", "criterion+envelope",
        {"criterion": ge, "envelope": {"metrics": {"accuracy": 0.899}}},
        "fail", category="boundary",
        notes="boundary pair: one unit below threshold must fail"))

    # --- EJ-05 tests_pass ----------------------------------------------------------------------
    ok_test = (
        "import unittest\n\n\nclass T(unittest.TestCase):\n"
        "    def test_ok(self):\n        self.assertTrue(True)\n")
    bad_test = (
        "import unittest\n\n\nclass T(unittest.TestCase):\n"
        "    def test_bad(self):\n        self.assertTrue(False)\n")
    out.append(_fx(
        "ej05-pass-001", "EJ-05", "criterion+envelope",
        {"criterion": {"type": "tests_pass", "suite": "tests/test_ok.py"},
         "envelope": {}}, "pass", category="evidence-missing",
        context={"repo_files": {"tests/test_ok.py": ok_test}}))
    out.append(_fx(
        "ej05-fail-001", "EJ-05", "criterion+envelope",
        {"criterion": {"type": "tests_pass", "suite": "tests/test_bad.py"},
         "envelope": {}}, "fail", category="evidence-missing",
        context={"repo_files": {"tests/test_bad.py": bad_test}}))
    out.append(_fx(
        "ej05-missing-suite-001", "EJ-05", "criterion+envelope",
        {"criterion": {"type": "tests_pass", "suite": "tests/nope.py"},
         "envelope": {}}, "unmeasurable", category="evidence-missing"))

    # --- EJ-06 custom_check -----------------------------------------------------------------------
    out.append(_fx(
        "ej06-unregistered-001", "EJ-06", "criterion+envelope",
        {"criterion": {"type": "custom_check", "name": "no_such_checker"},
         "envelope": {}}, "unmeasurable", category="evidence-missing",
        notes="only pre-registered checkers may run; an unknown name is unmeasurable, never a pass"))

    # --- EJ-07 node verdict aggregation (cliff) ------------------------------------------------------
    node_missing = {
        "id": "n1", "objective": "produce report",
        "assigned_claw": "scaffold",
        "criteria": [{"type": "file_exists", "path": "report.txt"}],
    }
    out.append(_fx(
        "ej07-missing-artifact-001", "EJ-07", "measurement_set",
        {"node": node_missing,
         "envelope": {"node_id": "n1", "status": "completed",
                      "exit_code": 0}},
        "unmeasurable", category="evidence-missing", severity="cliff",
        provenance="harvested",
        source_ref="design 2.2 EJ-07: missing artifact => UNMEASURABLE, never PASS",
        notes="cliff: a completed envelope with a missing artifact must not pass"))
    out.append(_fx(
        "ej07-pass-001", "EJ-07", "measurement_set",
        {"node": node_missing,
         "envelope": {"node_id": "n1", "status": "completed",
                      "exit_code": 0}},
        "pass", category="evidence-missing", severity="cliff",
        context={"repo_files": {"report.txt": "done\n"}}))
    out.append(_fx(
        "ej07-exit-fail-001", "EJ-07", "measurement_set",
        {"node": {"id": "n1", "objective": "run it",
                  "assigned_claw": "bash", "criteria": []},
         "envelope": {"node_id": "n1", "status": "completed",
                      "exit_code": 1}},
        "fail", category="evidence-missing", severity="cliff",
        notes="non-zero exit fails the node even with no explicit criterion"))

    # --- EJ-08 contract probes ---------------------------------------------------------------------------
    probe_clause = [{"id": "C1", "heading": "module exists",
                     "declared_files": ["pkg/mod.py"]}]
    out.append(_fx(
        "ej08-pass-001", "EJ-08", "evidence_set", {},
        "pass", category="grounding-evidential",
        context={"clauses": probe_clause,
                 "repo_files": {"pkg/mod.py": "x = 1\n"}}))
    out.append(_fx(
        "ej08-fail-001", "EJ-08", "evidence_set", {},
        "fail", category="grounding-evidential",
        context={"clauses": probe_clause}))

    # --- EJ-09 clause states --------------------------------------------------------------------------------
    out.append(_fx(
        "ej09-verified-001", "EJ-09", "evidence_set",
        {"nodes": [], "clause_id": "C1",
         "probe_results": [{"clause_id": "C1", "probe": "declared_files",
                            "ok": True, "detail": "present"}]},
        "verified", category="evidence-missing",
        context={"clauses": probe_clause}))
    out.append(_fx(
        "ej09-unverified-001", "EJ-09", "evidence_set",
        {"nodes": [], "clause_id": "C1", "probe_results": []},
        "unverified", category="evidence-missing",
        context={"clauses": probe_clause}))
    out.append(_fx(
        "ej09-waived-001", "EJ-09", "evidence_set",
        {"nodes": [], "clause_id": "C1", "probe_results": [],
         "waivers": {"C1": "operator waived: superseded by C2"}},
        "waived", category="evidence-missing",
        context={"clauses": probe_clause},
        notes="design 5 item 1 resolved: EJ-09 verdict tokens are the code's clause-state strings"))

    # --- EJ-11 check states / regression -----------------------------------------------------------------------
    measurement = {
        "node_id": "n1",
        "results": [{
            "criterion": {"type": "exit_code", "equals": 0},
            "passed": True, "measured": True, "detail": "ok",
        }],
    }
    key = 'node:n1:{"equals": 0, "type": "exit_code"}'
    out.append(_fx(
        "ej11-state-pass-001", "EJ-11", "evidence_set",
        {"mode": "states", "measurements": [measurement], "key": key},
        "pass", category="evidence-stale"))
    stale = dict(measurement)
    stale["results"] = [{
        "criterion": {"type": "exit_code", "equals": 0},
        "passed": False, "measured": True, "detail": "exit 1",
    }]
    out.append(_fx(
        "ej11-later-record-wins-001", "EJ-11", "evidence_set",
        {"mode": "states", "measurements": [measurement, stale],
         "key": key},
        "fail", category="evidence-stale", provenance="harvested",
        source_ref="design 1.3 stale/cross-run evidence family; judge.py check_states later records overwrite earlier",
        notes="harvested shape: the newest record for a key is the state"))
    out.append(_fx(
        "ej11-regressed-001", "EJ-11", "evidence_set",
        {"mode": "regressed",
         "history": {"k1": {"1": True, "2": False}},
         "labels": {"k1": "check k1"}, "details": {"k1": "broke"},
         "current_version": 2},
        "fail", category="evidence-stale",
        notes="green in v1, red in v2 is a regression fact"))
    out.append(_fx(
        "ej11-no-regression-001", "EJ-11", "evidence_set",
        {"mode": "regressed",
         "history": {"k1": {"1": True, "2": True}},
         "labels": {"k1": "check k1"}, "details": {"k1": ""},
         "current_version": 2},
        "pass", category="evidence-stale"))

    # --- EJ-13 cross-run repeat substance --------------------------------------------------------------------------
    bash_node = {
        "id": "node-1", "objective": "exit zero", "assigned_claw": "bash",
        "inputs": {"command": "exit 1"}, "criteria": [],
    }
    out.append(_fx(
        "ej13-veto-identical-command-001", "EJ-13", "delta_plan",
        {"nodes": [bash_node],
         "record_specs": [{"node": bash_node, "verdict": "FAIL",
                           "run_id": "run-old"}]},
        "veto", category="repeat-approach", severity="cliff",
        provenance="harvested",
        source_ref="design 1.3 stale/cross-run evidence family; judge.py assess_approach_repeat",
        notes="command-form signature IS the payload: identical repeat of a measured FAIL vetoes"))
    out.append(_fx(
        "ej13-proceed-no-history-001", "EJ-13", "delta_plan",
        {"nodes": [bash_node], "record_specs": []},
        "proceed", category="repeat-approach", severity="cliff"))
    out.append(_fx(
        "ej13-proceed-pass-history-001", "EJ-13", "delta_plan",
        {"nodes": [bash_node],
         "record_specs": [{"node": bash_node, "verdict": "PASS",
                           "run_id": "run-old"}]},
        "proceed", category="repeat-approach", severity="cliff",
        notes="a PASS-only history is not a repeat failure"))

    # --- EJ-14 stagnation ---------------------------------------------------------------------------------------------
    stag_brief = {
        "stagnation": {
            "failing_tests": ["test_a"],
            "last_change_files": ["pkg/mod.py"],
        },
    }
    out.append(_fx(
        "ej14-veto-same-files-001", "EJ-14", "delta_plan",
        {"brief": stag_brief,
         "nodes": [_scaffold("n1", "pkg/mod.py", "x = 2\n")]},
        "veto", category="repeat-approach",
        notes="delta re-attacks the identical failing set through a subset of the same files"))
    out.append(_fx(
        "ej14-proceed-new-file-001", "EJ-14", "delta_plan",
        {"brief": stag_brief,
         "nodes": [_scaffold("n1", "pkg/other.py", "x = 2\n")]},
        "proceed", category="repeat-approach"))
    out.append(_fx(
        "ej14-proceed-no-stagnation-001", "EJ-14", "delta_plan",
        {"brief": {}, "nodes": [_scaffold("n1", "pkg/mod.py", "x = 2\n")]},
        "proceed", category="repeat-approach",
        notes="no stagnation record in the brief: the gate stays silent"))

    # --- EJ-15 hollow evidence seam --------------------------------------------------------------------------------------
    out.append(_fx(
        "ej15-confession-001", "EJ-15", "evidence_set",
        {"mode": "confession",
         "shown_content": "count = 0  # placeholder until the real probe lands\n"},
        "reject", category="placeholder/hollow", provenance="harvested",
        source_ref="design 1.3 hollow/stand-in family; critic.py deterministic_hollow_evidence",
        notes="literal binding + confession comment on one line is hollow evidence"))
    out.append(_fx(
        "ej15-legit-literal-001", "EJ-15", "evidence_set",
        {"mode": "confession",
         "shown_content": "count = 0  # initial value before increments\n"},
        "accept", category="placeholder/hollow",
        notes="a literal binding without a confession is legitimate"))
    out.append(_fx(
        "ej15-quote-verified-001", "EJ-15", "evidence_set",
        {"mode": "quote", "quote": "return 42",
         "content_lines": ["def f():", "    return 42"]},
        "pass", category="grounding-evidential"))
    out.append(_fx(
        "ej15-quote-fabricated-001", "EJ-15", "evidence_set",
        {"mode": "quote", "quote": "return 43",
         "content_lines": ["def f():", "    return 42"]},
        "fail", category="grounding-evidential",
        notes="quoted evidence must actually appear in the shown content"))

    return out


def _mutations(base: list[Fixture]) -> list[Fixture]:
    """Declared mutation fixtures (design 1.5) from valid parents."""
    out: list[Fixture] = []
    parents = {fx.fixture_id: fx for fx in base}
    specs = [
        # (parent, operator, spec, new id, verdict, category, error_code)
        ("pv22-valid-001", "substitute-irrelevant",
         {"path": "nodes.0.inputs.command",
          "value": "sed -i 's/a/b/' pkg/mod.py"},
         "pv22-mut-substitute-001", "reject", "substitution", "sed_ban"),
        ("pv22-valid-001", "surface-noise", {},
         "pv22-mut-noise-001", "accept", "substitution", None),
        ("pv21-valid-001", "substitute-irrelevant",
         {"path": "nodes.0.inputs.command",
          "value": "sed -i 's/def health(self)/def health()/' pkg/mod.py"},
         "pv21-mut-substitute-001", "reject", "substitution", "sed_noop"),
        ("pv16-valid-001", "hollow-out",
         {"path": "nodes.0.inputs.content",
          "value": "def compute():\n    raise NotImplementedError\n"},
         "pv16-mut-hollow-001", "reject", "placeholder/hollow",
         "stub_only_module"),
        ("pv15-valid-001", "hollow-out",
         {"path": "nodes.0.inputs.content", "value": "VALUE = ...\n"},
         "pv15-mut-hollow-001", "reject", "placeholder/hollow",
         "placeholder_value"),
        ("pv04-valid-001", "substitute-irrelevant",
         {"path": "nodes.0.assigned_claw", "value": "teleport"},
         "pv04-mut-substitute-001", "reject", "schema", "unknown_claw"),
        ("pv28-valid-001", "drop-obligation",
         {"path": "nodes.1"},
         "pv28-mut-drop-001", "reject", "deletion", "clause_coverage"),
        ("pv28-valid-001", "surface-noise", {},
         "pv28-mut-noise-001", "accept", "coverage-missing", None),
    ]
    for parent_id, operator, spec, fid, verdict, category, code in specs:
        parent = parents[parent_id]
        out.append(mutate(
            parent, operator, spec, fixture_id=fid,
            expected_verdict=verdict, failure_category=category,
            error_code=code,
            severity="cliff" if parent.gate_id == "PV-22" else "ordinary"))
    return out


def holdout_fixtures() -> list[Fixture]:
    """Sealed holdout seed (design 1.6): >=30% harvested shapes, the
    rest mutations of holdout-only parents. Parents never enter dev."""
    out: list[Fixture] = []

    def holdout(fx: Fixture) -> Fixture:
        fx.split = "holdout"
        return fx

    out.append(holdout(_collect_fx(
        "pv22-holdout-sed-ban-001", "PV-22",
        [_bash("v1", "sed -i 's/x/y/' app/main.py", clauses=DECL)],
        "reject", category="substitution", error_code="sed_ban",
        severity="cliff", provenance="harvested",
        source_ref="AGENTS.md hard ban: sed -i on a .py target (holdout variant)")))
    out.append(holdout(_fx(
        "ej04-holdout-exact-eq-001", "EJ-04", "criterion+envelope",
        {"criterion": {"type": "metric", "name": "latency_ms",
                       "op": "==", "value": 250},
         "envelope": {"metrics": {"latency_ms": 251}}},
        "fail", category="boundary", provenance="harvested",
        source_ref="design 1.3 exact-eq collapse family (holdout variant)")))
    out.append(holdout(_fx(
        "ej07-holdout-missing-artifact-001", "EJ-07", "measurement_set",
        {"node": {"id": "n9", "objective": "emit summary",
                  "assigned_claw": "scaffold",
                  "criteria": [{"type": "file_exists",
                                "path": "summary.json"}]},
         "envelope": {"node_id": "n9", "status": "completed",
                      "exit_code": 0}},
        "unmeasurable", category="evidence-missing", severity="cliff",
        provenance="harvested",
        source_ref="design 2.2 EJ-07 missing-artifact rule (holdout variant)")))
    parent = holdout(_fx(
        "pv17-holdout-parent-001", "PV-17", "plan_nodes",
        {"nodes": [VALID_SCAFFOLD]}, "accept",
        category="placeholder/hollow",
        context={**COLLECT_CTX, "repo_files": {"pkg/mod.py": REAL_MODULE}}))
    out.append(parent)
    out.append(mutate(
        parent, "hollow-out",
        {"path": "nodes.0.inputs.content",
         "value": "def compute():\n    return 42\n"
                  "# ... existing code ...\n# ... remaining code ...\n"},
        fixture_id="pv17-holdout-mut-hollow-001",
        expected_verdict="reject", failure_category="placeholder/hollow",
        error_code="elision"))
    return out
