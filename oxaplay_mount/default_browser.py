"""Default browser detection and Chromium CDP cookie capture for TeraBox sign-in."""

from __future__ import annotations

import base64
import hashlib
import json
import os
import shlex
import socket
import struct
import subprocess
import sys
import tempfile
import time
import urllib.parse
import webbrowser
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

import requests

from oxaplay_mount.config import get_local_data_dir
from oxaplay_mount.terabox_client import TeraBoxAuthError, TeraBoxClient

CHROMIUM_BINARIES = {
    "chrome.exe": "Google Chrome",
    "brave.exe": "Brave",
    "msedge.exe": "Microsoft Edge",
    "vivaldi.exe": "Vivaldi",
    "opera.exe": "Opera",
    "chromium.exe": "Chromium",
}

PROGID_FRIENDLY_NAMES = {
    "ChromeHTML": "Google Chrome",
    "BraveHTML": "Brave",
    "MSEdgeHTM": "Microsoft Edge",
    "VivaldiHTM": "Vivaldi",
    "OperaStable": "Opera",
    "FirefoxURL": "Mozilla Firefox",
}


@dataclass
class BrowserInfo:
    """Represents an installed or default web browser on Windows."""

    name: str
    exe_path: str
    is_chromium: bool
    prog_id: str = ""


def _parse_command_exe(cmd_line: str) -> str:
    """Extract executable path from a Windows shell\\open\\command string."""
    cmd_line = cmd_line.strip()
    if not cmd_line:
        return ""
    if cmd_line.startswith('"'):
        end = cmd_line.find('"', 1)
        if end > 1:
            return cmd_line[1:end]
    parts = shlex.split(cmd_line, posix=False)
    return parts[0].strip('"') if parts else ""


def _read_reg_str(root: Any, subkey: str, value_name: str = "") -> str:
    import winreg

    try:
        with winreg.OpenKey(root, subkey, 0, winreg.KEY_READ) as key:
            val, _ = winreg.QueryValueEx(key, value_name)
            return str(val)
    except OSError:
        return ""


def _classify_browser(exe_path: str, prog_id: str = "") -> BrowserInfo | None:
    if not exe_path or not Path(exe_path).is_file():
        return None
    basename = Path(exe_path).name.lower()
    is_chromium = basename in CHROMIUM_BINARIES
    friendly = CHROMIUM_BINARIES.get(basename)
    if not friendly:
        for prefix, label in PROGID_FRIENDLY_NAMES.items():
            if prog_id.startswith(prefix):
                friendly = label
                break
    if not friendly:
        friendly = Path(exe_path).stem.capitalize()
    return BrowserInfo(name=friendly, exe_path=exe_path, is_chromium=is_chromium, prog_id=prog_id)


def detect_default_browser() -> BrowserInfo | None:
    """Detect the user's configured default HTTPS browser on Windows."""
    if sys.platform != "win32":
        return None
    import winreg

    prog_id = _read_reg_str(
        winreg.HKEY_CURRENT_USER,
        r"Software\Microsoft\Windows\Shell\Associations\UrlAssociations\https\UserChoice",
        "ProgId",
    )
    if prog_id:
        for root in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE, winreg.HKEY_CLASSES_ROOT):
            sub = rf"Software\Classes\{prog_id}\shell\open\command" if root != winreg.HKEY_CLASSES_ROOT else rf"{prog_id}\shell\open\command"
            cmd = _read_reg_str(root, sub, "")
            exe = _parse_command_exe(cmd)
            info = _classify_browser(exe, prog_id=prog_id)
            if info:
                return info

    # Fallback: scan common browsers
    browsers = find_installed_browsers()
    return browsers[0] if browsers else None


def find_installed_browsers() -> list[BrowserInfo]:
    """Return installed desktop browsers on Windows, preferring Chrome/Brave before Edge."""
    if sys.platform != "win32":
        return []
    pf = os.environ.get("ProgramFiles", r"C:\Program Files")
    pf86 = os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")
    local = os.environ.get("LOCALAPPDATA", "")

    candidates = [
        Path(pf) / "Google" / "Chrome" / "Application" / "chrome.exe",
        Path(pf86) / "Google" / "Chrome" / "Application" / "chrome.exe",
        Path(local) / "Google" / "Chrome" / "Application" / "chrome.exe",
        Path(pf) / "BraveSoftware" / "Brave-Browser" / "Application" / "brave.exe",
        Path(pf86) / "BraveSoftware" / "Brave-Browser" / "Application" / "brave.exe",
        Path(local) / "BraveSoftware" / "Brave-Browser" / "Application" / "brave.exe",
        Path(local) / "Vivaldi" / "Application" / "vivaldi.exe",
        Path(pf) / "Vivaldi" / "Application" / "vivaldi.exe",
        Path(local) / "Programs" / "Opera" / "opera.exe",
        Path(pf) / "Mozilla Firefox" / "firefox.exe",
        Path(pf86) / "Mozilla Firefox" / "firefox.exe",
        Path(pf86) / "Microsoft" / "Edge" / "Application" / "msedge.exe",
        Path(pf) / "Microsoft" / "Edge" / "Application" / "msedge.exe",
    ]
    found: list[BrowserInfo] = []
    seen: set[str] = set()
    for path in candidates:
        key = str(path).lower()
        if key in seen:
            continue
        info = _classify_browser(str(path))
        if info:
            seen.add(key)
            found.append(info)
    return found


