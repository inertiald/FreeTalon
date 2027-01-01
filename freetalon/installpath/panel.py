"""Install pathway Slice 2: dashboard Install panel flows, device management,
and provisioning-window lifecycle controller.

Design reference: docs/install-pathway-design.md (§1, §3, §4, §6, §8, §9).
Pure Python standard library — adds zero external dependencies so the
approved-dependency baseline stays untouched.
"""

from __future__ import annotations

import re
import secrets
import sys
import threading
import time
from dataclasses import dataclass
from typing import Any, Callable

from .tokens import MobileTokenStore

INSTALL_QUESTION = "Is this the computer you would like to install FreeTalon on?"

TARGET_KEEP_OS = "this_keep_os"
TARGET_WHOLE_DISK = "this_whole_disk"
TARGET_PARTITION = "this_partition"
TARGET_ANOTHER_COMPUTER = "another_computer"

TARGET_LABELS: dict[str, str] = {
    TARGET_KEEP_OS: "Just run it here (keep current OS)",
    TARGET_WHOLE_DISK: "This computer — whole disk (FreeTalon OS)",
    TARGET_PARTITION: "This computer — a partition (dual-boot)",
    TARGET_ANOTHER_COMPUTER: "Another computer (fleet node)",
}

VALID_TARGETS: tuple[str, ...] = (
    TARGET_KEEP_OS,
    TARGET_WHOLE_DISK,
    TARGET_PARTITION,
    TARGET_ANOTHER_COMPUTER,
)

HOST_OS_LINUX = "linux"
HOST_OS_MACOS = "macos"
HOST_OS_WINDOWS = "windows"

VALID_HOST_OSES: tuple[str, ...] = (
    HOST_OS_LINUX,
    HOST_OS_MACOS,
    HOST_OS_WINDOWS,
)

VALID_MODES: tuple[str, ...] = ("desktop", "compute")

DEFAULT_ISO_URL = (
    "https://releases.ubuntu.com/24.04/ubuntu-24.04.2-live-server-amd64.iso"
)
DEFAULT_SHA256_PLACEHOLDER = "<RECORDED_RELEASE_SHA256>"
DEFAULT_PAIRING_PORT = 8443
DEFAULT_PAYLOAD_PORT = 8080
DEFAULT_PROVISIONING_TTL_S = 1800

_MAC_RE = re.compile(r"^[0-9a-f]{2}(?::[0-9a-f]{2}){5}$")
_CONFIRM_TWICE_WARNING = (
    "Confirm the target USB device TWICE by size and model before writing. "
    "FreeTalon never scripts the destructive disk write automatically."
)
_BCD_REJECTION_NOTE = (
    "Unsigned BCD / grub4dos ISO chainloading is rejected by design: it "
    "collides with UEFI Secure Boot (kept ON), breaks on OS updates, and "
    "places an unauthenticated image in the boot chain."
)


class InstallPanelError(ValueError):
    """Raised when an install panel request carries invalid parameters."""


@dataclass(frozen=True)
class InstallStep:
    """One human-executed step in an install or media-preparation flow."""

    title: str
    command: str | None
    note: str
    destructive_confirm: bool = False


@dataclass(frozen=True)
class InstallPlanView:
    """Structured install guidance rendered by the dashboard Install panel."""

    question: str
    target: str
    target_label: str
    host_os: str
    summary: str
    steps: tuple[InstallStep, ...]
    warnings: tuple[str, ...]
    rejected_alternatives: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "question": self.question,
            "target": self.target,
            "target_label": self.target_label,
            "host_os": self.host_os,
            "summary": self.summary,
            "steps": [
                {
                    "title": s.title,
                    "command": s.command,
                    "note": s.note,
                    "destructive_confirm": s.destructive_confirm,
                }
                for s in self.steps
            ],
            "warnings": list(self.warnings),
            "rejected_alternatives": list(self.rejected_alternatives),
        }


@dataclass(frozen=True)
class ProvisioningWindowStatus:
    """Public snapshot of the dashboard-hosted provisioning window."""

    active: bool
    started_at: float | None
    expires_at: float | None
    remaining_seconds: float
    pairing_port: int
    payload_port: int
    seed_key_prefix: str | None
    expected_macs: tuple[str, ...]
    mode: str
    handle_id: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "active": self.active,
            "started_at": self.started_at,
            "expires_at": self.expires_at,
            "remaining_seconds": self.remaining_seconds,
            "pairing_port": self.pairing_port,
            "payload_port": self.payload_port,
            "seed_key_prefix": self.seed_key_prefix,
            "expected_macs": list(self.expected_macs),
            "mode": self.mode,
            "handle_id": self.handle_id,
        }


