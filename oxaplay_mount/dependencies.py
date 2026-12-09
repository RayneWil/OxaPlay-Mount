"""Dependency detection and official installers for Rclone and WinFsp."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

import requests

from oxaplay_mount.config import get_local_data_dir

WINFSP_RELEASES_API = "https://api.github.com/repos/winfsp/winfsp/releases/latest"
RCLONE_VERSION_URL = "https://downloads.rclone.org/version.txt"


@dataclass
class DependencyStatus:
    """Availability status of external mount dependencies."""

    rclone_path: str | None
    rclone_version: str | None
    winfsp_installed: bool
    winfsp_path: str | None

    @property
    def ready(self) -> bool:
        return bool(self.rclone_path and self.winfsp_installed)


def get_bundled_bin_dir() -> Path:
    """Return directory where OxaPlay Mount keeps managed binaries."""
    local_bin = get_local_data_dir() / "bin"
    local_bin.mkdir(parents=True, exist_ok=True)
    return local_bin


def find_rclone_exe() -> str | None:
    """Locate rclone.exe in bundled folder, PyInstaller MEIPASS, or PATH."""
    candidates: list[Path] = []
    if getattr(sys, "frozen", False):
        exe_dir = Path(sys.executable).resolve().parent
        candidates.append(exe_dir / "rclone.exe")
        candidates.append(exe_dir / "bin" / "rclone.exe")
        meipass = getattr(sys, "_MEIPASS", None)
        if meipass:
            candidates.append(Path(meipass) / "rclone.exe")

    candidates.append(get_bundled_bin_dir() / "rclone.exe")
    for candidate in candidates:
        if candidate.is_file():
            return str(candidate)

    on_path = shutil.which("rclone")
    return on_path


def find_winfsp() -> tuple[bool, str | None]:
    """Detect whether WinFsp is installed on Windows."""
    if sys.platform != "win32":
        return False, None

    possible_dirs = [
        Path(os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")) / "WinFsp",
        Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "WinFsp",
    ]
    for folder in possible_dirs:
        dll = folder / "bin" / "winfsp-x64.dll"
        if dll.is_file() or folder.is_dir():
            return True, str(folder)

    try:
        import winreg

        for root in (winreg.HKEY_LOCAL_MACHINE,):
            for subkey in (r"SOFTWARE\WinFsp", r"SOFTWARE\WOW6432Node\WinFsp"):
                try:
                    with winreg.OpenKey(root, subkey) as key:
                        val, _ = winreg.QueryValueEx(key, "InstallDir")
                        return True, str(val)
                except OSError:
                    continue
    except ImportError:
        pass

    return False, None


def get_rclone_version(rclone_path: str) -> str | None:
    """Return the installed rclone version string."""
    try:
        flags = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
        proc = subprocess.run(
            [rclone_path, "version"],
            capture_output=True,
            text=True,
            timeout=5,
            creationflags=flags,
        )
        if proc.returncode == 0 and proc.stdout:
            return proc.stdout.splitlines()[0].strip()
    except (OSError, subprocess.SubprocessError):
        pass
    return None


def check_dependencies() -> DependencyStatus:
    """Check both Rclone and WinFsp availability."""
    rclone = find_rclone_exe()
    rclone_ver = get_rclone_version(rclone) if rclone else None
    winfsp_ok, winfsp_dir = find_winfsp()
    return DependencyStatus(
        rclone_path=rclone,
        rclone_version=rclone_ver,
        winfsp_installed=winfsp_ok,
        winfsp_path=winfsp_dir,
    )


def install_rclone(progress_cb: Callable[[str], None] | None = None) -> str:
    """Download the official Windows 64-bit rclone.exe into LocalAppData bin."""
    log = progress_cb or (lambda _msg: None)
    arch = "amd64"
    url = f"https://downloads.rclone.org/rclone-current-windows-{arch}.zip"
    log(f"Downloading Rclone from {url}...")
    with tempfile.TemporaryDirectory() as tmpdir:
        zip_path = Path(tmpdir) / "rclone.zip"
        with requests.get(url, stream=True, timeout=60) as resp:
            resp.raise_for_status()
            with open(zip_path, "wb") as handle:
                for chunk in resp.iter_content(chunk_size=131072):
                    if chunk:
                        handle.write(chunk)

        log("Extracting rclone.exe...")
        dest_exe = get_bundled_bin_dir() / "rclone.exe"
        with zipfile.ZipFile(zip_path, "r") as zf:
            for member in zf.namelist():
                if member.endswith("/rclone.exe") or member == "rclone.exe":
                    with zf.open(member) as src, open(dest_exe, "wb") as dst:
                        shutil.copyfileobj(src, dst)
                    log(f"Rclone installed to {dest_exe}")
                    return str(dest_exe)
    raise RuntimeError("rclone.exe not found inside downloaded archive")


def install_winfsp(progress_cb: Callable[[str], None] | None = None) -> None:
    """Download the latest official WinFsp MSI and launch installer."""
    log = progress_cb or (lambda _msg: None)
    log("Fetching latest WinFsp release info from GitHub...")
    resp = requests.get(WINFSP_RELEASES_API, timeout=20)
    resp.raise_for_status()
    release = resp.json()
    msi_url = None
    msi_name = "winfsp.msi"
    for asset in release.get("assets", []):
        name = asset.get("name", "")
        if name.lower().endswith(".msi") and "winfsp" in name.lower():
            msi_url = asset.get("browser_download_url")
            msi_name = name
            break
    if not msi_url:
        raise RuntimeError("No WinFsp .msi asset found in latest GitHub release")

    msi_path = Path(tempfile.gettempdir()) / msi_name
    log(f"Downloading {msi_name}...")
    with requests.get(msi_url, stream=True, timeout=60) as dl:
        dl.raise_for_status()
        with open(msi_path, "wb") as handle:
            for chunk in dl.iter_content(chunk_size=131072):
                if chunk:
                    handle.write(chunk)

    log("Launching WinFsp MSI installer (approve UAC prompt if shown)...")
    proc = subprocess.run(["msiexec", "/i", str(msi_path)], check=False)
    if proc.returncode not in (0, 3010):
        raise RuntimeError(f"WinFsp installer exited with code {proc.returncode}")
    log("WinFsp installation completed.")
