"""Post-claim automation daemon (companion to the pairing service).

When a fleet node claims its pairing bundle (the GET /pairing/<code>
poll in the pairing service), three mechanical steps remain before
the join is complete. This daemon performs them so no operator hands
are needed:

  1. publish the node's first fleet update bundle (via the
     updates.py publish CLI: standard payload, signed, keyed to the
     node's machine-id, reboot-after-apply),
  2. append the node's real entry to the provisioning nodes.yaml
     map (MAC -> fleet name, mode compute). The recorded name is
     derived from the MAC (freetalon-<last 4 hex>), never the
     claim's self-reported hostname: claims arrive generic
     ("freetalon-node"), identical on every node, so recording it
     would collide as soon as a second node joined.
  3. move the node's switch port from the provisioning VLAN (40) to
     the fleet VLAN (50) on the EdgeSwitch. This action is DRY-RUN
     by default: it performs its read-only lookups, evaluates every
     guard, and logs exactly what it would do, but touches nothing.
     Set FREETALON_VLAN_DRY_RUN=0 to arm it.

Design rules:

  * The pairing service is never modified and never called. This
    daemon reads the pairing store file read-only; in particular it
    NEVER calls the claim endpoint, so it cannot burn a record or
    delay credential delivery. A failure here can only ever mean a
    join step happens late, never that a claim fails.
  * Every action is fire-and-log with its own state. Transport
    failures are retried on later polls; guard failures and bad
    record data are terminal skips, logged loudly. One action's
    failure never blocks the others.
  * On its first ever start (no state file of its own), the daemon
    baselines every already-claimed record without acting:
    historical claims belong to joins an operator already finished
    by hand. A corrupt daemon state file is a loud failure, never a
    silent reset -- the same philosophy as PairingStore.
  * A record that is claimed a second time (expired, re-registered,
    re-claimed) is a NEW claim: actions key off (code, claimed_at).

No credentials live here. Switch credentials stay in switch.env,
read only by the switch driver this daemon shells out to; the fleet
signing key is passed to the updates CLI by path.
"""

from __future__ import annotations

import json
import logging
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

logger = logging.getLogger("freetalon.post_claim")

_REPO_ROOT = Path(__file__).resolve().parent.parent.parent


def _workspace_root(env: dict[str, str] | None = None) -> Path:
    """The operator data root: where operator DATA lives.

    Operator data (pairing store, nodes.yaml, fleet keys, daemon
    state) has no sensible repo default -- it is real site data and
    must stay out of the repo -- so it is derived, never hardcoded
    to one operator: $FREETALON_WORKSPACE when set, else the
    last-resort fallback ~/freetalon-workspace (the operator
    workspace convention, derived from the running user home).
    On seeker7 (user seeker) that fallback resolves to exactly the
    path the old hardcoded default named. Every path derived from
    it is individually overridable in Config.from_env, and
    $FREETALON_WORKSPACE itself is honoured there too.
    """
    env = os.environ if env is None else env
    override = env.get("FREETALON_WORKSPACE")
    if override:
        return Path(override)
    return Path.home() / "freetalon-workspace"


_WORKSPACE = str(_workspace_root())
_STORE_DEFAULT = f"{_WORKSPACE}/pairing-store.json"
# Product defaults: the console source, the switch driver and the
# netplan source are repo source now (fleet machinery migration,
# intake #10), derived from _REPO_ROOT like repo_root below.
_REPO_CONSOLE_SOURCE = str(_REPO_ROOT / "freetalon" / "pairing" / "node_console.py")
_REPO_SWITCH_DRIVER = str(_REPO_ROOT / "freetalon" / "fleet" / "switch_driver.py")
_REPO_NETPLAN_SOURCE = str(
    _REPO_ROOT / "freetalon" / "provisioning" / "assets" / "00-freetalon.yaml"
)

