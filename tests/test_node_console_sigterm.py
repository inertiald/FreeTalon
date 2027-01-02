"""Node console SIGTERM clean-exit tests.

Raw-artifact diagnosis (2026-12-30, node 9c00): systemd stopping
freetalon-node-console.service at 22:27:27Z recorded
"Main process exited, code=exited, status=1/FAILURE" -- a stop looked
like a failure. Reproduced on seeker7 under a pty: the console exits 1
on SIGTERM, while a plain Python process dies by the signal (143).
strace showed why: ncurses installs its own SIGTERM handler when
initscr runs; that handler cleans up the screen and calls exit(1).
node_console.py installed no SIGTERM handler of its own (only SIGINT
was ignored), and any handler installed before curses.wrapper would
be overwritten by ncurses anyway.

The fix: a SIGTERM handler that raises SystemExit(0), installed in
main() before the UI starts (covers the plain fallback and the
pre-curses window) and re-installed at the top of curses_main --
i.e. after ncurses has installed its handler -- so the curses path
exits 0 as well. SystemExit is a BaseException, so the
``except Exception: plain_main()`` fallback in main() cannot swallow
it and resurrect the console during shutdown.
"""

from __future__ import annotations

import importlib.util
import os
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

CONSOLE_PATH = (
    Path(__file__).resolve().parents[1]
    / "freetalon" / "pairing" / "node_console.py"
)


def _load_console(tmp: Path):
    env = {
        "FREETALON_ETC": str(tmp / "etc"),
        "FREETALON_VAR": str(tmp / "var"),
    }
    with mock.patch.dict(os.environ, env):
        spec = importlib.util.spec_from_file_location(
            "node_console_sigterm_test", CONSOLE_PATH)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
    return module


class SigtermHandlerUnitTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        (self.tmp / "etc").mkdir(parents=True, exist_ok=True)
        (self.tmp / "var").mkdir(parents=True, exist_ok=True)
        self.mod = _load_console(self.tmp)
        self._old = signal.getsignal(signal.SIGTERM)

    def tearDown(self):
        signal.signal(signal.SIGTERM, self._old)
        self._tmp.cleanup()

    def test_handler_raises_systemexit_zero(self):
        with self.assertRaises(SystemExit) as ctx:
            self.mod.handle_sigterm(signal.SIGTERM, None)
        self.assertEqual(ctx.exception.code, 0)

    def test_installer_replaces_sigterm_handler(self):
        self.mod.install_sigterm_handler()
        self.assertEqual(
            signal.getsignal(signal.SIGTERM), self.mod.handle_sigterm)


@unittest.skipUnless(os.name == "posix", "pty/SIGTERM test is POSIX-only")
class SigtermExitIntegrationTests(unittest.TestCase):
    def _spawn_env(self, tmp: Path):
        env = dict(os.environ)
        env.update({
            "TERM": "linux",
            "FREETALON_ETC": str(tmp / "etc"),
            "FREETALON_VAR": str(tmp / "var"),
            "FREETALON_UPDATER": "0",
            "FREETALON_BEACON": "0",
            "FREETALON_GOSSIP": "0",
        })
        return env

    def test_console_exits_zero_on_sigterm_under_pty(self):
        import pty
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            (tmp / "etc").mkdir(parents=True, exist_ok=True)
            (tmp / "var").mkdir(parents=True, exist_ok=True)
            master, slave = pty.openpty()
            try:
                proc = subprocess.Popen(
                    [sys.executable, str(CONSOLE_PATH)],
                    stdin=slave, stdout=slave, stderr=slave,
                    env=self._spawn_env(tmp), close_fds=True)
            finally:
                os.close(slave)
            try:
                # Give curses time to initialise and draw the main screen.
                deadline = time.time() + 10
                while time.time() < deadline and proc.poll() is None:
                    time.sleep(0.2)
                    # At least 2 s inside the UI before signalling.
                    if time.time() > deadline - 8:
                        break
                self.assertIsNone(
                    proc.poll(), "console exited before SIGTERM")
                proc.send_signal(signal.SIGTERM)
                rc = proc.wait(timeout=10)
            finally:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait(timeout=5)
                os.close(master)
            self.assertEqual(
                rc, 0,
                "console must exit 0 on SIGTERM (systemd stop), got %r" % rc)

    def test_console_exits_zero_on_sigterm_plain_fallback(self):
        # No tty: curses cannot initialise, main() falls back to
        # plain_main() blocked on input(). The handler installed in
        # main() before the UI must still turn SIGTERM into exit 0
        # (pre-fix this path died by the signal, returncode -15).
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            (tmp / "etc").mkdir(parents=True, exist_ok=True)
            (tmp / "var").mkdir(parents=True, exist_ok=True)
            proc = subprocess.Popen(
                [sys.executable, str(CONSOLE_PATH)],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT, env=self._spawn_env(tmp))
            try:
                time.sleep(2.0)
                self.assertIsNone(
                    proc.poll(), "console exited before SIGTERM")
                proc.send_signal(signal.SIGTERM)
                rc = proc.wait(timeout=10)
            finally:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait(timeout=5)
                if proc.stdin is not None:
                    proc.stdin.close()
                if proc.stdout is not None:
                    proc.stdout.close()
            self.assertEqual(
                rc, 0,
                "plain console must exit 0 on SIGTERM, got %r" % rc)


if __name__ == "__main__":
    unittest.main()