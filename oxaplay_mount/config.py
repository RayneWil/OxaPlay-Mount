"""Configuration persistence and Windows DPAPI secret protection for OxaPlay Mount."""

from __future__ import annotations

import base64
import ctypes
import ctypes.wintypes
import json
import os
import sys
import uuid
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from oxaplay_mount import APP_SLUG

DPAPI_PREFIX = "dpapi:"


class _DataBlob(ctypes.Structure):
    _fields_ = [
        ("cbData", ctypes.wintypes.DWORD),
        ("pbData", ctypes.POINTER(ctypes.c_char)),
    ]


def _dpapi_protect(plaintext: str) -> str:
    """Encrypt a UTF-8 string with Windows DPAPI (CurrentUser scope)."""
    if not plaintext:
        return ""
    if sys.platform != "win32":
        return plaintext
    data = plaintext.encode("utf-8")
    blob_in = _DataBlob(len(data), ctypes.create_string_buffer(data, len(data)))
    blob_out = _DataBlob()
    crypt32 = ctypes.windll.crypt32
    kernel32 = ctypes.windll.kernel32
    if not crypt32.CryptProtectData(
        ctypes.byref(blob_in),
        None,
        None,
        None,
        None,
        0,
        ctypes.byref(blob_out),
    ):
        raise OSError("CryptProtectData failed")
    try:
        encrypted = ctypes.string_at(blob_out.pbData, blob_out.cbData)
        return DPAPI_PREFIX + base64.b64encode(encrypted).decode("ascii")
    finally:
        kernel32.LocalFree(blob_out.pbData)


def _dpapi_unprotect(stored: str) -> str:
    """Decrypt a DPAPI-protected string, or return plaintext if unencrypted."""
    if not stored:
        return ""
    if not stored.startswith(DPAPI_PREFIX):
        return stored
    if sys.platform != "win32":
        return stored
    raw = base64.b64decode(stored[len(DPAPI_PREFIX) :])
    blob_in = _DataBlob(len(raw), ctypes.create_string_buffer(raw, len(raw)))
    blob_out = _DataBlob()
    crypt32 = ctypes.windll.crypt32
    kernel32 = ctypes.windll.kernel32
    if not crypt32.CryptUnprotectData(
        ctypes.byref(blob_in),
        None,
        None,
        None,
        None,
        0,
        ctypes.byref(blob_out),
    ):
        return ""
    try:
        decrypted = ctypes.string_at(blob_out.pbData, blob_out.cbData)
        return decrypted.decode("utf-8")
    finally:
        kernel32.LocalFree(blob_out.pbData)


SECRET_FIELDS = (
    "terabox_cookie",
    "terabox_js_token",
    "terabox_oauth_access_token",
    "terabox_oauth_refresh_token",
    "terabox_client_secret",
    "terabox_private_secret",
    "webdav_password",
    "gdrive_client_secret",
)


def get_app_data_dir() -> Path:
    """Return the per-user AppData directory for OxaPlay Mount."""
    base = os.environ.get("APPDATA") or os.environ.get("LOCALAPPDATA")
    root = Path(base) if base else Path.home() / ".config"
    path = root / APP_SLUG
    path.mkdir(parents=True, exist_ok=True)
    return path


def get_local_data_dir() -> Path:
    """Return the per-user LocalAppData directory for binaries and caches."""
    base = os.environ.get("LOCALAPPDATA") or os.environ.get("APPDATA")
    root = Path(base) if base else Path.home() / ".local" / "share"
    path = root / APP_SLUG
    path.mkdir(parents=True, exist_ok=True)
    return path