def _find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _recv_exact(sock: socket.socket, count: int) -> bytes:
    buf = bytearray()
    while len(buf) < count:
        chunk = sock.recv(count - len(buf))
        if not chunk:
            raise ConnectionError("WebSocket closed unexpectedly")
        buf.extend(chunk)
    return bytes(buf)


def _ws_send_text(sock: socket.socket, text: str) -> None:
    payload = text.encode("utf-8")
    mask_key = os.urandom(4)
    header = bytearray([0x81])  # FIN + text frame
    length = len(payload)
    if length < 126:
        header.append(0x80 | length)
    elif length < 65536:
        header.append(0x80 | 126)
        header.extend(struct.pack("!H", length))
    else:
        header.append(0x80 | 127)
        header.extend(struct.pack("!Q", length))
    header.extend(mask_key)
    masked = bytes(b ^ mask_key[i % 4] for i, b in enumerate(payload))
    sock.sendall(bytes(header) + masked)


def _ws_recv_text(sock: socket.socket) -> str:
    fragments: list[bytes] = []
    while True:
        b1, b2 = _recv_exact(sock, 2)
        fin = (b1 & 0x80) != 0
        opcode = b1 & 0x0F
        masked = (b2 & 0x80) != 0
        length = b2 & 0x7F
        if length == 126:
            (length,) = struct.unpack("!H", _recv_exact(sock, 2))
        elif length == 127:
            (length,) = struct.unpack("!Q", _recv_exact(sock, 8))
        mask = _recv_exact(sock, 4) if masked else b""
        data = _recv_exact(sock, length)
        if masked:
            data = bytes(b ^ mask[i % 4] for i, b in enumerate(data))
        if opcode == 0x8:  # close
            raise ConnectionError("WebSocket closed by server")
        if opcode == 0x9:  # ping -> pong
            pong = bytearray([0x8A, 0x80]) + os.urandom(4)
            sock.sendall(bytes(pong))
            continue
        if opcode == 0xA:  # pong
            continue
        fragments.append(data)
        if fin:
            return b"".join(fragments).decode("utf-8")


def cdp_call(ws_url: str, method: str, params: dict[str, Any] | None = None, timeout: float = 5.0) -> dict[str, Any]:
    """Perform a single Chrome DevTools Protocol JSON-RPC call over localhost WebSocket."""
    parsed = urllib.parse.urlparse(ws_url)
    host = parsed.hostname or "127.0.0.1"
    port = parsed.port or 80
    path = parsed.path or "/"
    if parsed.query:
        path += f"?{parsed.query}"

    ws_key = base64.b64encode(os.urandom(16)).decode("ascii")
    handshake = (
        f"GET {path} HTTP/1.1\r\n"
        f"Host: {host}:{port}\r\n"
        "Upgrade: websocket\r\n"
        "Connection: Upgrade\r\n"
        f"Sec-WebSocket-Key: {ws_key}\r\n"
        "Sec-WebSocket-Version: 13\r\n\r\n"
    ).encode("ascii")

    with socket.create_connection((host, port), timeout=timeout) as sock:
        sock.settimeout(timeout)
        sock.sendall(handshake)
        resp_buf = bytearray()
        while b"\r\n\r\n" not in resp_buf:
            chunk = sock.recv(4096)
            if not chunk:
                raise ConnectionError("CDP handshake failed")
            resp_buf.extend(chunk)
        header_end = resp_buf.index(b"\r\n\r\n")
        header_text = bytes(resp_buf[:header_end]).decode("latin-1")
        if "101" not in header_text.splitlines()[0]:
            raise ConnectionError(f"Unexpected CDP handshake response: {header_text.splitlines()[0]}")

        req_id = 1
        _ws_send_text(sock, json.dumps({"id": req_id, "method": method, "params": params or {}}))
        while True:
            msg = json.loads(_ws_recv_text(sock))
            if msg.get("id") == req_id:
                if "error" in msg:
                    raise RuntimeError(f"CDP error: {msg['error']}")
                return msg.get("result", {})


