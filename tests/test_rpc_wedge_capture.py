"""Tests for scripts/rpc_wedge_capture.py (rpc-wedge instrumentation).

The wedge diagnosis (e5-pool-wedge-diagnosis-2026-12-30.md S4) found
the records at a pool freeze cannot distinguish (a) rpc compute
threads busy-looping in a graph op, (b) rpc spinning on a socket
recv/send, or (c) pathological graph re-computation. These tests pin
the capture tool's pure logic: /proc stat parsing (comm may contain
spaces and parens), CPU-delta maths, wchan classification, the wedge
hint rules, /slots progress extraction across llama.cpp shapes, the
ssh command construction (fleet-control-key + fabric addresses from
freetalon/recovery/pool_rpc.py), and the remote capture script's
required sections.
"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(
    0, str(Path(__file__).resolve().parent.parent / "scripts"))

import rpc_wedge_capture as rwc  # noqa: E402


def _stat_line(pid=100, tid=None, comm="ggml-rpc-server",
               state="R", utime=1000, stime=500):
    # /proc/<pid>/stat: fields 1..52; after comm (field 2, in parens)
    # the remaining fields start at state (field 3). utime=14,
    # stime=15 -> indices 11 and 12 of the post-comm token list.
    rest = [state] + ["0"] * 10 + [str(utime), str(stime)] + ["0"] * 20
    return "%d (%s) %s" % (pid, comm, " ".join(rest))


class TestParseProcStat(unittest.TestCase):
    def test_parses_basic_fields(self):
        rec = rwc.parse_proc_stat(_stat_line())
        self.assertEqual(rec["pid"], 100)
        self.assertEqual(rec["comm"], "ggml-rpc-server")
        self.assertEqual(rec["state"], "R")
        self.assertEqual(rec["utime"], 1000)
        self.assertEqual(rec["stime"], 500)
        self.assertEqual(rec["total_ticks"], 1500)

    def test_comm_with_spaces_and_parens(self):
        rec = rwc.parse_proc_stat(
            _stat_line(comm="rpc (worker) 1", utime=7, stime=3))
        self.assertEqual(rec["comm"], "rpc (worker) 1")
        self.assertEqual(rec["total_ticks"], 10)

    def test_rejects_garbage(self):
        with self.assertRaises(ValueError):
            rwc.parse_proc_stat("not a stat line")
        with self.assertRaises(ValueError):
            rwc.parse_proc_stat("")


class TestCpuPercent(unittest.TestCase):
    def test_six_threads_five_seconds(self):
        # 3000 ticks at 100 Hz over 5 s = 30 s CPU / 5 s wall = 600%.
        self.assertAlmostEqual(
            rwc.cpu_percent(1500, 4500, 5.0, clk_tck=100), 600.0)

    def test_zero_wall_is_zero(self):
        self.assertEqual(rwc.cpu_percent(0, 100, 0.0), 0.0)


class TestWchanClassify(unittest.TestCase):
    def test_running_state_is_on_cpu(self):
        self.assertEqual(rwc.classify_wchan("0", "R"), "on-cpu")
        self.assertEqual(rwc.classify_wchan("-", "R"), "on-cpu")

    def test_socket_waits(self):
        for w in ("__skb_try_recv_datagram", "inet_csk_accept",
                  "do_sys_poll", "sock_alloc_send_pskb"):
            self.assertEqual(
                rwc.classify_wchan(w, "S"), "socket-or-io-wait", w)

    def test_futex(self):
        self.assertEqual(
            rwc.classify_wchan("futex_wait_queue", "S"), "futex-wait")

    def test_other_kernel_wait_keeps_name(self):
        self.assertEqual(
            rwc.classify_wchan("wait_woken", "S"),
            "kernel-wait:wait_woken")


class TestWedgeHints(unittest.TestCase):
    def test_high_cpu_mostly_on_cpu_threads(self):
        hints = rwc.wedge_hints(
            rpc_cpu_pct=600.0, on_cpu=6, socket_wait=0, futex_wait=1,
            total_threads=7, llama_cpu_pct=0.0)
        joined = " ".join(hints)
        self.assertIn("(a)", joined)
        self.assertIn("(c)", joined)
        self.assertIn("llama-server", joined)

    def test_high_cpu_socket_dominated(self):
        hints = rwc.wedge_hints(
            rpc_cpu_pct=320.0, on_cpu=0, socket_wait=5, futex_wait=0,
            total_threads=6, llama_cpu_pct=1.0)
        self.assertIn("(b)", " ".join(hints))

    def test_quiet_rpc_is_named_not_a_spin(self):
        hints = rwc.wedge_hints(
            rpc_cpu_pct=3.0, on_cpu=0, socket_wait=2, futex_wait=2,
            total_threads=4, llama_cpu_pct=0.5)
        self.assertIn("not burning", " ".join(hints))


class TestSlotsProgress(unittest.TestCase):
    def test_next_token_shape(self):
        slots = [
            {"id": 0, "is_processing": True,
             "next_token": {"n_prompt_tokens_processed": 1200,
                            "n_decoded": 40}},
            {"id": 1, "is_processing": False,
             "next_token": {"n_prompt_tokens_processed": 0,
                            "n_decoded": 0}},
        ]
        prog = rwc.slots_progress(slots)
        self.assertEqual(prog[0]["prompt_tokens_processed"], 1200)
        self.assertEqual(prog[0]["decoded"], 40)
        self.assertTrue(prog[0]["is_processing"])

    def test_flat_shape(self):
        slots = [{"id": 2, "is_processing": True,
                  "n_prompt_tokens_processed": 77, "n_decoded": 3}]
        prog = rwc.slots_progress(slots)
        self.assertEqual(prog[2]["prompt_tokens_processed"], 77)

    def test_delta_and_freeze_flag(self):
        a = [{"id": 0, "is_processing": True,
              "next_token": {"n_prompt_tokens_processed": 500,
                             "n_decoded": 10}}]
        b = [{"id": 0, "is_processing": True,
              "next_token": {"n_prompt_tokens_processed": 500,
                             "n_decoded": 10}}]
        delta = rwc.slots_delta(rwc.slots_progress(a),
                                rwc.slots_progress(b))
        self.assertEqual(delta[0]["prompt_delta"], 0)
        self.assertTrue(delta[0]["frozen"])
        c = [{"id": 0, "is_processing": True,
              "next_token": {"n_prompt_tokens_processed": 640,
                             "n_decoded": 12}}]
        delta2 = rwc.slots_delta(rwc.slots_progress(a),
                                 rwc.slots_progress(c))
        self.assertFalse(delta2[0]["frozen"])


class TestTargetsAndCommands(unittest.TestCase):
    def test_rpc_nodes_come_from_pool_rpc_module(self):
        targets = rwc.rpc_targets()
        self.assertEqual(
            {t["name"] for t in targets}, {"9c00", "9c2c"})
        for t in targets:
            self.assertTrue(t["fabric_ip"].startswith("10.99.0."))

    def test_unknown_node_rejected(self):
        with self.assertRaises(ValueError):
            rwc.rpc_target("9c99")

    def test_ssh_command_shape(self):
        cmd = rwc.build_ssh_command(rwc.rpc_target("9c2c"))
        joined = " ".join(cmd)
        self.assertIn("fleet-control-key", joined)
        self.assertIn("BatchMode=yes", joined)
        self.assertIn("node@10.99.0.14", joined)
        self.assertIn("bash", cmd[-1] if cmd[-1] == "bash" else joined)

    def test_custom_key_path_is_used(self):
        cmd = rwc.build_ssh_command(
            rwc.rpc_target("9c00"), key_path="/var/lib/freetalon/k")
        self.assertIn("/var/lib/freetalon/k", " ".join(cmd))


class TestRemoteScript(unittest.TestCase):
    def test_required_sections_present(self):
        script = rwc.remote_capture_script(delta_s=5)
        for needle in ("/task/", "/stat", "wchan", "syscall",
                       "journalctl", "freetalon-pool-rpc.service",
                       "ggml-rpc-server", "SAMPLE1", "SAMPLE2",
                       "sleep 5"):
            self.assertIn(needle, script)

    def test_stack_attempt_is_bounded_and_optional(self):
        script = rwc.remote_capture_script(delta_s=5)
        self.assertIn("gdb", script)
        self.assertIn("timeout", script)
        self.assertIn("STACK_ATTEMPT", script)


class TestBundleNaming(unittest.TestCase):
    def test_slug(self):
        self.assertEqual(
            rwc.slugify("Freeze at 11:08 PT!"), "freeze-at-11-08-pt")
        self.assertEqual(rwc.slugify(""), "freeze")
        self.assertEqual(rwc.slugify("---"), "freeze")

    def test_bundle_name_has_utc_timestamp(self):
        name = rwc.bundle_name("wedge", when="2026-12-30T19:08:21Z")
        self.assertEqual(
            name, "rpc-wedge-20261230T190821Z-wedge")


class TestParseThreadSample(unittest.TestCase):
    def test_parses_labelled_records(self):
        text = (
            "TID 11\nSTAT %s\nWCHAN 0\n"
            "TID 12\nSTAT %s\nWCHAN futex_wait_queue\n"
            % (_stat_line(pid=11, state="R", utime=10, stime=5),
               _stat_line(pid=12, state="S", utime=1, stime=1)))
        threads = rwc.parse_thread_sample(text)
        self.assertEqual(set(threads), {11, 12})
        self.assertEqual(threads[11]["wchan"], "0")
        self.assertEqual(threads[12]["state"], "S")
        self.assertEqual(
            rwc.classify_wchan(threads[12]["wchan"],
                               threads[12]["state"]), "futex-wait")


if __name__ == "__main__":
    unittest.main()