@dataclass
class DriveProfile:
    """Represents one configured cloud drive profile."""

    id: str = field(default_factory=lambda: uuid.uuid4().hex[:10])
    name: str = "My Cloud Drive"
    provider: str = "gdrive"  # "gdrive" | "terabox" | "webdav"
    drive_letter: str = "G"
    auto_mount: bool = False

    # Google Drive settings
    rclone_remote: str = ""
    gdrive_client_id: str = ""
    gdrive_client_secret: str = ""
    gdrive_connected: bool = False

    # TeraBox settings ("browser" | "official_oauth")
    terabox_auth_mode: str = "browser"
    terabox_domain: str = "https://www.1024terabox.com"
    terabox_cookie: str = ""
    terabox_js_token: str = ""
    terabox_user_label: str = ""
    terabox_client_id: str = ""
    terabox_client_secret: str = ""
    terabox_private_secret: str = ""
    terabox_oauth_access_token: str = ""
    terabox_oauth_refresh_token: str = ""
    terabox_oauth_api_domain: str = ""
    terabox_oauth_upload_domain: str = ""
    terabox_token_expires_at: float = 0.0

    # Generic WebDAV settings
    webdav_url: str = ""
    webdav_user: str = ""
    webdav_password: str = ""
    webdav_vendor: str = "other"

    def to_storage_dict(self) -> dict[str, Any]:
        """Serialize drive profile with DPAPI protection for secrets."""
        data = asdict(self)
        for key in SECRET_FIELDS:
            val = data.get(key, "")
            if val:
                data[key] = _dpapi_protect(str(val))
        return data

    @classmethod
    def from_storage_dict(cls, data: dict[str, Any]) -> "DriveProfile":
        """Deserialize drive profile and decrypt DPAPI-protected fields."""
        valid_keys = {f.name for f in cls.__dataclass_fields__.values()}
        cleaned: dict[str, Any] = {}
        for k, v in data.items():
            if k not in valid_keys:
                continue
            if k in SECRET_FIELDS and isinstance(v, str):
                cleaned[k] = _dpapi_unprotect(v)
            else:
                cleaned[k] = v
        return cls(**cleaned)

    def is_authenticated(self) -> bool:
        """Return whether the drive has stored credentials ready to mount."""
        if self.provider == "gdrive":
            return self.gdrive_connected and bool(self.rclone_remote)
        if self.provider == "terabox":
            if self.terabox_auth_mode == "official_oauth":
                return bool(self.terabox_oauth_access_token or self.terabox_oauth_refresh_token)
            return bool(self.terabox_cookie)
        if self.provider == "webdav":
            return bool(self.webdav_url)
        return False


@dataclass
class AppSettings:
    """Global mount and UI settings."""

    vfs_cache_mode: str = "minimal"  # "minimal" (direct cloud streaming, 0 SSD copy) | "writes" | "full" | "off"
    vfs_cache_max_size: str = "2G"
    vfs_cache_max_age: str = "10s"
    vfs_read_chunk_size: str = "32M"
    dir_cache_time: str = "30s"
    network_mode: bool = False
    auto_mount_on_start: bool = True
    auto_clear_cache_on_unmount: bool = True
    start_minimized: bool = False
    launch_on_windows_startup: bool = False
    settings_schema: int = 5


class ConfigManager:
    """Loads and saves OxaPlay Mount configuration safely."""

    def __init__(self, config_path: Path | None = None) -> None:
        self.app_dir = config_path.parent if config_path else get_app_data_dir()
        self.app_dir.mkdir(parents=True, exist_ok=True)
        self.config_path = config_path or (self.app_dir / "config.json")
        self.rclone_conf_path = self.app_dir / "rclone.conf"
        self.drives: list[DriveProfile] = []
        self.settings = AppSettings()
        self.load()

    def load(self) -> None:
        """Read config.json if present."""
        if not self.config_path.exists():
            return
        try:
            raw = json.loads(self.config_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return
        settings_data = raw.get("settings", {})
        valid_s = {f.name for f in AppSettings.__dataclass_fields__.values()}
        self.settings = AppSettings(**{k: v for k, v in settings_data.items() if k in valid_s})
        if settings_data and int(settings_data.get("settings_schema", 1)) < 5:
            # Migrate older defaults so streaming & uploads save directly to cloud without filling C:\ SSD.
            if self.settings.vfs_cache_mode in ("full", "writes"):
                self.settings.vfs_cache_mode = "minimal"
            if self.settings.vfs_cache_max_size == "10G":
                self.settings.vfs_cache_max_size = "2G"
            if self.settings.vfs_cache_max_age in ("1h", "2m", "1m"):
                self.settings.vfs_cache_max_age = "10s"
            self.settings.auto_clear_cache_on_unmount = True
            self.settings.settings_schema = 5
        self.drives = [
            DriveProfile.from_storage_dict(item)
            for item in raw.get("drives", [])
            if isinstance(item, dict)
        ]

    def save(self) -> None:
        """Persist config.json atomically."""
        payload = {
            "settings": asdict(self.settings),
            "drives": [d.to_storage_dict() for d in self.drives],
        }
        tmp = self.config_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        tmp.replace(self.config_path)

    def get_drive(self, drive_id: str) -> DriveProfile | None:
        for d in self.drives:
            if d.id == drive_id:
                return d
        return None

    def upsert_drive(self, profile: DriveProfile) -> None:
        for idx, existing in enumerate(self.drives):
            if existing.id == profile.id:
                self.drives[idx] = profile
                self.save()
                return
        self.drives.append(profile)
        self.save()

    def remove_drive(self, drive_id: str) -> None:
        self.drives = [d for d in self.drives if d.id != drive_id]
        self.save()