def detect_host_os(platform_name: str | None = None) -> str:
    """Normalize sys.platform into 'linux', 'macos', or 'windows'."""
    raw = (platform_name if platform_name is not None else sys.platform).lower()
    if raw.startswith("darwin") or raw == "macos":
        return HOST_OS_MACOS
    if raw.startswith("win") or raw in {"cygwin", "msys"}:
        return HOST_OS_WINDOWS
    return HOST_OS_LINUX


def normalize_mac(mac: str) -> str:
    """Validate and normalize a MAC address to lowercase colon-hex."""
    cleaned = mac.strip().lower().replace("-", ":")
    if not _MAC_RE.match(cleaned):
        raise InstallPanelError(
            f"invalid MAC address {mac!r}: expected six colon-separated hex octets"
        )
    return cleaned


def _iso_filename(iso_url: str) -> str:
    tail = iso_url.rstrip("/").rsplit("/", 1)[-1]
    return tail or "freetalon-installer.iso"


def _media_prep_steps(
    host_os: str,
    *,
    iso_url: str,
    sha256: str,
    seed_key: str | None = None,
) -> list[InstallStep]:
    """Per-OS fetch -> verify SHA-256 -> identify/confirm -> write -> eject."""
    iso_name = _iso_filename(iso_url)
    steps: list[InstallStep] = []

    if host_os == HOST_OS_WINDOWS:
        steps.extend(
            [
                InstallStep(
                    title="1. Download the verified OS image",
                    command=(
                        f"Invoke-WebRequest -Uri '{iso_url}' -OutFile '{iso_name}'"
                    ),
                    note="Run in PowerShell on this host.",
                ),
                InstallStep(
                    title="2. Verify SHA-256 checksum",
                    command=(
                        f"(Get-FileHash -Algorithm SHA256 '{iso_name}').Hash -eq "
                        f"'{sha256}'"
                    ),
                    note=(
                        "Must print True. Stop immediately if the hash does not "
                        "match the recorded release hash."
                    ),
                ),
                InstallStep(
                    title="3. Write USB media with Rufus or balenaEtcher",
                    command=None,
                    note=(
                        "Open Rufus (Partition scheme: GPT, Target system: UEFI, "
                        "Secure Boot ON) or balenaEtcher. Select your USB stick "
                        "by exact size and model, confirm it twice, write, then "
                        "safely eject."
                    ),
                    destructive_confirm=True,
                ),
            ]
        )
    elif host_os == HOST_OS_MACOS:
        steps.extend(
            [
                InstallStep(
                    title="1. Download the verified OS image",
                    command=f"curl -fsSLO '{iso_url}'",
                    note="Run in Terminal on this Mac.",
                ),
                InstallStep(
                    title="2. Verify SHA-256 checksum",
                    command=f"echo '{sha256}  {iso_name}' | shasum -a 256 -c -",
                    note="Must print OK. Stop immediately on checksum mismatch.",
                ),
                InstallStep(
                    title="3. Identify and unmount the USB stick",
                    command="diskutil list && diskutil unmountDisk /dev/diskN",
                    note=(
                        "Replace /dev/diskN with your external USB stick "
                        "(check size and EXTERNAL tag; never pick internal disk0)."
                    ),
                ),
                InstallStep(
                    title="4. Write USB media and eject (confirm device twice)",
                    command=(
                        f"sudo dd if='{iso_name}' of=/dev/rdiskN bs=4m "
                        "status=progress && diskutil eject /dev/diskN"
                    ),
                    note=(
                        "Double-check /dev/rdiskN before pressing Enter, or use "
                        "balenaEtcher GUI if you prefer."
                    ),
                    destructive_confirm=True,
                ),
            ]
        )
    else:  # linux
        steps.extend(
            [
                InstallStep(
                    title="1. Download the verified OS image",
                    command=f"curl -fsSLO '{iso_url}'",
                    note="Run in a shell on this Linux host.",
                ),
                InstallStep(
                    title="2. Verify SHA-256 checksum",
                    command=f"echo '{sha256}  {iso_name}' | sha256sum -c -",
                    note="Must print OK. Stop immediately on checksum mismatch.",
                ),
                InstallStep(
                    title="3. Identify the USB stick",
                    command="lsblk -o NAME,SIZE,MODEL,TRAN",
                    note=(
                        "Locate the removable USB block device (e.g. /dev/sdX) "
                        "by exact size and model."
                    ),
                ),
                InstallStep(
                    title="4. Write USB media and eject (confirm device twice)",
                    command=(
                        f"sudo dd if='{iso_name}' of=/dev/sdX bs=4M "
                        "status=progress conv=fsync && sync && sudo eject /dev/sdX"
                    ),
                    note=(
                        "Replace /dev/sdX with the confirmed USB whole-disk device "
                        "(not a partition like /dev/sdX1)."
                    ),
                    destructive_confirm=True,
                ),
            ]
        )

    if seed_key:
        steps.append(
            InstallStep(
                title="5. Attach per-stick seed-gate key",
                command=None,
                note=(
                    f"Configure the stick's seed path segment as '{seed_key}' "
                    "(per-stick k-<KEY> + expected-node MAC registry; no secrets "
                    "in the boot chain)."
                ),
            )
        )

    return steps