# Action outcomes. Terminal outcomes are never retried; RETRY is the
# only non-terminal one.
DONE = "done"
EXISTS = "exists"          # bundle: file already published
PRESENT = "present"        # nodes.yaml: entry already there
BASELINED = "baselined"    # historical claim, deliberately not acted on
SKIP = "skip"              # guard failure / unusable record (terminal)
DRY_RUN = "dry-run"        # vlan: guards passed, plan logged, untouched
RETRY = "retry"            # transient failure; try again on a later poll
TERMINAL = frozenset({DONE, EXISTS, PRESENT, BASELINED, SKIP, DRY_RUN})

ACTIONS = ("bundle", "nodes_yaml", "vlan")


class PostClaimError(Exception):
    """Base class for post-claim automation errors."""


class StateCorruptError(PostClaimError):
    """The daemon's own state file exists but cannot be read."""


class SwitchError(PostClaimError):
    """A switch session failed at the transport level (transient)."""


# ---------------------------------------------------------------------
# MAC helpers
# ---------------------------------------------------------------------

_MAC_COLON_RE = re.compile(r"(?:[0-9A-Fa-f]{2}:){5}[0-9A-Fa-f]{2}")
_MAC_DOTTED_RE = re.compile(r"(?:[0-9A-Fa-f]{4}\.){2}[0-9A-Fa-f]{4}")
_MAC_HYPHEN_RE = re.compile(r"(?:[0-9A-Fa-f]{2}-){5}[0-9A-Fa-f]{2}")
_MAC_TOKEN_RE = re.compile(
    r"(?:[0-9A-Fa-f]{2}:){5}[0-9A-Fa-f]{2}"
    r"|(?:[0-9A-Fa-f]{4}\.){2}[0-9A-Fa-f]{4}"
    r"|(?:[0-9A-Fa-f]{2}-){5}[0-9A-Fa-f]{2}"
)
_PORT_RE = re.compile(r"\b(0/\d{1,2})\b")


def normalize_mac(value: Any) -> str | None:
    """Any common MAC rendering -> 'aa:bb:cc:dd:ee:ff', else None."""
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not (
        _MAC_COLON_RE.fullmatch(text)
        or _MAC_DOTTED_RE.fullmatch(text)
        or _MAC_HYPHEN_RE.fullmatch(text)
    ):
        return None
    digits = re.sub(r"[^0-9A-Fa-f]", "", text).lower()
    if len(digits) != 12:
        return None
    return ":".join(digits[i : i + 2] for i in range(0, 12, 2))


def fleet_name(mac: Any) -> str | None:
    """A node's fleet name, derived from its MAC: 'freetalon-<last 4 hex>'.

    Mirrors firstboot.sh's fallback naming (the last 4 hex digits of
    the MAC), so the name the daemon records in nodes.yaml is the
    name the node would pick for itself. Accepts any rendering
    normalize_mac accepts; None when the MAC is unusable.
    """
    normalized = normalize_mac(mac)
    if normalized is None:
        return None
    return "freetalon-" + normalized.replace(":", "")[-4:]


# ---------------------------------------------------------------------
# Switch transcript parsing (fw 1.7.1 dialect)
# ---------------------------------------------------------------------


def parse_fdb_ports(transcript: str, mac: str) -> set[str]:
    """Ports on which the forwarding table reports exactly `mac`.

    Guard (a) lives here: a line counts only if a MAC token on that
    line normalizes to the claimed record's MAC -- a near-miss MAC
    on the same port is not a match.
    """
    ports: set[str] = set()
    for line in transcript.splitlines():
        tokens = _MAC_TOKEN_RE.findall(line)
        if not any(normalize_mac(tok) == mac for tok in tokens):
            continue
        port_match = _PORT_RE.search(line)
        if port_match:
            ports.add(port_match.group(1))
    return ports


