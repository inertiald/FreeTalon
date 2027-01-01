"""Install pathway: the user-facing front door for FreeTalon installs.

Slice 1 (docs/install-pathway-design.md): the QR bootstrap for the
mobile dashboard module — one-time tokens and device credentials
(`tokens`), a dependency-free QR encoder (`qr`), and the LAN module
server (`server`). The desktop bootstraps live at the repo root
(`install.sh`, `install.ps1`) and delegate to `installer.py`.

Slice 2: the dashboard Install panel (`panel`) — target selector flows
("Is this the computer you would like to install FreeTalon on?"), per-OS
media preparation commands, claimed mobile device list/revoke helpers,
and the bounded-TTL provisioning window controller.
"""

from .panel import (
    DEFAULT_PROVISIONING_TTL_S,
    HOST_OS_LINUX,
    HOST_OS_MACOS,
    HOST_OS_WINDOWS,
    INSTALL_QUESTION,
    TARGET_ANOTHER_COMPUTER,
    TARGET_KEEP_OS,
    TARGET_LABELS,
    TARGET_PARTITION,
    TARGET_WHOLE_DISK,
    VALID_HOST_OSES,
    VALID_MODES,
    VALID_TARGETS,
    InstallPanelError,
    InstallPlanView,
    InstallStep,
    ProvisioningWindowController,
    ProvisioningWindowStatus,
    build_install_plan,
    detect_host_os,
    list_claimed_devices,
    normalize_mac,
    revoke_claimed_device,
)
from .tokens import (
    DEFAULT_TTL_SECONDS,
    STATUS_CLAIMED,
    STATUS_EXPIRED,
    STATUS_PENDING,
    STATUS_UNKNOWN,
    MobileTokenError,
    MobileTokenStore,
    StoreCorruptError,
    TokenAlreadyClaimed,
    TokenExpired,
    TokenNotFound,
    default_store_path,
)

__all__ = [
    "DEFAULT_PROVISIONING_TTL_S",
    "DEFAULT_TTL_SECONDS",
    "HOST_OS_LINUX",
    "HOST_OS_MACOS",
    "HOST_OS_WINDOWS",
    "INSTALL_QUESTION",
    "STATUS_CLAIMED",
    "STATUS_EXPIRED",
    "STATUS_PENDING",
    "STATUS_UNKNOWN",
    "TARGET_ANOTHER_COMPUTER",
    "TARGET_KEEP_OS",
    "TARGET_LABELS",
    "TARGET_PARTITION",
    "TARGET_WHOLE_DISK",
    "VALID_HOST_OSES",
    "VALID_MODES",
    "VALID_TARGETS",
    "InstallPanelError",
    "InstallPlanView",
    "InstallStep",
    "MobileTokenError",
    "MobileTokenStore",
    "ProvisioningWindowController",
    "ProvisioningWindowStatus",
    "StoreCorruptError",
    "TokenAlreadyClaimed",
    "TokenExpired",
    "TokenNotFound",
    "build_install_plan",
    "default_store_path",
    "detect_host_os",
    "list_claimed_devices",
    "normalize_mac",
    "revoke_claimed_device",
]