def _shrink_step(host_os: str) -> InstallStep:
    """OS-native partition shrink guidance for dual-boot installs (§3, §6)."""
    if host_os == HOST_OS_WINDOWS:
        return InstallStep(
            title="0. Shrink existing Windows partition first",
            command="diskmgmt.msc",
            note=(
                "Open Disk Management (diskmgmt.msc), right-click your main NTFS "
                "volume -> Shrink Volume, and leave at least 40 GB of unallocated "
                "space. Leave Secure Boot ON."
            ),
            destructive_confirm=True,
        )
    if host_os == HOST_OS_MACOS:
        return InstallStep(
            title="0. Shrink existing macOS container first",
            command="open -a 'Disk Utility'",
            note=(
                "Open Disk Utility -> Partition, shrink the APFS container to "
                "leave at least 40 GB of free space for the FreeTalon partition."
            ),
            destructive_confirm=True,
        )
    return InstallStep(
        title="0. Shrink existing Linux partition first",
        command="sudo gparted",
        note=(
            "Use GParted (from a live session if shrinking the root volume) to "
            "leave at least 40 GB of unallocated space."
        ),
        destructive_confirm=True,
    )


def build_install_plan(
    target: str,
    host_os: str | None = None,
    *,
    iso_url: str = DEFAULT_ISO_URL,
    sha256: str = DEFAULT_SHA256_PLACEHOLDER,
    seed_key: str | None = None,
    expected_mac: str | None = None,
    mode: str = "desktop",
) -> InstallPlanView:
    """Build the Install panel step-by-step plan for *target* and *host_os*."""
    if target not in TARGET_LABELS:
        raise InstallPanelError(
            f"unknown install target {target!r}; expected one of {VALID_TARGETS}"
        )
    resolved_os = detect_host_os(host_os) if host_os is None else host_os.lower()
    if resolved_os not in VALID_HOST_OSES:
        raise InstallPanelError(
            f"unknown host_os {resolved_os!r}; expected one of {VALID_HOST_OSES}"
        )
    if mode not in VALID_MODES:
        raise InstallPanelError(
            f"unknown mode {mode!r}; expected one of {VALID_MODES}"
        )
    norm_mac = normalize_mac(expected_mac) if expected_mac else None

    if target == TARGET_KEEP_OS:
        steps = (
            InstallStep(
                title="1. Already installed on this computer",
                command=None,
                note=(
                    "FreeTalon is already running locally on this machine "
                    "(desktop orchestrator role, localhost-only dashboard). "
                    "On Windows this rides WSL2; on Linux/macOS it runs natively."
                ),
            ),
            InstallStep(
                title="2. Pair your phone on the same WiFi (optional)",
                command="python3 -m freetalon.installpath",
                note=(
                    "Scan the Mobile Module QR card above from a phone on the "
                    "same local network/WiFi. No app store or cloud relay."
                ),
            ),
        )
        return InstallPlanView(
            question=INSTALL_QUESTION,
            target=target,
            target_label=TARGET_LABELS[target],
            host_os=resolved_os,
            summary="Recommended default: keep your current OS and run FreeTalon here.",
            steps=steps,
            warnings=(),
        )

    if target == TARGET_WHOLE_DISK:
        steps = tuple(
            _media_prep_steps(resolved_os, iso_url=iso_url, sha256=sha256)
            + [
                InstallStep(
                    title="5. Boot the USB stick on this computer",
                    command=None,
                    note=(
                        f"Reboot, select the USB stick in UEFI boot menu (mode: "
                        f"{mode}), and let the unattended autoinstall complete."
                    ),
                    destructive_confirm=True,
                ),
            ]
        )
        return InstallPlanView(
            question=INSTALL_QUESTION,
            target=target,
            target_label=TARGET_LABELS[target],
            host_os=resolved_os,
            summary=(
                "Dedicated FreeTalon OS install on the whole disk via verified "
                "USB media (no secrets in the boot chain)."
            ),
            steps=steps,
            warnings=(
                _CONFIRM_TWICE_WARNING,
                "Whole-disk install erases all existing data on the target internal disk.",
            ),
        )

    if target == TARGET_PARTITION:
        steps = tuple(
            [_shrink_step(resolved_os)]
            + _media_prep_steps(resolved_os, iso_url=iso_url, sha256=sha256)
            + [
                InstallStep(
                    title="5. Boot the USB stick and target the free partition",
                    command=None,
                    note=(
                        f"Reboot into the USB stick (UEFI, Secure Boot ON, mode: "
                        f"{mode}) and install into the unallocated space you created."
                    ),
                    destructive_confirm=True,
                ),
            ]
        )
        return InstallPlanView(
            question=INSTALL_QUESTION,
            target=target,
            target_label=TARGET_LABELS[target],
            host_os=resolved_os,
            summary=(
                "Dual-boot install into a shrunk partition using OS-native "
                "partition tools plus verified USB media."
            ),
            steps=steps,
            warnings=(_CONFIRM_TWICE_WARNING,),
            rejected_alternatives=(_BCD_REJECTION_NOTE,),
        )

    # TARGET_ANOTHER_COMPUTER
    effective_seed_key = seed_key or "k-<MINTED_ON_WINDOW_START>"
    mac_note = (
        f"Expected node MAC registered: {norm_mac}."
        if norm_mac
        else "Register the target node's MAC address in the expected-node registry."
    )
    node_steps = (
        InstallStep(
            title="1. Open a bounded provisioning window from this dashboard",
            command=None,
            note=(
                f"Click 'Start Provisioning Window' (mode: {mode}). This hosts "
                f"the pairing server + autoinstall/firstboot payloads + seed gate "
                f"({effective_seed_key}) on the provisioning LAN. {mac_note}"
            ),
        ),
        *_media_prep_steps(
            resolved_os,
            iso_url=iso_url,
            sha256=sha256,
            seed_key=effective_seed_key,
        ),
        InstallStep(
            title="6. Netboot (iPXE) or boot the seed-gated stick on the target",
            command=None,
            note=(
                "The target screen displays a one-time pairing code. Confirm "
                "the code on this dashboard so the node joins the fleet over "
                "the encrypted channel."
            ),
        ),
    )
    return InstallPlanView(
        question=INSTALL_QUESTION,
        target=target,
        target_label=TARGET_LABELS[target],
        host_os=resolved_os,
        summary=(
            "Provision another machine as a FreeTalon fleet node using the "
            "existing iPXE/autoinstall + seed-gate + pairing join stack."
        ),
        steps=node_steps,
        warnings=(
            _CONFIRM_TWICE_WARNING,
            "Desktop dashboard remains localhost-only; only the bounded provisioning window listens on the LAN.",
        ),
    )


