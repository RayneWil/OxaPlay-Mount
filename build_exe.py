"""Build 'OxaPlay Mount.exe' using PyInstaller."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

from oxaplay_mount.icon_assets import ensure_ico_file


def build() -> Path:
    root = Path(__file__).resolve().parent
    ico_path = ensure_ico_file(root / "assets" / "oxaplay_mount.ico")

    cmd = [
        sys.executable,
        "-m",
        "PyInstaller",
        "--noconfirm",
        "--clean",
        "--onefile",
        "--windowed",
        "--name",
        "OxaPlay Mount",
        "--icon",
        str(ico_path),
        "--collect-all",
        "customtkinter",
        "--collect-all",
        "wsgidav",
        "--collect-all",
        "webview",
        "--collect-all",
        "pythonnet",
        "--collect-all",
        "clr_loader",
        "--hidden-import",
        "pystray._win32",
        "--hidden-import",
        "cheroot.wsgi",
        str(root / "main.py"),
    ]
    print("Running:", " ".join(cmd))
    subprocess.run(cmd, cwd=root, check=True)
    exe_path = root / "dist" / "OxaPlay Mount.exe"
    print("Built executable:", exe_path)
    return exe_path


if __name__ == "__main__":
    build()