def parse_vlan_members(transcript: str, vlan_id: int) -> dict[str, str]:
    """`show vlan <id>` table -> {port: Current} ('Include'/'Exclude').

    Returns an empty dict unless the transcript is verifiably the
    table for `vlan_id` (the 'VLAN ID: <n>' header must match), so a
    misaligned session can never be read as another VLAN's truth.
    """
    header = re.search(r"VLAN ID:\s*(\d+)", transcript)
    if header is None or int(header.group(1)) != int(vlan_id):
        return {}
    members: dict[str, str] = {}
    row_re = re.compile(r"^\s*(0/\d{1,2})\s+(Include|Exclude)\b", re.MULTILINE)
    for port, current in row_re.findall(transcript):
        members[port] = current
    return members


def transcript_has_error(transcript: str) -> bool:
    low = transcript.lower()
    return "invalid input" in low or "% error" in low or "error:" in low


# ---------------------------------------------------------------------
# Switch session command shapes (mirror the proven manual cmd files:
# tools/cmds_vlan50_p2.txt, tools/cmds_save.txt, tools/cmds_bounce_p2.txt)
# ---------------------------------------------------------------------


def move_commands(port: str, to_vlan: int) -> list[str]:
    return [
        "enable",
        "configure",
        f"interface {port}",
        f"switchport access vlan {to_vlan}",
        "exit",
        "exit",
        "exit",
        "exit",
    ]


def save_commands(to_vlan: int) -> list[str]:
    # Mirrors cmds_save.txt exactly: the save comes FIRST in its own
    # clean session; a `write memory` bundled after a show command in
    # the same session gets eaten by the pager (learned 2026-11-27).
    return [
        "enable",
        "write memory",
        "y",
        f"show vlan {to_vlan}",
        "exit",
        "exit",
    ]


def bounce_commands(port: str) -> list[str]:
    return [
        "enable",
        "configure",
        f"interface {port}",
        "shutdown",
        "no shutdown",
        "exit",
        "exit",
        "exit",
        "exit",
    ]


FDB_COMMANDS = ("show mac-addr-table", "show bridge address-table")


class DriverSwitchRunner:
    """Runs switch sessions through the proven telnet driver.

    The driver owns credentials (switch.env) and paging; this class
    only writes the command file, invokes it, and reads the output
    file back. Any transport problem raises SwitchError.
    """

    def __init__(
        self,
        host: str,
        driver_path: str | Path,
        workdir: str | Path,
        run_fn: Callable[..., subprocess.CompletedProcess] = subprocess.run,
        timeout: float = 120.0,
    ) -> None:
        self._host = host
        self._driver = str(driver_path)
        self._workdir = Path(workdir)
        self._run = run_fn
        self._timeout = timeout

    def run_session(self, commands: list[str]) -> str:
        self._workdir.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=self._workdir) as tmp:
            cmdfile = Path(tmp) / "cmds.txt"
            outfile = Path(tmp) / "out.txt"
            cmdfile.write_text("\n".join(commands) + "\n", encoding="utf-8")
            try:
                proc = self._run(
                    ["python3", self._driver, self._host, str(outfile), str(cmdfile)],
                    capture_output=True,
                    text=True,
                    timeout=self._timeout,
                )
            except (OSError, subprocess.TimeoutExpired) as exc:
                raise SwitchError(f"switch driver failed to run: {exc}") from exc
            if proc.returncode != 0:
                tail = (proc.stderr or proc.stdout or "").strip().splitlines()
                raise SwitchError(
                    "switch driver exited %d: %s"
                    % (proc.returncode, tail[-1] if tail else "no output")
                )
            if not outfile.exists():
                raise SwitchError("switch driver produced no output file")
            return outfile.read_text(encoding="utf-8", errors="replace")


# ---------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------


def _env_bool(env: dict[str, str], name: str, default: bool) -> bool:
    raw = env.get(name)
    if raw is None:
        return default
    return raw.strip().lower() not in ("0", "false", "no", "off", "")