# ---------------------------------------------------------------------------
# Claimed mobile device list & revoke facade (Slice 2 UI -> Slice 1 store)
# ---------------------------------------------------------------------------


def list_claimed_devices(store: MobileTokenStore) -> list[dict[str, Any]]:
    """Return live (non-revoked) mobile devices from *store*."""
    return store.list_devices()


def revoke_claimed_device(store: MobileTokenStore, device_id: str) -> bool:
    """Revoke a claimed mobile device by its 12-char public id."""
    cleaned = (device_id or "").strip()
    if not cleaned:
        return False
    return store.revoke(cleaned)


# ---------------------------------------------------------------------------
# Provisioning window lifecycle controller (Slice 2)
# ---------------------------------------------------------------------------


class ProvisioningWindowController:
    """Start/stop controller for a bounded-TTL node provisioning window.

    Coordinates the pairing server, autoinstall/firstboot payload server,
    and per-window seed-gate key (`k-<KEY>`) under one start/stop surface.
    External process/server launchers are injected via *start_fn* and
    *stop_fn* so unit tests stay hermetic and the dashboard never blocks.
    """

    def __init__(
        self,
        *,
        pairing_port: int = DEFAULT_PAIRING_PORT,
        payload_port: int = DEFAULT_PAYLOAD_PORT,
        now_fn: Callable[[], float] = time.time,
        start_fn: Callable[[dict[str, Any]], Any] | None = None,
        stop_fn: Callable[[Any], None] | None = None,
    ) -> None:
        self._pairing_port = pairing_port
        self._payload_port = payload_port
        self._now = now_fn
        self._start_fn = start_fn
        self._stop_fn = stop_fn
        self._lock = threading.Lock()
        self._active = False
        self._started_at: float | None = None
        self._expires_at: float | None = None
        self._seed_key_prefix: str | None = None
        self._expected_macs: tuple[str, ...] = ()
        self._mode: str = "compute"
        self._handle: Any = None
        self._handle_id: str | None = None

    def _expire_if_needed(self) -> None:
        """Lazily tear down an expired window (caller holds self._lock)."""
        if self._active and self._expires_at is not None and self._now() >= self._expires_at:
            self._teardown_locked()

    def _teardown_locked(self) -> None:
        handle = self._handle
        self._active = False
        self._started_at = None
        self._expires_at = None
        self._seed_key_prefix = None
        self._expected_macs = ()
        self._handle = None
        self._handle_id = None
        if handle is not None and self._stop_fn is not None:
            self._stop_fn(handle)

    def start(
        self,
        *,
        mode: str = "compute",
        expected_macs: list[str] | tuple[str, ...] = (),
        ttl_seconds: int = DEFAULT_PROVISIONING_TTL_S,
    ) -> tuple[ProvisioningWindowStatus, str]:
        """Open a provisioning window; returns ``(status, seed_key)``.

        The full ``seed_key`` (``k-<16-byte-hex>``) is returned once to the
        caller; status snapshots retain only a short prefix so secrets are
        never echoed into logs.
        """
        if mode not in VALID_MODES:
            raise InstallPanelError(
                f"invalid mode {mode!r}; expected one of {VALID_MODES}"
            )
        if ttl_seconds <= 0:
            raise InstallPanelError("ttl_seconds must be positive")
        norm_macs = tuple(normalize_mac(m) for m in expected_macs if m and m.strip())

        with self._lock:
            self._expire_if_needed()
            if self._active:
                self._teardown_locked()
            now = self._now()
            seed_key = f"k-{secrets.token_hex(16)}"
            config = {
                "mode": mode,
                "expected_macs": list(norm_macs),
                "seed_key": seed_key,
                "pairing_port": self._pairing_port,
                "payload_port": self._payload_port,
                "expires_at": now + ttl_seconds,
            }
            handle = self._start_fn(config) if self._start_fn is not None else None
            self._active = True
            self._started_at = now
            self._expires_at = now + ttl_seconds
            self._seed_key_prefix = seed_key[:10]
            self._expected_macs = norm_macs
            self._mode = mode
            self._handle = handle
            self._handle_id = str(handle) if handle is not None else f"win-{secrets.token_hex(4)}"
            return self._snapshot_locked(), seed_key

    def stop(self) -> ProvisioningWindowStatus:
        """Close the active provisioning window (idempotent)."""
        with self._lock:
            self._teardown_locked()
            return self._snapshot_locked()

    def status(self) -> ProvisioningWindowStatus:
        """Return the current provisioning window snapshot (with lazy expiry)."""
        with self._lock:
            self._expire_if_needed()
            return self._snapshot_locked()

    def _snapshot_locked(self) -> ProvisioningWindowStatus:
        remaining = 0.0
        if self._active and self._expires_at is not None:
            remaining = max(0.0, self._expires_at - self._now())
        return ProvisioningWindowStatus(
            active=self._active,
            started_at=self._started_at,
            expires_at=self._expires_at,
            remaining_seconds=remaining,
            pairing_port=self._pairing_port,
            payload_port=self._payload_port,
            seed_key_prefix=self._seed_key_prefix,
            expected_macs=self._expected_macs,
            mode=self._mode,
            handle_id=self._handle_id,
        )
