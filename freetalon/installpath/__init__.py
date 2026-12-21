"""Install pathway: the user-facing front door for FreeTalon installs.

Slice 1 (docs/install-pathway-design.md): the QR bootstrap for the
mobile dashboard module — one-time tokens and device credentials
(`tokens`), a dependency-free QR encoder (`qr`), and the LAN module
server (`server`). The desktop bootstraps live at the repo root
(`install.sh`, `install.ps1`) and delegate to `installer.py`.
"""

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
    "DEFAULT_TTL_SECONDS",
    "STATUS_CLAIMED",
    "STATUS_EXPIRED",
    "STATUS_PENDING",
    "STATUS_UNKNOWN",
    "MobileTokenError",
    "MobileTokenStore",
    "StoreCorruptError",
    "TokenAlreadyClaimed",
    "TokenExpired",
    "TokenNotFound",
    "default_store_path",
]
