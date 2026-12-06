"""BACKLOG #116: quote-aware grounded-interpreter resolution.

Task C at 57c7643 (#115 diagnosis §3a): the executor's segment
split was not quote-aware, so the v3 impact-check command
``./.venv/bin/python -c "from ... import make_server, main;
print('ok')"`` was split at the ``;`` inside the quoted string;
the first segment's unterminated quote made shlex raise, the
segment came back byte-identical, and the node died in 0.01s
with ``./.venv/bin/python: not found`` (phantom exit 127) while
the judge misclassified the miss as an unfixable environment
failure. These tests pin the quote-aware split, the surviving
shapes (#93's timeout wrapper, heredoc protection), and the
unrewritten-token warning that replaces the silent failure.
"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from freetalon.orchestrator.executor import _resolve_grounded_interpreter


class TestQuoteAwareResolution(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)  # no .venv under here

    def test_quoted_semicolon_in_double_quoted_c_string(self) -> None:
        command = (
            "cd /work && ./.venv/bin/python -c "
            '\"from freetalon.logstream.server import make_server, main; '
            "print('ok')\""
        )
        resolved, subs = _resolve_grounded_interpreter(command, self.root)
        self.assertEqual(len(subs), 1)
        self.assertNotIn("./.venv/bin/python", resolved)
        self.assertIn("make_server, main; print('ok')", resolved)

    def test_quoted_separators_in_single_quotes(self) -> None:
        command = "./.venv/bin/python -c 'import x; y && z || w'"
        resolved, subs = _resolve_grounded_interpreter(command, self.root)
        self.assertEqual(len(subs), 1)
        self.assertIn("'import x; y && z || w'", resolved)

    def test_real_separators_still_split(self) -> None:
        command = "./.venv/bin/python a.py; ./.venv/bin/python b.py"
        resolved, subs = _resolve_grounded_interpreter(command, self.root)
        self.assertEqual(len(subs), 2)
        self.assertNotIn("./.venv/bin/python", resolved)

    def test_quoted_separator_in_earlier_segment(self) -> None:
        command = 'echo "a;b" && ./.venv/bin/python -m unittest tests.test_x'
        resolved, subs = _resolve_grounded_interpreter(command, self.root)
        self.assertEqual(len(subs), 1)
        self.assertTrue(resolved.startswith('echo "a;b" && '))

    def test_timeout_wrapper_with_quoted_c_string(self) -> None:
        command = 'timeout 10 ./.venv/bin/python -c "import x; print(1)"'
        resolved, subs = _resolve_grounded_interpreter(command, self.root)
        self.assertEqual(len(subs), 1)
        self.assertNotIn("./.venv/bin/python", resolved)

    def test_heredoc_body_still_protected(self) -> None:
        command = (
            "./.venv/bin/python gen.py && cat > out.txt <<'EOF'\n"
            "./.venv/bin/python is file content here\n"
            "EOF"
        )
        resolved, subs = _resolve_grounded_interpreter(command, self.root)
        self.assertEqual(len(subs), 1)
        self.assertIn("./.venv/bin/python is file content here", resolved)

    def test_unrewritten_token_warns(self) -> None:
        with self.assertLogs(
            "freetalon.orchestrator.executor", level="WARNING"
        ) as logs:
            resolved, subs = _resolve_grounded_interpreter(
                "echo ./.venv/bin/python", self.root
            )
        self.assertEqual(subs, [])
        self.assertTrue(any("survived resolution" in line for line in logs.output))

    def test_successful_rewrite_does_not_warn(self) -> None:
        with self.assertNoLogs("freetalon.orchestrator.executor", level="WARNING"):
            _resolve_grounded_interpreter(
                "./.venv/bin/python -m unittest tests.test_x", self.root
            )


if __name__ == "__main__":
    unittest.main()
