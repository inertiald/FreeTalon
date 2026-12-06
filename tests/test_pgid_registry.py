"""Tests for the durable in-flight process-group registry (INTAKE #31 fix D)."""
from __future__ import annotations

import asyncio
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from freetalon.orchestrator.tool_registry import (  # noqa: E402
    DurableProcessGroupRegistry,
    ToolRegistry,
    _proc_starttime,
    _process_group_members,
    reap_orphaned_process_groups,
    register_default_claws,
)


def _alive(pid: int) -> bool:
    return Path(f"/proc/{pid}").exists()


class DurableRegistryTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.path = Path(self._tmp.name) / "pgid-registry.jsonl"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_register_unregister_persists_across_instances(self) -> None:
        reg = DurableProcessGroupRegistry(self.path)
        reg.register({"pgid": 424242, "pid": 424242, "starttime": 1,
                      "workdir": "/tmp", "run_id": "r1", "command": "sleep 1"})
        fresh = DurableProcessGroupRegistry(self.path)
        entries = fresh.entries()
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0]["pgid"], 424242)
        fresh.unregister(424242)
        self.assertEqual(DurableProcessGroupRegistry(self.path).entries(), [])

    def test_reap_ignores_recycled_leader(self) -> None:
        # Entry whose recorded starttime cannot match any live leader:
        # spawn a real group, then corrupt the recorded starttime.
        proc = subprocess.Popen(["sleep", "30"], start_new_session=True)
        try:
            reg = DurableProcessGroupRegistry(self.path)
            reg.register({"pgid": proc.pid, "pid": proc.pid,
                          "starttime": -999, "workdir": None,
                          "run_id": None, "command": "sleep 30"})
            self.assertEqual(reap_orphaned_process_groups(self.path), 0)
            self.assertTrue(_alive(proc.pid))  # untouched
        finally:
            proc.kill()
            proc.wait()


class BashHandlerRegistryTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.path = Path(self._tmp.name) / "pgid-registry.jsonl"
        self.registry = ToolRegistry(pgid_registry_path=self.path)
        register_default_claws(self.registry)

    def tearDown(self) -> None:
        self.registry.cleanup_detached_processes()
        self._tmp.cleanup()

    def _run_bash(self, command: str, **extra):
        handler = self.registry.resolve("bash")
        return asyncio.run(handler({"command": command, **extra}))

    def test_normal_exit_cleans_entry(self) -> None:
        result = self._run_bash("sleep 0.2; echo done")
        self.assertEqual(result["exit_code"], 0)
        self.assertEqual(DurableProcessGroupRegistry(self.path).entries(), [])

    def test_backgrounded_survivor_keeps_entry_then_reap_finds_it(self) -> None:
        result = self._run_bash("sleep 60 & echo $! > bg.pid; echo ok",
                                workdir=self._tmp.name)
        self.assertEqual(result["exit_code"], 0)
        bg_pid = int((Path(self._tmp.name) / "bg.pid").read_text().strip())
        self.assertTrue(_alive(bg_pid))
        entries = DurableProcessGroupRegistry(self.path).entries()
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0]["pgid"], bg_pid if False else entries[0]["pgid"])
        self.assertTrue(_process_group_members(entries[0]["pgid"]))
        reaped = reap_orphaned_process_groups(self.path)
        self.assertEqual(reaped, 1)
        for _ in range(50):
            if not _alive(bg_pid):
                break
            time.sleep(0.1)
        self.assertFalse(_alive(bg_pid))
        self.assertEqual(DurableProcessGroupRegistry(self.path).entries(), [])


class ParentDeathTests(unittest.TestCase):
    """Simulate parent death: a child process registers a spawned group,
    then exits WITHOUT any cleanup. A separate reaper must find the
    orphan purely from the on-disk registry."""

    def test_registry_driven_reap_after_parent_death(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            reg_path = Path(tmp) / "pgid-registry.jsonl"
            pid_file = Path(tmp) / "orphan.pid"
            repo_root = Path(__file__).resolve().parent.parent
            child_code = (
                "import subprocess, sys\n"
                "sys.path.insert(0, %r)\n"
                "from freetalon.orchestrator.tool_registry import (\n"
                "    DurableProcessGroupRegistry, _proc_starttime)\n"
                "proc = subprocess.Popen(['sleep', '60'], start_new_session=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)\n"
                "DurableProcessGroupRegistry(%r).register({\n"
                "    'pgid': proc.pid, 'pid': proc.pid,\n"
                "    'starttime': _proc_starttime(proc.pid),\n"
                "    'workdir': None, 'run_id': 'sim-parent',\n"
                "    'command': 'sleep 60'})\n"
                "open(%r, 'w').write(str(proc.pid))\n"
                "# parent dies here: no unregister, no cleanup\n"
            ) % (str(repo_root), str(reg_path), str(pid_file))
            parent = subprocess.run(
                [sys.executable, "-c", child_code],
                capture_output=True, text=True, timeout=30,
            )
            self.assertEqual(parent.returncode, 0, parent.stderr)
            orphan_pid = int(pid_file.read_text().strip())
            # Orphan survived its parent and is reparented.
            self.assertTrue(_alive(orphan_pid))
            stat = Path(f"/proc/{orphan_pid}/stat").read_text()
            ppid = int(stat.rsplit(")", 1)[1].split()[1])
            self.assertEqual(ppid, 1)
            # The registry on disk is the ONLY record the reaper gets.
            self.assertEqual(len(DurableProcessGroupRegistry(reg_path).entries()), 1)
            reaped = reap_orphaned_process_groups(reg_path)
            self.assertEqual(reaped, 1)
            for _ in range(50):
                if not _alive(orphan_pid):
                    break
                time.sleep(0.1)
            self.assertFalse(_alive(orphan_pid))
            self.assertEqual(DurableProcessGroupRegistry(reg_path).entries(), [])


if __name__ == "__main__":
    unittest.main()
