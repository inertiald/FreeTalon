"""Tests for freetalon.pairing.post_claim (post-claim automation).

Everything here is hermetic: the switch is a transcript fake, the
publish CLI is a recording fake, and all files live in temp dirs.
The canned transcripts use the EdgeSwitch fw 1.7.1 shapes
established in provisioning/switch/README.md and the observed
`show vlan <id>` output.
"""

from __future__ import annotations

import json
import subprocess
import tempfile
import unittest
from datetime import datetime
from pathlib import Path

from freetalon.pairing.post_claim import (
    BASELINED,
    DONE,
    DRY_RUN,
    EXISTS,
    PRESENT,
    RETRY,
    SKIP,
    Config,
    PostClaimDaemon,
    StateCorruptError,
    SwitchError,
    bounce_commands,
    fleet_name,
    move_commands,
    nodes_yaml_macs,
    normalize_mac,
    parse_fdb_ports,
    parse_vlan_members,
    save_commands,
)

MAC1 = "1c:69:7a:d9:8a:bf"  # node #1, port 0/1
MAC2 = "88:ae:dd:61:77:fa"  # node #2, port 0/2
MAC3 = "1c:69:7a:d8:cc:b0"  # node #3, port 0/3


def fdb_transcript(rows: list[tuple[int, str, str]]) -> str:
    lines = [
        "",
        "VLAN ID  MAC Address          Interface   IfIndex  Status",
        "-------  -------------------  ---------   -------  --------",
    ]
    for vlan, mac, port in rows:
        lines.append(f"{vlan:<8} {mac.upper():<20} {port:<10} 1        Learned")
    lines.append("")
    return "\n".join(lines)


def vlan_transcript(vlan_id: int, members: dict[str, str]) -> str:
    lines = [
        "",
        f"VLAN ID: {vlan_id}",
        f"VLAN Name: VLAN{vlan_id:04d}",
        "VLAN Type: Static",
        "",
        "Interface   Current   Configured   Tagging",
        "----------  --------  -----------  --------",
    ]
    for port in sorted(members):
        current = members[port]
        configured = "Include" if current == "Include" else "Autodetect"
        lines.append(f"{port:<11} {current:<9} {configured:<12} Untagged")
    lines.append("")
    return "\n".join(lines)


class FakeSwitch:
    """A tiny stateful EdgeSwitch stand-in driven by transcripts."""

    def __init__(
        self,
        fdb_rows: list[tuple[int, str, str]],
        members40: dict[str, str],
        members50: dict[str, str],
        *,
        invalid_commands: set[str] | None = None,
        move_takes: bool = True,
        fail_with: Exception | None = None,
    ) -> None:
        self.fdb_rows = list(fdb_rows)
        self.members = {40: dict(members40), 50: dict(members50)}
        self.invalid_commands = invalid_commands or set()
        self.move_takes = move_takes
        self.fail_with = fail_with
        self.sessions: list[list[str]] = []

    def run_session(self, commands: list[str]) -> str:
        self.sessions.append(list(commands))
        if self.fail_with is not None:
            raise self.fail_with
        joined = "\n".join(commands)
        for bad in self.invalid_commands:
            if bad in joined:
                return "% Invalid input detected at '^' marker."
        if "show mac-addr-table" in joined or "show bridge address-table" in joined:
            return fdb_transcript(self.fdb_rows)
        for vlan in (40, 50):
            if f"show vlan {vlan}" in joined:
                return vlan_transcript(vlan, self.members[vlan])
        if "switchport access vlan" in joined:
            if self.move_takes:
                port = next(c.split()[-1] for c in commands if c.startswith("interface"))
                target = int(
                    next(c.rsplit(" ", 1)[-1] for c in commands if "switchport" in c)
                )
                other = 50 if target == 40 else 40
                self.members[target][port] = "Include"
                self.members[other][port] = "Exclude"
            return ""
        if "write memory" in joined:
            return "Configuration Saved!"
        return ""


class FakePublishRunner:
    """Stands in for subprocess.run of the updates publish CLI."""

    def __init__(self, *, succeed: bool = True) -> None:
        self.calls: list[list[str]] = []
        self.succeed = succeed

    def __call__(self, argv, **kwargs):
        self.calls.append(list(argv))
        if not self.succeed:
            return subprocess.CompletedProcess(argv, 1, "", "boom")
        fleet_dir = argv[argv.index("--fleet-dir") + 1]
        machine_id = argv[argv.index("--machine-id") + 1]
        dest = Path(fleet_dir) / "bundles" / f"{machine_id}.json"
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text("{}", encoding="utf-8")
        return subprocess.CompletedProcess(
            argv, 0, f"published bundle fake for {machine_id}", ""
        )