@dataclass(frozen=True)
class Config:
    store_path: str = _STORE_DEFAULT
    state_path: str = f"{_WORKSPACE}/post-claim/state.json"
    poll_seconds: float = 5.0
    retry_backoff_seconds: float = 30.0
    fdb_max_attempts: int = 20
    fleet_dir: str = f"{_WORKSPACE}/fleet"
    fleet_key: str = f"{_WORKSPACE}/fleet-control-key"
    repo_root: str = str(_REPO_ROOT)
    console_source: str = _REPO_CONSOLE_SOURCE
    netplan_source: str = _REPO_NETPLAN_SOURCE
    staging_root: str = f"{_WORKSPACE}/post-claim/staging"
    nodes_yaml_path: str = f"{_WORKSPACE}/provisioning/http/firstboot/nodes.yaml"
    vlan_dry_run: bool = True
    # No site-specific switch default (mirrors switch_interactive:
    # a switch host is site data, not product data). Empty means
    # unset; main() refuses to start without FREETALON_SWITCH_HOST.
    switch_host: str = ""
    switch_driver: str = _REPO_SWITCH_DRIVER
    switch_workdir: str = f"{_WORKSPACE}/post-claim/switch-runs"
    excluded_ports: frozenset = frozenset({"0/48", "0/49", "0/50", "0/51", "0/52"})
    from_vlan: int = 40
    to_vlan: int = 50

    @classmethod
    def from_env(cls, env: dict[str, str] | None = None) -> "Config":
        env = dict(os.environ if env is None else env)
        excluded = env.get("FREETALON_SWITCH_EXCLUDED_PORTS")
        kwargs: dict[str, Any] = {}
        simple = {
            "FREETALON_PAIRING_STORE_PATH": "store_path",
            "FREETALON_POSTCLAIM_STATE_PATH": "state_path",
            "FREETALON_FLEET_DIR": "fleet_dir",
            "FREETALON_FLEET_KEY_PATH": "fleet_key",
            "FREETALON_REPO_ROOT": "repo_root",
            "FREETALON_CONSOLE_SOURCE": "console_source",
            "FREETALON_NETPLAN_SOURCE": "netplan_source",
            "FREETALON_POSTCLAIM_STAGING": "staging_root",
            "FREETALON_NODES_YAML": "nodes_yaml_path",
            "FREETALON_SWITCH_HOST": "switch_host",
            "FREETALON_SWITCH_DRIVER": "switch_driver",
            "FREETALON_SWITCH_WORKDIR": "switch_workdir",
        }
        for env_name, field_name in simple.items():
            if env.get(env_name):
                kwargs[field_name] = env[env_name]
        if env.get("FREETALON_WORKSPACE"):
            # Derive every operator data path not explicitly set
            # from the workspace root, so one variable relocates
            # the whole data tree; explicit per-path vars above win
            # byte-for-byte.
            ws = str(_workspace_root(env))
            derived = {
                "store_path": f"{ws}/pairing-store.json",
                "state_path": f"{ws}/post-claim/state.json",
                "fleet_dir": f"{ws}/fleet",
                "fleet_key": f"{ws}/fleet-control-key",
                "staging_root": f"{ws}/post-claim/staging",
                "nodes_yaml_path": f"{ws}/provisioning/http/firstboot/nodes.yaml",
                "switch_workdir": f"{ws}/post-claim/switch-runs",
            }
            for field_name, value in derived.items():
                kwargs.setdefault(field_name, value)
        if env.get("FREETALON_POSTCLAIM_POLL_SECONDS"):
            kwargs["poll_seconds"] = float(env["FREETALON_POSTCLAIM_POLL_SECONDS"])
        if env.get("FREETALON_VLAN_FROM"):
            kwargs["from_vlan"] = int(env["FREETALON_VLAN_FROM"])
        if env.get("FREETALON_VLAN_TO"):
            kwargs["to_vlan"] = int(env["FREETALON_VLAN_TO"])
        if excluded:
            kwargs["excluded_ports"] = frozenset(
                p.strip() for p in excluded.split(",") if p.strip()
            )
        kwargs["vlan_dry_run"] = _env_bool(env, "FREETALON_VLAN_DRY_RUN", True)
        return cls(**kwargs)


