"""Build 'OxaPlay Mount.exe' using PyInstaller."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

from oxaplay_mount.icon_assets import ensure_ico_file


def build(dist_dir: Path | None = None) -> Path:
    root = Path(__file__).resolve().parent
    ico_path = ensure_ico_file(root / "assets" / "oxaplay_mount.ico")
    target_dist = dist_dir or (root / "dist")

    cmd = [
        sys.executable,
        "-m",
        "PyInstaller",
        "--noconfirm",
        "--clean",
        "--onefile",
        "--windowed",
        "--distpath",
        str(target_dist),
        "--name",
        "OxaPlay Mount",
        "--icon",
        str(ico_path),
        "--add-data",
        f"{root / 'chrome_extension'};chrome_extension",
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
    exe_path = target_dist / "OxaPlay Mount.exe"
    print("Built executable:", exe_path)
    return exe_path


if __name__ == "__main__":
    arg_dist = Path(sys.argv[1]) if len(sys.argv) > 1 else None
    build(arg_dist)
