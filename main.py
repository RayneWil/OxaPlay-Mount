"""Entry point for OxaPlay Mount."""

from __future__ import annotations

import argparse
import ctypes
import json
import sys


def _acquire_single_instance_mutex() -> object | None:
    """Prevent duplicate main GUI instances on Windows."""
    if sys.platform != "win32":
        return None
    kernel32 = ctypes.windll.kernel32
    mutex = kernel32.CreateMutexW(None, False, "Global\\OxaPlayMountSingleInstanceMutex")
    last_err = kernel32.GetLastError()
    ERROR_ALREADY_EXISTS = 183
    if last_err == ERROR_ALREADY_EXISTS:
        return None
    return mutex


def main() -> None:
    parser = argparse.ArgumentParser(description="OxaPlay Mount — Cloud Drive Mounter")
    parser.add_argument("--minimized", action="store_true", help="Start minimized in system tray")
    parser.add_argument("--terabox-login", action="store_true", help="Internal: open TeraBox login WebView")
    parser.add_argument("--domain", default="https://www.terabox.com", help="TeraBox domain for login")
    args = parser.parse_args()

    if args.terabox_login:
        from oxaplay_mount.terabox_login import run_browser_login_dialog

        res = run_browser_login_dialog(domain=args.domain)
        print(json.dumps(res), flush=True)
        return

    mutex = _acquire_single_instance_mutex()
    if sys.platform == "win32" and mutex is None:
        ctypes.windll.user32.MessageBoxW(
            None,
            "OxaPlay Mount is already running in the System Tray.",
            "OxaPlay Mount",
            0x40,
        )
        return

    from oxaplay_mount.app import run_gui

    run_gui(start_minimized=args.minimized)


if __name__ == "__main__":
    main()