# ---------------------------------------------------------------------
# nodes.yaml handling
# ---------------------------------------------------------------------


def nodes_yaml_macs(text: str) -> set[str]:
    """MACs already entered in nodes.yaml (normalized).

    Parses with PyYAML when available; falls back to a field scan.
    Either way this is only ever a membership check -- the write
    path below is a plain append in the file's established format.
    """
    macs: set[str] = set()
    try:
        import yaml  # type: ignore

        doc = yaml.safe_load(text)
        if isinstance(doc, dict) and isinstance(doc.get("nodes"), list):
            for entry in doc["nodes"]:
                if isinstance(entry, dict):
                    mac = normalize_mac(entry.get("mac"))
                    if mac:
                        macs.add(mac)
            return macs
    except Exception:
        pass
    for match in re.finditer(r"mac:\s*\"?([0-9A-Fa-f:.\-]{17,})\"?", text):
        mac = normalize_mac(match.group(1))
        if mac:
            macs.add(mac)
    return macs


# ---------------------------------------------------------------------
# The daemon
# ---------------------------------------------------------------------


@dataclass
class ActionResult:
    status: str
    detail: str = ""


class PostClaimDaemon:
    def __init__(
        self,
        config: Config,
        *,
        switch_runner: Any = None,
        command_runner: Callable[..., subprocess.CompletedProcess] = subprocess.run,
        now_fn: Callable[[], float] = time.time,
        today_fn: Callable[[], datetime] = datetime.now,
        log: logging.Logger = logger,
    ) -> None:
        self._cfg = config
        self._switch = switch_runner
        self._run_command = command_runner
        self._now = now_fn
        self._today = today_fn
        self._log = log
        self._state: dict[str, Any] = self._load_state()

    # -- state ------------------------------------------------------

    def _load_state(self) -> dict[str, Any]:
        path = Path(self._cfg.state_path)
        if not path.exists():
            return {"version": 1, "baselined": False, "actions": {}}
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise StateCorruptError(
                f"post-claim state at {path} is unreadable: {exc}"
            ) from exc
        if not isinstance(raw, dict) or not isinstance(raw.get("actions"), dict):
            raise StateCorruptError(
                f"post-claim state at {path} has an unexpected shape"
            )
        raw.setdefault("version", 1)
        raw.setdefault("baselined", False)
        return raw

    def _save_state(self) -> None:
        path = Path(self._cfg.state_path)
        path.parent.mkdir(parents=True, exist_ok=True)
        text = json.dumps(self._state, indent=2, sort_keys=True)
        tmp = path.with_name(path.name + ".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(text)
                fh.flush()
                os.fsync(fh.fileno())
        except BaseException:
            tmp.unlink(missing_ok=True)
            raise
        os.replace(tmp, path)

    # -- store ------------------------------------------------------

    def _claimed_records(self) -> list[dict[str, Any]]:
        path = Path(self._cfg.store_path)
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return []
        except (OSError, ValueError) as exc:
            # The pairing service writes atomically; a torn read is
            # transient. Skip this poll rather than guessing.
            self._log.warning("pairing store unreadable this poll: %s", exc)
            return []
        records = raw.get("records") if isinstance(raw, dict) else None
        if not isinstance(records, dict):
            self._log.warning("pairing store has an unexpected shape; skipping poll")
            return []
        claimed = [
            rec
            for rec in records.values()
            if isinstance(rec, dict) and rec.get("status") == "claimed"
        ]
        claimed.sort(key=lambda rec: float(rec.get("claimed_at") or 0.0))
        return claimed

    # -- per-action bookkeeping --------------------------------------

    def _action_state(self, record: dict[str, Any]) -> dict[str, Any]:
        code = record["code"]
        claim_id = float(record.get("claimed_at") or 0.0)
        entry = self._state["actions"].get(code)
        if entry is None or float(entry.get("claim_id") or 0.0) != claim_id:
            entry = {"claim_id": claim_id, "actions": {}}
            self._state["actions"][code] = entry
        return entry

    def _due(self, entry: dict[str, Any], action: str) -> dict[str, Any] | None:
        """The action's state if it should run now, else None."""
        state = entry["actions"].get(action)
        if state is None:
            return {"status": "pending", "attempts": 0, "last_attempt": 0.0}
        if state.get("status") in TERMINAL:
            return None
        if self._now() - float(state.get("last_attempt") or 0.0) < (
            self._cfg.retry_backoff_seconds
        ):
            return None
        return state

    def _record_result(
        self, entry: dict[str, Any], action: str, result: ActionResult, state: dict
    ) -> None:
        state["status"] = result.status
        state["detail"] = result.detail
        state["attempts"] = int(state.get("attempts") or 0) + 1
        state["last_attempt"] = self._now()
        entry["actions"][action] = state

    # -- the three actions -------------------------------------------

    def action_bundle(self, record: dict[str, Any]) -> ActionResult:
        cfg = self._cfg
        machine_id = record.get("machine_id")
        mac = normalize_mac(record.get("mac"))
        if not machine_id:
            return ActionResult(SKIP, "record has no machine_id")
        if not mac:
            return ActionResult(SKIP, "record has no usable MAC for node-mac")
        dest = Path(cfg.fleet_dir) / "bundles" / f"{machine_id}.json"
        if dest.exists():
            return ActionResult(EXISTS, f"bundle already published: {dest.name}")
        stage = Path(cfg.staging_root) / machine_id
        try:
            stage.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(cfg.console_source, stage / "node_console.py")
            shutil.copyfile(cfg.netplan_source, stage / "00-freetalon.yaml")
            (stage / "node-mac").write_text(mac + "\n", encoding="utf-8")
        except OSError as exc:
            return ActionResult(RETRY, f"payload staging failed: {exc}")
        version = self._today().strftime("%Y.%m.%d") + "-1"
        # --file specs are NAME=TARGET=SOURCE (see updates.py _publish).
        argv = [
            sys.executable,
            "-m",
            "freetalon.pairing.updates",
            "publish",
            "--fleet-dir",
            cfg.fleet_dir,
            "--key",
            cfg.fleet_key,
            "--machine-id",
            str(machine_id),
            "--version",
            version,
            "--reboot",
            "--notes",
            f"First bundle: auto-published at claim {record.get('code')}",
            "--file",
            f"node_console.py=/usr/local/lib/freetalon/node_console.py={stage}/node_console.py",
            "--file",
            f"00-freetalon.yaml=/etc/netplan/00-freetalon.yaml={stage}/00-freetalon.yaml",
            "--file",
            f"node-mac=/etc/freetalon/node-mac={stage}/node-mac",
        ]
        try:
            proc = self._run_command(
                argv, cwd=cfg.repo_root, capture_output=True, text=True, timeout=120
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            return ActionResult(RETRY, f"publish CLI failed to run: {exc}")
        if proc.returncode == 0 and dest.exists():
            line = (proc.stdout or "").strip().splitlines()
            return ActionResult(
                DONE, line[-1] if line else f"published {version} for {machine_id}"
            )
        tail = ((proc.stderr or "") + (proc.stdout or "")).strip().splitlines()
        return ActionResult(
            RETRY,
            "publish CLI exited %d: %s"
            % (proc.returncode, tail[-1] if tail else "no output"),
        )

    def action_nodes_yaml(self, record: dict[str, Any]) -> ActionResult:
        mac = normalize_mac(record.get("mac"))
        hostname = record.get("hostname")
        if not mac:
            return ActionResult(SKIP, "record has no usable MAC")
        if not hostname:
            return ActionResult(SKIP, "record has no hostname")
        path = Path(self._cfg.nodes_yaml_path)
        try:
            text = path.read_text(encoding="utf-8")
        except OSError as exc:
            return ActionResult(RETRY, f"nodes.yaml unreadable: {exc}")
        if mac in nodes_yaml_macs(text):
            return ActionResult(PRESENT, f"{mac} already in nodes.yaml")
        # The recorded name comes from the MAC, not the claim (see the
        # module docstring). The claim hostname is not written to the
        # file -- the nodes.yaml schema is mac/name/mode, parsed by
        # firstboot.sh, and has no field for it -- but it is carried
        # in the result detail below, so it lands in the daemon state
        # and journal rather than being silently dropped.
        name = fleet_name(mac)
        entry = f'  - mac: "{mac}"\n    name: {name}\n    mode: compute\n'
        try:
            with path.open("a", encoding="utf-8") as fh:
                if text and not text.endswith("\n"):
                    fh.write("\n")
                fh.write(entry)
        except OSError as exc:
            return ActionResult(RETRY, f"nodes.yaml append failed: {exc}")
        try:
            after = path.read_text(encoding="utf-8")
        except OSError as exc:
            return ActionResult(RETRY, f"nodes.yaml re-read failed: {exc}")
        if mac not in nodes_yaml_macs(after):
            return ActionResult(RETRY, "nodes.yaml append did not take")
        return ActionResult(
            DONE,
            f"entered {mac} as {name} (compute; claim hostname: {hostname})",
        )

    def _lookup_ports(self, mac: str) -> set[str]:
        """Read-only forwarding-table lookup, with a fallback command."""
        assert self._switch is not None
        last_error: Exception | None = None
        for command in FDB_COMMANDS:
            try:
                transcript = self._switch.run_session(["enable", command, "exit"])
            except SwitchError as exc:
                last_error = exc
                continue
            ports = parse_fdb_ports(transcript, mac)
            if ports or not transcript_has_error(transcript):
                return ports
            last_error = SwitchError(f"{command}: switch reported an error")
        raise SwitchError(f"forwarding-table lookup failed: {last_error}")

    def action_vlan(self, record: dict[str, Any], state: dict) -> ActionResult:
        cfg = self._cfg
        mac = normalize_mac(record.get("mac"))
        if not mac:
            return ActionResult(SKIP, "record has no usable MAC")
        if self._switch is None:
            return ActionResult(RETRY, "no switch runner configured")
        try:
            ports = self._lookup_ports(mac)
        except SwitchError as exc:
            return ActionResult(RETRY, str(exc))
        # Guard (b): exactly one port may report the MAC.
        if not ports:
            attempts = int(state.get("attempts") or 0) + 1
            if attempts >= cfg.fdb_max_attempts:
                return ActionResult(
                    SKIP,
                    f"MAC {mac} absent from the forwarding table after "
                    f"{attempts} attempts; move the port by hand",
                )
            return ActionResult(
                RETRY, f"MAC {mac} not in the forwarding table yet"
            )
        if len(ports) > 1:
            return ActionResult(
                SKIP,
                f"MAC {mac} reported on multiple ports {sorted(ports)}; "
                "refusing to guess",
            )
        port = next(iter(ports))
        # Guard (d): never touch an excluded port.
        if port in cfg.excluded_ports:
            return ActionResult(SKIP, f"port {port} is on the exclusion list")
        # Guard (c): the port must currently sit on the provisioning VLAN.
        try:
            members_from = parse_vlan_members(
                self._switch.run_session(["enable", f"show vlan {cfg.from_vlan}", "exit"]),
                cfg.from_vlan,
            )
            members_to = parse_vlan_members(
                self._switch.run_session(["enable", f"show vlan {cfg.to_vlan}", "exit"]),
                cfg.to_vlan,
            )
        except SwitchError as exc:
            return ActionResult(RETRY, str(exc))
        if members_from.get(port) != "Include" or members_to.get(port) == "Include":
            return ActionResult(
                SKIP,
                f"port {port} is not currently an access member of VLAN "
                f"{cfg.from_vlan} (from={members_from.get(port)}, "
                f"to={members_to.get(port)})",
            )
        # All guards pass (guard (a) is enforced inside parse_fdb_ports:
        # only lines whose MAC token normalizes to the record MAC count).
        if cfg.vlan_dry_run:
            plan = (
                f"DRY-RUN: would move {port} (MAC {mac}) VLAN "
                f"{cfg.from_vlan} -> {cfg.to_vlan}; sessions: "
                f"move={move_commands(port, cfg.to_vlan)}; "
                f"save={save_commands(cfg.to_vlan)}; "
                f"bounce={bounce_commands(port)}"
            )
            return ActionResult(DRY_RUN, plan)
        try:
            self._switch.run_session(move_commands(port, cfg.to_vlan))
            verify = parse_vlan_members(
                self._switch.run_session(["enable", f"show vlan {cfg.to_vlan}", "exit"]),
                cfg.to_vlan,
            )
            if verify.get(port) != "Include":
                return ActionResult(
                    RETRY,
                    f"move of {port} did not take (not in VLAN {cfg.to_vlan} "
                    "afterwards); config NOT saved",
                )
            self._switch.run_session(save_commands(cfg.to_vlan))
            self._switch.run_session(bounce_commands(port))
        except SwitchError as exc:
            return ActionResult(RETRY, str(exc))
        return ActionResult(
            DONE, f"moved {port} (MAC {mac}) to VLAN {cfg.to_vlan}, saved, bounced"
        )

    # -- main loop -----------------------------------------------------

    def poll_once(self) -> None:
        records = self._claimed_records()
        if not self._state.get("baselined"):
            for record in records:
                entry = self._action_state(record)
                for action in ACTIONS:
                    entry["actions"][action] = {
                        "status": BASELINED,
                        "detail": "historical claim at daemon first start",
                        "attempts": 0,
                        "last_attempt": self._now(),
                    }
                self._log.info(
                    "baselined historical claim %s (%s, %s)",
                    record.get("code"),
                    record.get("hostname"),
                    record.get("mac"),
                )
            self._state["baselined"] = True
            self._save_state()
            return
        changed = False
        for record in records:
            entry = self._action_state(record)
            for action in ACTIONS:
                state = self._due(entry, action)
                if state is None:
                    continue
                handler = {
                    "bundle": lambda: self.action_bundle(record),
                    "nodes_yaml": lambda: self.action_nodes_yaml(record),
                    "vlan": lambda: self.action_vlan(record, state),
                }[action]
                try:
                    result = handler()
                except Exception as exc:  # fire-and-log: never propagate
                    result = ActionResult(RETRY, f"unexpected error: {exc!r}")
                self._record_result(entry, action, result, state)
                changed = True
                log = self._log.info if result.status != RETRY else self._log.warning
                log(
                    "claim %s action %s -> %s: %s",
                    record.get("code"),
                    action,
                    result.status,
                    result.detail,
                )
        if changed:
            self._save_state()

    def run_forever(self) -> None:
        self._log.info(
            "post-claim daemon up: store=%s poll=%.1fs vlan_dry_run=%s",
            self._cfg.store_path,
            self._cfg.poll_seconds,
            self._cfg.vlan_dry_run,
        )
        while True:
            try:
                self.poll_once()
            except StateCorruptError:
                raise
            except Exception as exc:  # the loop itself must not die
                self._log.exception("poll failed: %s", exc)
            time.sleep(self._cfg.poll_seconds)


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    cfg = Config.from_env()
    if not cfg.switch_host:
        logger.error(
            "fatal: FREETALON_SWITCH_HOST is not set; "
            "there is no site-specific switch default"
        )
        return 2
    runner = DriverSwitchRunner(cfg.switch_host, cfg.switch_driver, cfg.switch_workdir)
    daemon = PostClaimDaemon(cfg, switch_runner=runner)
    try:
        daemon.run_forever()
    except StateCorruptError as exc:
        logger.error("fatal: %s", exc)
        return 1
    except KeyboardInterrupt:
        return 0
    return 0


if __name__ == "__main__":
    sys.exit(main())