def make_record(code="OTTER-2118", mac=MAC2, hostname="freetalon-77fa",
                machine_id="7919aae4eaa248869e086e53365f86bf", claimed_at=1000.0,
                status="claimed"):
    return {
        "code": code,
        "nonce": "ab" * 16,
        "machine_id": machine_id,
        "hostname": hostname,
        "mac": mac,
        "status": status,
        "credentials": None,
        "created_at": claimed_at - 100.0,
        "expires_at": claimed_at + 1700.0,
        "confirmed_at": claimed_at - 10.0,
        "claimed_at": claimed_at if status == "claimed" else None,
    }


class TempConfigMixin:
    def make_config(self, root: Path, **overrides) -> Config:
        (root / "console.py").write_text("# console\n", encoding="utf-8")
        (root / "netplan.yaml").write_text("network:\n", encoding="utf-8")
        (root / "nodes.yaml").write_text(SAMPLE_NODES_YAML, encoding="utf-8")
        kwargs = dict(
            store_path=str(root / "pairing-store.json"),
            state_path=str(root / "post-claim-state.json"),
            poll_seconds=0.0,
            retry_backoff_seconds=0.0,
            fleet_dir=str(root / "fleet"),
            fleet_key=str(root / "fleet-key"),
            repo_root=str(root),
            console_source=str(root / "console.py"),
            netplan_source=str(root / "netplan.yaml"),
            staging_root=str(root / "staging"),
            nodes_yaml_path=str(root / "nodes.yaml"),
            switch_workdir=str(root / "switch-runs"),
        )
        kwargs.update(overrides)
        return Config(**kwargs)

    def write_store(self, cfg: Config, records: list[dict]) -> None:
        payload = {"version": 1, "records": {r["code"]: r for r in records}}
        Path(cfg.store_path).write_text(json.dumps(payload), encoding="utf-8")


SAMPLE_NODES_YAML = """# FreeTalon M6 node map (test sample in the real file's shape).
nodes:
  # --- Sandbox proof ---
  - mac: "52:54:00:00:40:01"
    name: kestrel-vm
    mode: compute
  - mac: "1c:69:7a:d9:8a:bf"
    name: freetalon-8abf
    mode: compute
"""


# ---------------------------------------------------------------------
# Parsing
# ---------------------------------------------------------------------


class NormalizeMacTests(unittest.TestCase):
    def test_colon_forms(self):
        self.assertEqual(normalize_mac("1C:69:7A:D9:8A:BF"), MAC1)
        self.assertEqual(normalize_mac(" 88:ae:dd:61:77:fa "), MAC2)

    def test_dotted_and_hyphen_forms(self):
        self.assertEqual(normalize_mac("1c69.7ad9.8abf"), MAC1)
        self.assertEqual(normalize_mac("88-AE-DD-61-77-FA"), MAC2)

    def test_garbage(self):
        self.assertIsNone(normalize_mac("not-a-mac"))
        self.assertIsNone(normalize_mac("1c:69:7a:d9:8a"))  # too short
        self.assertIsNone(normalize_mac(None))
        self.assertIsNone(normalize_mac(42))


class FdbParsingTests(unittest.TestCase):
    def test_single_port(self):
        text = fdb_transcript([(40, MAC2, "0/2"), (50, MAC1, "0/1")])
        self.assertEqual(parse_fdb_ports(text, MAC2), {"0/2"})
        self.assertEqual(parse_fdb_ports(text, MAC1), {"0/1"})

    def test_same_port_two_vlan_rows_counts_once(self):
        text = fdb_transcript([(40, MAC2, "0/2"), (50, MAC2, "0/2")])
        self.assertEqual(parse_fdb_ports(text, MAC2), {"0/2"})

    def test_two_ports(self):
        text = fdb_transcript([(40, MAC2, "0/2"), (40, MAC2, "0/7")])
        self.assertEqual(parse_fdb_ports(text, MAC2), {"0/2", "0/7"})

    def test_absent(self):
        text = fdb_transcript([(50, MAC1, "0/1")])
        self.assertEqual(parse_fdb_ports(text, MAC2), set())

    def test_near_miss_mac_is_not_a_match(self):
        # Guard (a): ...:8a:be is a different node than ...:8a:bf.
        text = fdb_transcript([(40, "1c:69:7a:d9:8a:be", "0/5")])
        self.assertEqual(parse_fdb_ports(text, MAC1), set())

    def test_dotted_rendering(self):
        text = "40  88ae.dd61.77fa  0/2  Learned"
        self.assertEqual(parse_fdb_ports(text, MAC2), {"0/2"})