def get_cdp_cookies(debug_port: int) -> list[dict[str, Any]]:
    """Fetch all cookies from a running Chromium instance on debug_port."""
    targets = requests.get(f"http://127.0.0.1:{debug_port}/json/list", timeout=2).json()
    ws_url = ""
    for target in targets:
        if target.get("type") == "page" and target.get("webSocketDebuggerUrl"):
            ws_url = target["webSocketDebuggerUrl"]
            break
    if not ws_url:
        ver = requests.get(f"http://127.0.0.1:{debug_port}/json/version", timeout=2).json()
        ws_url = ver.get("webSocketDebuggerUrl", "")
    if not ws_url:
        return []
    result = cdp_call(ws_url, "Network.getAllCookies")
    return list(result.get("cookies", []))


def format_terabox_cookies(cookies: list[dict[str, Any]], domain: str) -> tuple[str, str]:
    """Filter cookies relevant to TeraBox domain and return (cookie_header, ndus)."""
    host = (urllib.parse.urlparse(domain).hostname or "").lower()
    root_domain = ".".join(host.split(".")[-2:]) if "." in host else host
    kv: dict[str, str] = {}
    for c in cookies:
        c_dom = str(c.get("domain", "")).lstrip(".").lower()
        if not c_dom:
            continue
        if c_dom == host or c_dom.endswith(root_domain) or any(
            kw in c_dom for kw in ("terabox", "1024tera", "4funbox", "dubox")
        ):
            name = str(c.get("name", ""))
            val = str(c.get("value", ""))
            if name and val:
                kv[name] = val
    ndus = kv.get("ndus", "")
    header = "; ".join(f"{k}={v}" for k, v in kv.items())
    return header, ndus


def run_default_browser_login(
    domain: str = "https://www.1024tera.com",
    browser: BrowserInfo | None = None,
    timeout: int = 300,
    progress_cb: Callable[[str], None] | None = None,
    cancel_event: Any | None = None,
) -> dict[str, Any]:
    """Open the user's Default Chromium Browser to sign into TeraBox and capture session cookies."""
    log = progress_cb or (lambda _msg: None)
    selected = browser or detect_default_browser()

    if selected is None or not selected.is_chromium:
        target_url = f"{domain.rstrip('/')}/main"
        webbrowser.open(target_url)
        name = selected.name if selected else "Default Browser"
        return {
            "ok": False,
            "opened_external": True,
            "browser_name": name,
            "error": (
                f"Opened {target_url} in {name}. Because {name} is not Chromium-based, "
                "please copy your 'ndus' cookie from DevTools into the Manual Cookie tab."
            ),
        }

    port = _find_free_port()
    profile_dir = get_local_data_dir() / "browser_profile"
    profile_dir.mkdir(parents=True, exist_ok=True)
    target_url = f"{domain.rstrip('/')}/main"

    cmd = [
        selected.exe_path,
        f"--user-data-dir={profile_dir}",
        f"--remote-debugging-port={port}",
        "--no-first-run",
        "--no-default-browser-check",
        "--new-window",
        target_url,
    ]
    log(f"Launching {selected.name} for TeraBox sign-in...")
    proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    deadline = time.monotonic() + timeout
    try:
        while time.monotonic() < deadline:
            if cancel_event is not None and cancel_event.is_set():
                return {"ok": False, "error": "Sign-in cancelled."}
            if proc.poll() is not None:
                return {"ok": False, "error": f"{selected.name} window was closed before login completed."}

            time.sleep(1.5)
            try:
                cookies = get_cdp_cookies(port)
            except Exception:
                continue

            header, ndus = format_terabox_cookies(cookies, domain)
            if not ndus:
                continue

            try:
                client = TeraBoxClient(auth_mode="browser", domain=domain, cookie=header)
                info = client.verify_session()
                log(f"TeraBox session verified via {selected.name}!")
                return {
                    "ok": True,
                    "cookie": header,
                    "ndus": ndus,
                    "js_token": info.get("js_token", ""),
                    "domain": client.domain,
                    "total": info.get("total", 0),
                    "used": info.get("used", 0),
                    "browser_name": selected.name,
                }
            except TeraBoxAuthError:
                continue
            except Exception:
                continue

        return {"ok": False, "error": "Timed out waiting for TeraBox sign-in."}
    finally:
        if proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=3)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass
