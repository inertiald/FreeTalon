"""Gate calibration battery (BACKLOG #166).

Per-gate discrimination battery for the plan validator and the
execution judge, built to the design in
``gate-calibration-design-2026-12-11.md``. The battery REPORTS
regression; it never blocks a merge, a release, a promotion, or a
deployment (design section 4.5). It is CPU-only, deterministic, and
offline: no LLM call, no network, no Ollama.
"""

FIXTURE_SET_VERSION = 1
GENERATOR_NAME = "gate-calibration-mutator"
GENERATOR_VERSION = 1