class VlanMembersParsingTests(unittest.TestCase):
    def test_members(self):
        text = vlan_transcript(40, {"0/1": "Exclude", "0/2": "Include"})
        self.assertEqual(
            parse_vlan_members(text, 40), {"0/1": "Exclude", "0/2": "Include"}
        )

    def test_wrong_vlan_header_rejected(self):
        text = vlan_transcript(50, {"0/2": "Include"})
        self.assertEqual(parse_vlan_members(text, 40), {})

    def test_no_header_rejected(self):
        self.assertEqual(parse_vlan_members("0/2  Include  Include  Untagged", 40), {})


class CommandShapeTests(unittest.TestCase):
    def test_move_shape(self):
        cmds = move_commands("0/2", 50)
        self.assertIn("interface 0/2", cmds)
        self.assertIn("switchport access vlan 50", cmds)
        self.assertNotIn("write memory", cmds)

    def test_save_is_its_own_clean_session(self):
        cmds = save_commands(50)
        self.assertIn("write memory", cmds)
        self.assertFalse(any("switchport" in c for c in cmds))
        self.assertFalse(any(c == "configure" for c in cmds))

    def test_bounce_shape(self):
        cmds = bounce_commands("0/2")
        self.assertLess(cmds.index("shutdown"), cmds.index("no shutdown"))


# ---------------------------------------------------------------------
# VLAN action
# ---------------------------------------------------------------------


