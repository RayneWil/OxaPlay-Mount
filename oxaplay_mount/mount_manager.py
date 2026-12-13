"""Rclone + WinFsp drive mounting, Google OAuth, and Windows startup integration."""

from __future__ import annotations

import configparser
import json
import os
import secrets
import shutil
import string
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from oxaplay_mount import APP_SLUG
from oxaplay_mount.config import AppSettings, ConfigManager, DriveProfile, get_local_data_dir
from oxaplay_mount.dependencies import find_rclone_exe
from oxaplay_mount.terabox_client import TeraBoxClient
from oxaplay_mount.webdav_bridge import LocalWebDAVBridge


def get_free_drive_letters() -> list[str]:
    """Return unused Windows drive letters (preferring G..Z first)."""
    if sys.platform != "win32":
        return list("GTUVWXYZ")
    used: set[str] = set()
    for letter in string.ascii_uppercase:
        if os.path.exists(f"{letter}:\\"):
            used.add(letter)
    preferred = [c for c in "GTUVWXYZDEFHIJKLMNOPQRSABC" if c not in used]
    return preferred or ["Z"]


def set_windows_startup(enabled: bool) -> None:
    """Enable or disable launching OxaPlay Mount minimized on Windows login."""
    if sys.platform != "win32":
        return
    import winreg

    run_key = r"Software\Microsoft\Windows\CurrentVersion\Run"
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, run_key, 0, winreg.KEY_SET_VALUE) as key:
        if enabled:
            if getattr(sys, "frozen", False):
                cmd = f'"{sys.executable}" --minimized'
            else:
                main_py = Path(__file__).resolve().parent.parent / "main.py"
                cmd = f'"{sys.executable}" "{main_py}" --minimized'
            winreg.SetValueEx(key, APP_SLUG, 0, winreg.REG_SZ, cmd)
        else:
            try:
                winreg.DeleteValue(key, APP_SLUG)
            except FileNotFoundError:
                pass


@dataclass
class MountedDriveState:
    """Tracks a live mounted drive process and optional WebDAV bridge."""

    drive_id: str
    drive_letter: str
    process: subprocess.Popen[str]
    bridge: LocalWebDAVBridge | None = None


class MountManager:
    """Coordinates Rclone configuration, Google Drive OAuth, and mounted drive processes."""

    def __init__(
        self,
        config_manager: ConfigManager,
        log_callback: Callable[[str], None] | None = None,
        status_callback: Callable[[], None] | None = None,
    ) -> None:
        self.config = config_manager
        self._log_cb = log_callback or (lambda _msg: None)
        self._status_cb = status_callback or (lambda: None)
        self._lock = threading.RLock()
        self._mounts: dict[str, MountedDriveState] = {}

    def _log(self, msg: str) -> None:
        stamp = time.strftime("%H:%M:%S")
        self._log_cb(f"[{stamp}] {msg}")

    def _require_rclone(self) -> str:
        rclone = find_rclone_exe()
        if not rclone:
            raise RuntimeError("Rclone not found. Please install Rclone from the Dependencies bar.")
        return rclone

    def is_mounted(self, drive_id: str) -> bool:
        with self._lock:
            state = self._mounts.get(drive_id)
            if state is None:
                return False
            if state.process.poll() is not None:
                self._cleanup_state(state)
                self._mounts.pop(drive_id, None)
                return False
            return True

    def _cleanup_state(self, state: MountedDriveState) -> None:
        if state.bridge is not None:
            state.bridge.stop()

    def _read_rclone_conf(self) -> configparser.ConfigParser:
        parser = configparser.ConfigParser()
        if self.config.rclone_conf_path.exists():
            parser.read(self.config.rclone_conf_path, encoding="utf-8")
        return parser

    def _write_rclone_conf(self, parser: configparser.ConfigParser) -> None:
        self.config.rclone_conf_path.parent.mkdir(parents=True, exist_ok=True)
        with open(self.config.rclone_conf_path, "w", encoding="utf-8") as handle:
            parser.write(handle)

    def _obscure_password(self, rclone: str, password: str) -> str:
        flags = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
        proc = subprocess.run(
            [rclone, "obscure", "--", password],
            capture_output=True,
            text=True,
            timeout=10,
            creationflags=flags,
        )
        if proc.returncode != 0:
            raise RuntimeError(f"rclone obscure failed: {proc.stderr}")
        return proc.stdout.strip()

    def authorize_google_drive(self, profile: DriveProfile) -> DriveProfile:
        """Run official Google OAuth via Rclone and persist the remote in isolated rclone.conf."""
        rclone = self._require_rclone()
        remote_name = profile.rclone_remote or f"gdrive_{profile.id}"
        self._log(f"Starting Google OAuth browser login for '{profile.name}'...")

        cmd = [
            rclone,
            "--config",
            str(self.config.rclone_conf_path),
            "config",
            "create",
            remote_name,
            "drive",
            "scope=drive",
        ]
        if profile.gdrive_client_id.strip():
            cmd.append(f"client_id={profile.gdrive_client_id.strip()}")
        if profile.gdrive_client_secret.strip():
            cmd.append(f"client_secret={profile.gdrive_client_secret.strip()}")

        flags = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=180, creationflags=flags)
        if proc.returncode != 0:
            err = (proc.stderr or proc.stdout or "").strip()
            raise RuntimeError(f"Google Drive login failed: {err}")

        profile.rclone_remote = remote_name
        profile.gdrive_connected = True
        self.config.upsert_drive(profile)
        self._log(f"Google Drive '{profile.name}' authenticated successfully.")
        return profile

    def _prepare_remote(self, profile: DriveProfile) -> tuple[str, LocalWebDAVBridge | None]:
        """Ensure an rclone remote section exists for profile and return (remote_target, bridge)."""
        rclone = self._require_rclone()

        if profile.provider == "gdrive":
            if not profile.rclone_remote:
                raise RuntimeError("Google Drive is not signed in yet.")
            return f"{profile.rclone_remote}:", None

        if profile.provider == "terabox":
            if not profile.is_authenticated():
                raise RuntimeError("TeraBox account is not signed in yet.")
            client = TeraBoxClient(
                auth_mode=profile.terabox_auth_mode,
                domain=profile.terabox_domain,
                cookie=profile.terabox_cookie,
                js_token=profile.terabox_js_token,
                access_token=profile.terabox_oauth_access_token,
                refresh_token=profile.terabox_oauth_refresh_token,
                client_id=profile.terabox_client_id,
                client_secret=profile.terabox_client_secret,
                private_secret=profile.terabox_private_secret,
                api_domain=profile.terabox_oauth_api_domain,
                upload_domain=profile.terabox_oauth_upload_domain,
            )
            username = "oxaplay"
            password = secrets.token_hex(18)
            bridge = LocalWebDAVBridge(client, username=username, password=password)
            url = bridge.start()

            remote_name = f"terabox_{profile.id}"
            obscured = self._obscure_password(rclone, password)
            parser = self._read_rclone_conf()
            parser[remote_name] = {
                "type": "webdav",
                "url": url,
                "vendor": "other",
                "user": username,
                "pass": obscured,
            }
            self._write_rclone_conf(parser)
            return f"{remote_name}:", bridge

        if profile.provider == "webdav":
            if not profile.webdav_url:
                raise RuntimeError("WebDAV URL is missing.")
            remote_name = f"webdav_{profile.id}"
            parser = self._read_rclone_conf()
            section: dict[str, str] = {
                "type": "webdav",
                "url": profile.webdav_url.strip(),
                "vendor": profile.webdav_vendor or "other",
            }
            if profile.webdav_user.strip():
                section["user"] = profile.webdav_user.strip()
            if profile.webdav_password:
                section["pass"] = self._obscure_password(rclone, profile.webdav_password)
            parser[remote_name] = section
            self._write_rclone_conf(parser)
            return f"{remote_name}:", None

        raise RuntimeError(f"Unsupported provider: {profile.provider}")

    def build_mount_command(
        self,
        rclone_path: str,
        remote_target: str,
        profile: DriveProfile,
        settings: AppSettings,
    ) -> list[str]:
        """Build the rclone mount command line with tuned VFS flags."""
        letter = profile.drive_letter.strip().rstrip(":").upper()
        mount_point = f"{letter}:"
        volname = profile.name.strip() or f"OxaPlay {profile.provider.upper()}"
        cache_dir = get_local_data_dir() / "vfs_cache"
        cache_dir.mkdir(parents=True, exist_ok=True)
        cmd = [
            rclone_path,
            "--config",
            str(self.config.rclone_conf_path),
            "mount",
            remote_target,
            mount_point,
            "--volname",
            volname,
            "--cache-dir",
            str(cache_dir),
            "--vfs-cache-mode",
            settings.vfs_cache_mode,
            "--vfs-cache-max-size",
            settings.vfs_cache_max_size,
            "--vfs-cache-max-age",
            settings.vfs_cache_max_age,
            "--vfs-cache-poll-interval",
            "5s",
            "--vfs-write-back",
            "0s",
            "--transfers",
            "4",
            "--checkers",
            "8",
            "--vfs-read-chunk-size",
            settings.vfs_read_chunk_size,
            "--dir-cache-time",
            settings.dir_cache_time,
            "--buffer-size",
            "32M",
            "--timeout",
            "30m",
            "--contimeout",
            "30s",
            "--no-console",
        ]
        if settings.vfs_cache_mode == "full":
            cmd.extend(["--vfs-read-ahead", "64M"])
        if settings.network_mode:
            cmd.append("--network-mode")
        return cmd

    def get_cache_roots(self) -> list[Path]:
        """Return isolated OxaPlay VFS cache root plus legacy rclone root if present."""
        roots = [get_local_data_dir() / "vfs_cache"]
        local_app = os.environ.get("LOCALAPPDATA")
        if local_app:
            legacy = Path(local_app) / "rclone"
            if (legacy / "vfs").exists() or (legacy / "vfsMeta").exists():
                roots.append(legacy)
        return roots

    def get_cache_dirs(self) -> list[Path]:
        """Return VFS data and metadata directories."""
        dirs: list[Path] = []
        for root in self.get_cache_roots():
            for sub in ("vfs", "vfsMeta"):
                p = root / sub
                if p.exists():
                    dirs.append(p)
        return dirs

    @staticmethod
    def _is_dirty_meta(meta_path: Path) -> bool:
        """Return True if an Rclone vfsMeta JSON file marks an un-uploaded (Dirty) file."""
        if not meta_path.is_file():
            return False
        try:
            data = json.loads(meta_path.read_text(encoding="utf-8"))
            return bool(data.get("Dirty", False))
        except Exception:
            # Be conservative: never delete if metadata is unreadable.
            return True

    def get_pending_uploads(self) -> list[str]:
        """Return relative paths of any files in VFS cache not yet uploaded to cloud."""
        pending: list[str] = []
        for root in self.get_cache_roots():
            meta_root = root / "vfsMeta"
            if not meta_root.exists():
                continue
            for dirpath, _dirs, files in os.walk(meta_root):
                for name in files:
                    mpath = Path(dirpath) / name
                    if self._is_dirty_meta(mpath):
                        pending.append(str(mpath.relative_to(meta_root)))
        return pending

    def get_cache_usage_bytes(self) -> int:
        """Return total bytes currently used by VFS disk cache."""
        total = 0
        for folder in self.get_cache_dirs():
            if not folder.exists():
                continue
            for root, _dirs, files in os.walk(folder):
                for name in files:
                    try:
                        total += (Path(root) / name).stat().st_size
                    except OSError:
                        pass
        return total

    def clear_cache(self, include_dirty: bool = False) -> int:
        """Delete cached VFS files from disk; preserves pending/Dirty uploads unless include_dirty=True."""
        freed = 0
        skipped_dirty = 0
        for root in self.get_cache_roots():
            vfs_root = root / "vfs"
            meta_root = root / "vfsMeta"

            if vfs_root.exists():
                for dirpath, dirs, files in os.walk(vfs_root, topdown=False):
                    for name in files:
                        fpath = Path(dirpath) / name
                        rel = fpath.relative_to(vfs_root)
                        mpath = meta_root / rel
                        if not include_dirty and self._is_dirty_meta(mpath):
                            skipped_dirty += 1
                            continue
                        try:
                            sz = fpath.stat().st_size
                            fpath.unlink()
                            freed += sz
                        except OSError:
                            pass
                        if mpath.is_file():
                            try:
                                mpath.unlink()
                            except OSError:
                                pass
                    for dname in dirs:
                        try:
                            (Path(dirpath) / dname).rmdir()
                        except OSError:
                            pass

            if meta_root.exists():
                for dirpath, dirs, files in os.walk(meta_root, topdown=False):
                    for name in files:
                        mpath = Path(dirpath) / name
                        if not include_dirty and self._is_dirty_meta(mpath):
                            continue
                        try:
                            mpath.unlink()
                        except OSError:
                            pass
                    for dname in dirs:
                        try:
                            (Path(dirpath) / dname).rmdir()
                        except OSError:
                            pass

        if freed > 0:
            self._log(f"Cleared {freed / (1024 * 1024):.1f} MB from VFS disk cache.")
        if skipped_dirty > 0:
            self._log(f"Preserved {skipped_dirty} pending upload file(s) not yet synced to cloud.")
        return freed

    def mount_drive(self, drive_id: str) -> None:
        """Mount the requested drive profile to its configured Windows drive letter."""
        with self._lock:
            if self.is_mounted(drive_id):
                return
            profile = self.config.get_drive(drive_id)
            if profile is None:
                raise RuntimeError("Drive profile not found.")
            rclone = self._require_rclone()
            letter = profile.drive_letter.strip().rstrip(":").upper()
            if sys.platform == "win32" and os.path.exists(f"{letter}:\\"):
                raise RuntimeError(f"Drive letter {letter}: is already in use.")

            remote_target, bridge = self._prepare_remote(profile)
            cmd = self.build_mount_command(rclone, remote_target, profile, self.config.settings)
            self._log(f"Mounting '{profile.name}' on {letter}: ...")

            flags = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
            try:
                proc = subprocess.Popen(
                    cmd,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    text=True,
                    creationflags=flags,
                )
            except Exception:
                if bridge is not None:
                    bridge.stop()
                raise

            state = MountedDriveState(
                drive_id=drive_id,
                drive_letter=letter,
                process=proc,
                bridge=bridge,
            )
            self._mounts[drive_id] = state
            threading.Thread(
                target=self._watch_mount_process,
                args=(state, profile.name),
                daemon=True,
            ).start()

        # Verify process didn't exit immediately (e.g. WinFsp missing)
        time.sleep(1.0)
        if not self.is_mounted(drive_id):
            raise RuntimeError(f"Failed to mount {profile.name} on {letter}:. Check the Logs tab.")
        self._log(f"'{profile.name}' is now mounted at {letter}:\\")
        self._status_cb()

    def _watch_mount_process(self, state: MountedDriveState, drive_name: str) -> None:
        if state.process.stdout is not None:
            for line in state.process.stdout:
                line = line.strip()
                if line:
                    self._log(f"[{drive_name}] {line}")
        rc = state.process.wait()
        with self._lock:
            current = self._mounts.get(state.drive_id)
            if current is state:
                self._cleanup_state(state)
                self._mounts.pop(state.drive_id, None)
        self._log(f"'{drive_name}' ({state.drive_letter}:) unmounted (exit code {rc}).")
        self._status_cb()

    def unmount_drive(self, drive_id: str) -> None:
        """Unmount a running drive and stop its WebDAV bridge if present."""
        with self._lock:
            state = self._mounts.pop(drive_id, None)
        if state is None:
            return
        self._log(f"Unmounting {state.drive_letter}: ...")
        try:
            state.process.terminate()
            state.process.wait(timeout=5)
        except Exception:
            try:
                state.process.kill()
            except Exception:
                pass
        self._cleanup_state(state)
        if self.config.settings.auto_clear_cache_on_unmount and not self._mounts:
            self.clear_cache()
        self._status_cb()

    def unmount_all(self) -> None:
        """Unmount all active drives cleanly."""
        with self._lock:
            ids = list(self._mounts.keys())
        for drive_id in ids:
            self.unmount_drive(drive_id)
        if self.config.settings.auto_clear_cache_on_unmount:
            self.clear_cache()

    def direct_upload_files(
        self,
        drive_id: str,
        file_paths: list[str],
        remote_dir: str = "/",
        progress_cb: Callable[[str], None] | None = None,
    ) -> None:
        """Upload local files directly in parallel without copying to C:\\ VFS cache."""
        profile = self.config.get_drive(drive_id)
        if profile is None:
            raise RuntimeError("Drive profile not found.")
        if not profile.is_authenticated():
            raise RuntimeError("Drive is not signed in yet.")
        notify = progress_cb or (lambda _m: None)

        if profile.provider == "terabox":
            client = TeraBoxClient(
                auth_mode=profile.terabox_auth_mode,
                domain=profile.terabox_domain,
                cookie=profile.terabox_cookie,
                js_token=profile.terabox_js_token,
                access_token=profile.terabox_oauth_access_token,
                refresh_token=profile.terabox_oauth_refresh_token,
                client_id=profile.terabox_client_id,
                client_secret=profile.terabox_client_secret,
                private_secret=profile.terabox_private_secret,
                api_domain=profile.terabox_oauth_api_domain,
                upload_domain=profile.terabox_oauth_upload_domain,
            )
            base_dir = "/" + remote_dir.strip("/")
            for idx, fpath_str in enumerate(file_paths, start=1):
                fpath = Path(fpath_str)
                if not fpath.is_file():
                    continue
                target_path = f"/{fpath.name}" if base_dir == "/" else f"{base_dir}/{fpath.name}"
                total_sz = fpath.stat().st_size
                self._log(f"Direct parallel upload ({idx}/{len(file_paths)}): {fpath.name} -> {target_path}")
                notify(f"Uploading {idx}/{len(file_paths)}: {fpath.name} (0%)")
                with open(fpath, "rb") as fh:
                    client.upload_stream(
                        target_path,
                        fh,
                        total_size=total_sz,
                        max_workers=4,
                        progress_cb=lambda done, total, fn=fpath.name, i=idx, n=len(file_paths): notify(
                            f"Uploading {i}/{n}: {fn} ({int(done * 100 / max(1, total))}%)"
                        ),
                    )
                self._log(f"Uploaded '{fpath.name}' directly to TeraBox (0 bytes cached on C:).")
            return

        # Google Drive / Generic WebDAV via rclone copy --transfers 4 (zero VFS disk copy)
        rclone = self._require_rclone()
        remote_target, bridge = self._prepare_remote(profile)
        dest_sub = remote_dir.strip("/")
        dest = f"{remote_target}{dest_sub}" if dest_sub else remote_target
        flags = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
        try:
            for idx, fpath_str in enumerate(file_paths, start=1):
                fpath = Path(fpath_str)
                if not fpath.is_file():
                    continue
                notify(f"Uploading {idx}/{len(file_paths)}: {fpath.name}...")
                self._log(f"Direct upload ({idx}/{len(file_paths)}): {fpath.name} -> {dest}")
                proc = subprocess.run(
                    [
                        rclone,
                        "--config",
                        str(self.config.rclone_conf_path),
                        "copy",
                        str(fpath),
                        dest,
                        "--transfers",
                        "4",
                    ],
                    capture_output=True,
                    text=True,
                    creationflags=flags,
                )
                if proc.returncode != 0:
                    raise RuntimeError(f"Upload failed for {fpath.name}: {proc.stderr or proc.stdout}")
                self._log(f"Uploaded '{fpath.name}' directly to {profile.name}.")
        finally:
            if bridge is not None:
                bridge.stop()