class VlanActionTests(TempConfigMixin, unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.cfg = self.make_config(self.root)

    def tearDown(self):
        self._tmp.cleanup()

    def daemon(self, switch, **cfg_overrides):
        cfg = self.make_config(self.root, **cfg_overrides) if cfg_overrides else self.cfg
        return PostClaimDaemon(cfg, switch_runner=switch)

    def good_switch(self, **kw):
        return FakeSwitch(
            fdb_rows=[(40, MAC2, "0/2")],
            members40={"0/2": "Include"},
            members50={"0/2": "Exclude"},
            **kw,
        )

    def test_dry_run_happy_path_touches_nothing(self):
        switch = self.good_switch()
        result = self.daemon(switch).action_vlan(make_record(), {"attempts": 0})
        self.assertEqual(result.status, DRY_RUN)
        self.assertIn("0/2", result.detail)
        # Only read-only sessions ran: no configure anywhere.
        for session in switch.sessions:
            self.assertNotIn("configure", session)
            self.assertFalse(any("switchport" in c for c in session))

    def test_guard_b_multiple_ports(self):
        switch = FakeSwitch(
            fdb_rows=[(40, MAC2, "0/2"), (40, MAC2, "0/7")],
            members40={}, members50={},
        )
        result = self.daemon(switch).action_vlan(make_record(), {"attempts": 0})
        self.assertEqual(result.status, SKIP)
        self.assertEqual(len(switch.sessions), 1)

    def test_guard_a_near_miss_mac_retries_as_not_found(self):
        switch = FakeSwitch(
            fdb_rows=[(40, "88:ae:dd:61:77:fb", "0/2")],
            members40={}, members50={},
        )
        result = self.daemon(switch).action_vlan(make_record(), {"attempts": 0})
        self.assertEqual(result.status, RETRY)

    def test_fdb_absent_eventually_skips(self):
        switch = FakeSwitch(fdb_rows=[], members40={}, members50={})
        daemon = self.daemon(switch)
        state = {"attempts": self.cfg.fdb_max_attempts - 1}
        result = daemon.action_vlan(make_record(), state)
        self.assertEqual(result.status, SKIP)

    def test_guard_d_excluded_port(self):
        switch = FakeSwitch(
            fdb_rows=[(40, MAC2, "0/49")],
            members40={"0/49": "Include"}, members50={},
        )
        result = self.daemon(switch).action_vlan(make_record(), {"attempts": 0})
        self.assertEqual(result.status, SKIP)
        self.assertIn("exclusion", result.detail)
        self.assertEqual(len(switch.sessions), 1)

    def test_guard_c_port_already_on_fleet_vlan(self):
        switch = FakeSwitch(
            fdb_rows=[(50, MAC2, "0/2")],
            members40={"0/2": "Exclude"}, members50={"0/2": "Include"},
        )
        result = self.daemon(switch).action_vlan(make_record(), {"attempts": 0})
        self.assertEqual(result.status, SKIP)
        for session in switch.sessions:
            self.assertNotIn("configure", session)

    def test_live_happy_path_session_order(self):
        switch = self.good_switch()
        daemon = self.daemon(switch, vlan_dry_run=False)
        result = daemon.action_vlan(make_record(), {"attempts": 0})
        self.assertEqual(result.status, DONE)
        kinds = []
        for session in switch.sessions:
            joined = "\n".join(session)
            if "mac-addr-table" in joined or "bridge address-table" in joined:
                kinds.append("fdb")
            elif "switchport" in joined:
                kinds.append("move")
            elif "write memory" in joined:
                kinds.append("save")
            elif "shutdown" in joined:
                kinds.append("bounce")
            elif "show vlan 40" in joined:
                kinds.append("vlan40")
            elif "show vlan 50" in joined:
                kinds.append("vlan50")
        self.assertEqual(
            kinds, ["fdb", "vlan40", "vlan50", "move", "vlan50", "save", "bounce"]
        )

    def test_live_move_not_taken_means_no_save(self):
        switch = self.good_switch(move_takes=False)
        daemon = self.daemon(switch, vlan_dry_run=False)
        result = daemon.action_vlan(make_record(), {"attempts": 0})
        self.assertEqual(result.status, RETRY)
        for session in switch.sessions:
            self.assertNotIn("write memory", session)
            self.assertNotIn("shutdown", session)

    def test_transport_failure_retries(self):
        switch = self.good_switch(fail_with=SwitchError("No route to host"))
        result = self.daemon(switch).action_vlan(make_record(), {"attempts": 0})
        self.assertEqual(result.status, RETRY)

    def test_fdb_command_fallback(self):
        switch = self.good_switch(invalid_commands={"show mac-addr-table"})
        result = self.daemon(switch).action_vlan(make_record(), {"attempts": 0})
        self.assertEqual(result.status, DRY_RUN)
        self.assertTrue(
            any("show bridge address-table" in "\n".join(s) for s in switch.sessions)
        )


# ---------------------------------------------------------------------
# Bundle action
# ---------------------------------------------------------------------


class BundleActionTests(TempConfigMixin, unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.cfg = self.make_config(self.root)
        self.runner = FakePublishRunner()
        self.daemon = PostClaimDaemon(
            self.cfg,
            command_runner=self.runner,
            today_fn=lambda: datetime(2026, 11, 28),
        )

    def tearDown(self):
        self._tmp.cleanup()

    def test_existing_bundle_is_not_overwritten(self):
        dest = Path(self.cfg.fleet_dir) / "bundles" / "7919aae4eaa248869e086e53365f86bf.json"
        dest.parent.mkdir(parents=True)
        dest.write_text("original", encoding="utf-8")
        result = self.daemon.action_bundle(make_record())
        self.assertEqual(result.status, EXISTS)
        self.assertEqual(self.runner.calls, [])
        self.assertEqual(dest.read_text(encoding="utf-8"), "original")

    def test_publish_success(self):
        result = self.daemon.action_bundle(make_record())
        self.assertEqual(result.status, DONE)
        self.assertEqual(len(self.runner.calls), 1)
        argv = self.runner.calls[0]
        self.assertIn("publish", argv)
        self.assertIn("--reboot", argv)
        self.assertEqual(argv[argv.index("--version") + 1], "2026.11.28-1")
        specs = [argv[i + 1] for i, a in enumerate(argv) if a == "--file"]
        self.assertEqual(len(specs), 3)
        self.assertTrue(any(s.startswith("node_console.py=/usr/local/lib/freetalon/node_console.py=") for s in specs))
        self.assertTrue(any(s.startswith("00-freetalon.yaml=/etc/netplan/00-freetalon.yaml=") for s in specs))
        self.assertTrue(any(s.startswith("node-mac=/etc/freetalon/node-mac=") for s in specs))
        staged_mac = (
            Path(self.cfg.staging_root)
            / "7919aae4eaa248869e086e53365f86bf"
            / "node-mac"
        )
        self.assertEqual(staged_mac.read_text(encoding="utf-8"), MAC2 + "\n")

    def test_publish_failure_retries(self):
        self.runner.succeed = False
        result = self.daemon.action_bundle(make_record())
        self.assertEqual(result.status, RETRY)

    def test_missing_mac_skips(self):
        result = self.daemon.action_bundle(make_record(mac=None))
        self.assertEqual(result.status, SKIP)
        self.assertEqual(self.runner.calls, [])

    def test_missing_machine_id_skips(self):
        record = make_record()
        record["machine_id"] = None
        result = self.daemon.action_bundle(record)
        self.assertEqual(result.status, SKIP)


# ---------------------------------------------------------------------
# Fleet-name derivation
# ---------------------------------------------------------------------


class FleetNameTests(unittest.TestCase):
    def test_known_fleet_macs(self):
        self.assertEqual(fleet_name(MAC1), "freetalon-8abf")
        self.assertEqual(fleet_name(MAC2), "freetalon-77fa")
        self.assertEqual(fleet_name(MAC3), "freetalon-ccb0")

    def test_renderings_normalize_to_the_same_name(self):
        self.assertEqual(fleet_name("1C:69:7A:D8:CC:B0"), "freetalon-ccb0")
        self.assertEqual(fleet_name("1c69.7ad8.ccb0"), "freetalon-ccb0")
        self.assertEqual(fleet_name("1c-69-7a-d8-cc-b0"), "freetalon-ccb0")

    def test_unusable_mac_has_no_name(self):
        self.assertIsNone(fleet_name("not-a-mac"))
        self.assertIsNone(fleet_name(None))
        self.assertIsNone(fleet_name(""))


# ---------------------------------------------------------------------
# nodes.yaml action
# ---------------------------------------------------------------------


class NodesYamlActionTests(TempConfigMixin, unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.cfg = self.make_config(self.root)
        self.daemon = PostClaimDaemon(self.cfg)

    def tearDown(self):
        self._tmp.cleanup()

    def test_append_once_in_proven_format(self):
        result = self.daemon.action_nodes_yaml(make_record())
        self.assertEqual(result.status, DONE)
        text = Path(self.cfg.nodes_yaml_path).read_text(encoding="utf-8")
        self.assertIn(f'  - mac: "{MAC2}"\n    name: freetalon-77fa\n    mode: compute\n', text)
        self.assertIn(MAC2, nodes_yaml_macs(text))

    def test_second_run_is_present_not_duplicated(self):
        self.daemon.action_nodes_yaml(make_record())
        result = self.daemon.action_nodes_yaml(make_record())
        self.assertEqual(result.status, PRESENT)
        text = Path(self.cfg.nodes_yaml_path).read_text(encoding="utf-8")
        self.assertEqual(text.count(MAC2), 1)

    def test_existing_mac_recognized(self):
        result = self.daemon.action_nodes_yaml(make_record(mac=MAC1, hostname="x"))
        self.assertEqual(result.status, PRESENT)

    def test_missing_hostname_skips(self):
        result = self.daemon.action_nodes_yaml(make_record(hostname=None))
        self.assertEqual(result.status, SKIP)

    def test_generic_claim_hostname_records_mac_derived_name(self):
        # Claims arrive with the generic hostname "freetalon-node" on
        # every node; the entry must carry the MAC-derived name.
        result = self.daemon.action_nodes_yaml(
            make_record(mac=MAC3, hostname="freetalon-node")
        )
        self.assertEqual(result.status, DONE)
        text = Path(self.cfg.nodes_yaml_path).read_text(encoding="utf-8")
        self.assertIn(
            f'  - mac: "{MAC3}"\n    name: freetalon-ccb0\n    mode: compute\n',
            text,
        )
        self.assertNotIn("name: freetalon-node", text)

    def test_foreign_claim_hostname_is_not_recorded(self):
        # Even a claim reporting another node's name records the name
        # its own MAC derives -- two nodes can never collide.
        result = self.daemon.action_nodes_yaml(
            make_record(mac=MAC3, hostname="freetalon-77fa")
        )
        self.assertEqual(result.status, DONE)
        text = Path(self.cfg.nodes_yaml_path).read_text(encoding="utf-8")
        self.assertIn("name: freetalon-ccb0", text)


# ---------------------------------------------------------------------
# Daemon flow: baselining, new claims, re-claims, corrupt state
# ---------------------------------------------------------------------


class DaemonFlowTests(TempConfigMixin, unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.cfg = self.make_config(self.root)
        self.runner = FakePublishRunner()
        self.switch = FakeSwitch(
            fdb_rows=[(40, MAC2, "0/2")],
            members40={"0/2": "Include"},
            members50={"0/2": "Exclude"},
        )

    def tearDown(self):
        self._tmp.cleanup()

    def daemon(self) -> PostClaimDaemon:
        return PostClaimDaemon(
            self.cfg,
            switch_runner=self.switch,
            command_runner=self.runner,
            today_fn=lambda: datetime(2026, 11, 28),
        )

    def test_first_start_baselines_historical_claims(self):
        self.write_store(self.cfg, [make_record()])
        daemon = self.daemon()
        daemon.poll_once()
        self.assertEqual(self.runner.calls, [])
        self.assertEqual(self.switch.sessions, [])
        text = Path(self.cfg.nodes_yaml_path).read_text(encoding="utf-8")
        self.assertNotIn(MAC2, text)
        entry = daemon._state["actions"]["OTTER-2118"]
        self.assertTrue(
            all(a["status"] == BASELINED for a in entry["actions"].values())
        )

    def test_new_claim_after_baseline_is_processed(self):
        self.write_store(self.cfg, [make_record(code="MAGNET-0605", mac=MAC1,
                                                 hostname="freetalon-8abf",
                                                 machine_id="027d9778c61d446c91c71e5f71e4b334",
                                                 claimed_at=900.0)])
        daemon = self.daemon()
        daemon.poll_once()  # baseline
        self.write_store(self.cfg, [
            make_record(code="MAGNET-0605", mac=MAC1, hostname="freetalon-8abf",
                        machine_id="027d9778c61d446c91c71e5f71e4b334", claimed_at=900.0),
            make_record(),
        ])
        daemon.poll_once()
        entry = daemon._state["actions"]["OTTER-2118"]["actions"]
        self.assertEqual(entry["bundle"]["status"], DONE)
        self.assertEqual(entry["nodes_yaml"]["status"], DONE)
        self.assertEqual(entry["vlan"]["status"], DRY_RUN)
        self.assertEqual(len(self.runner.calls), 1)

    def test_unclaimed_records_are_ignored(self):
        Path(self.cfg.state_path).write_text(
            json.dumps({"version": 1, "baselined": True, "actions": {}}),
            encoding="utf-8",
        )
        self.write_store(self.cfg, [
            make_record(status="confirmed"),
            make_record(code="PEND-0001", status="pending"),
        ])
        daemon = self.daemon()
        daemon.poll_once()
        self.assertEqual(daemon._state["actions"], {})
        self.assertEqual(self.runner.calls, [])

    def test_reclaim_with_new_claimed_at_reprocesses(self):
        Path(self.cfg.state_path).write_text(
            json.dumps({"version": 1, "baselined": True, "actions": {}}),
            encoding="utf-8",
        )
        self.write_store(self.cfg, [make_record(claimed_at=1000.0)])
        daemon = self.daemon()
        daemon.poll_once()
        first = daemon._state["actions"]["OTTER-2118"]
        self.assertEqual(first["actions"]["bundle"]["status"], DONE)
        # Same code, claimed again in a new window.
        self.write_store(self.cfg, [make_record(claimed_at=2000.0)])
        daemon.poll_once()
        second = daemon._state["actions"]["OTTER-2118"]
        self.assertEqual(second["claim_id"], 2000.0)
        self.assertEqual(second["actions"]["bundle"]["status"], EXISTS)

    def test_corrupt_state_is_a_loud_failure(self):
        Path(self.cfg.state_path).write_text("not json", encoding="utf-8")
        with self.assertRaises(StateCorruptError):
            self.daemon()


class ConfigTests(unittest.TestCase):
    def test_vlan_dry_run_defaults_on(self):
        self.assertTrue(Config.from_env({}).vlan_dry_run)

    def test_vlan_dry_run_flag(self):
        self.assertFalse(Config.from_env({"FREETALON_VLAN_DRY_RUN": "0"}).vlan_dry_run)
        self.assertFalse(Config.from_env({"FREETALON_VLAN_DRY_RUN": "false"}).vlan_dry_run)
        self.assertTrue(Config.from_env({"FREETALON_VLAN_DRY_RUN": "1"}).vlan_dry_run)

    def test_excluded_ports_from_env(self):
        cfg = Config.from_env({"FREETALON_SWITCH_EXCLUDED_PORTS": "0/49, 0/50"})
        self.assertEqual(cfg.excluded_ports, frozenset({"0/49", "0/50"}))


if __name__ == "__main__":
    unittest.main()
