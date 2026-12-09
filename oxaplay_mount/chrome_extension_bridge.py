"""Localhost HTTP bridge for OxaPlay Mount Connector Chrome extension."""

from __future__ import annotations

import html
import json
import secrets
import shutil
import sys
import threading
import urllib.parse
import webbrowser
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any, Callable

from oxaplay_mount.config import get_local_data_dir
from oxaplay_mount.terabox_client import TeraBoxAuthError, TeraBoxClient


def get_extension_source_dir() -> Path:
    """Locate bundled chrome_extension directory in source or PyInstaller exe."""
    if getattr(sys, "frozen", False):
        meipass = getattr(sys, "_MEIPASS", None)
        if meipass:
            cand = Path(meipass) / "chrome_extension"
            if cand.is_dir():
                return cand
        exe_cand = Path(sys.executable).resolve().parent / "chrome_extension"
        if exe_cand.is_dir():
            return exe_cand
    return Path(__file__).resolve().parent.parent / "chrome_extension"


def ensure_extension_folder() -> Path:
    """Copy the Chrome extension files into LocalAppData\\OxaPlayMount\\chrome-extension."""
    dest = get_local_data_dir() / "chrome-extension"
    src = get_extension_source_dir()
    if src.is_dir():
        dest.mkdir(parents=True, exist_ok=True)
        for filename in ("manifest.json", "background.js", "popup.html", "popup.js"):
            sfile = src / filename
            if sfile.is_file():
                shutil.copy2(sfile, dest / filename)
    return dest


def _render_connect_page(ext_dir: Path, domain: str) -> bytes:
    safe_ext = html.escape(str(ext_dir))
    safe_domain = html.escape(domain)
    body = f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8" />
  <title>OxaPlay Mount — Connect Open Chrome</title>
  <style>
    body {{
      font-family: system-ui, -apple-system, sans-serif;
      background: #0b1120;
      color: #f8fafc;
      max-width: 660px;
      margin: 48px auto;
      padding: 24px;
      line-height: 1.55;
    }}
    .card {{
      background: #111827;
      border: 1px solid #1e293b;
      border-radius: 12px;
      padding: 24px;
    }}
    code {{
      display: block;
      background: #0f172a;
      border: 1px solid #334155;
      padding: 10px 12px;
      border-radius: 8px;
      margin: 10px 0;
      color: #93c5fd;
      word-break: break-all;
    }}
    h1 {{ margin-top: 0; font-size: 22px; }}
    .muted {{ color: #94a3b8; }}
  </style>
</head>
<body>
  <div class="card">
    <h1>Connecting OxaPlay Mount to your open Chrome...</h1>
    <p class="muted">
      If the <strong>OxaPlay Mount Connector</strong> extension is enabled, this tab will automatically
      detect your active TeraBox session on <strong>{safe_domain}</strong> and close itself.
    </p>
    <p><strong>First-time setup (takes 10 seconds):</strong></p>
    <ol>
      <li>Open <code>chrome://extensions</code> in a new tab and turn ON <strong>Developer mode</strong> (top-right).</li>
      <li>Click <strong>Load unpacked</strong> and select this folder:</li>
    </ol>
    <code>{safe_ext}</code>
    <p class="muted">
      Once loaded, click <strong>Auto-Detect from Open Chrome</strong> in OxaPlay Mount again — it will
      instantly detect your TeraBox login without opening a new Chrome window.
    </p>
  </div>
</body>
</html>
"""
    return body.encode("utf-8")


def run_open_chrome_extension_login(
    domain: str = "https://www.1024terabox.com",
    timeout: int = 180,
    progress_cb: Callable[[str], None] | None = None,
    cancel_event: threading.Event | None = None,
    open_browser: bool = True,
) -> dict[str, Any]:
    """Start localhost extension bridge, open tab in existing Chrome, and wait for session."""
    log = progress_cb or (lambda _msg: None)
    ext_dir = ensure_extension_folder()
    nonce = secrets.token_urlsafe(16)
    done = threading.Event()
    result: dict[str, Any] = {"ok": False, "error": "Timed out waiting for Chrome Connector."}

    class _BridgeHandler(BaseHTTPRequestHandler):
        def _send_cors(self) -> None:
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
            self.send_header("Access-Control-Allow-Headers", "Content-Type")

        def do_OPTIONS(self) -> None:
            self.send_response(204)
            self._send_cors()
            self.end_headers()

        def do_GET(self) -> None:
            parsed = urllib.parse.urlparse(self.path)
            if parsed.path != "/connect":
                self.send_response(404)
                self.end_headers()
                return
            self.send_response(200)
            self._send_cors()
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            self.wfile.write(_render_connect_page(ext_dir, domain))

        def do_POST(self) -> None:
            parsed = urllib.parse.urlparse(self.path)
            if parsed.path != "/callback":
                self.send_response(404)
                self.end_headers()
                return

            length = int(self.headers.get("Content-Length", "0") or "0")
            raw = self.rfile.read(length)
            try:
                payload = json.loads(raw.decode("utf-8"))
            except Exception:
                self.send_response(400)
                self._send_cors()
                self.end_headers()
                return

            if payload.get("nonce") != nonce:
                self.send_response(403)
                self._send_cors()
                self.end_headers()
                return

            cookie = str(payload.get("cookie", "")).strip()
            ndus = str(payload.get("ndus", "")).strip()
            target_domain = str(payload.get("domain") or domain).strip()
            if not cookie and not ndus:
                self.send_response(400)
                self._send_cors()
                self.end_headers()
                return

            try:
                client = TeraBoxClient(auth_mode="browser", domain=target_domain, cookie=cookie or ndus)
                info = client.verify_session()
                result.clear()
                result.update(
                    {
                        "ok": True,
                        "cookie": cookie or f"ndus={ndus}",
                        "ndus": ndus,
                        "js_token": info.get("js_token", ""),
                        "domain": client.domain,
                        "total": info.get("total", 0),
                        "used": info.get("used", 0),
                        "browser_name": "Open Chrome (Extension)",
                    }
                )
                self.send_response(200)
                self._send_cors()
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(b'{"ok":true}')
                done.set()
            except TeraBoxAuthError as exc:
                self.send_response(401)
                self._send_cors()
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(json.dumps({"ok": False, "error": str(exc)}).encode("utf-8"))
            except Exception as exc:
                self.send_response(500)
                self._send_cors()
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(json.dumps({"ok": False, "error": str(exc)}).encode("utf-8"))

        def log_message(self, format: str, *args: Any) -> None:
            return

    server = HTTPServer(("127.0.0.1", 0), _BridgeHandler)
    port = server.server_address[1]
    srv_thread = threading.Thread(target=server.serve_forever, daemon=True)
    srv_thread.start()

    connect_url = f"http://127.0.0.1:{port}/connect?" + urllib.parse.urlencode(
        {"nonce": nonce, "domain": domain}
    )
    log(f"Opening {connect_url} in existing browser...")
    if open_browser:
        webbrowser.open(connect_url)

    try:
        # Expose connect_url on result for tests or callers if needed
        elapsed = 0.0
        while elapsed < timeout:
            if cancel_event is not None and cancel_event.is_set():
                return {"ok": False, "error": "Cancelled."}
            if done.wait(timeout=0.5):
                return result
            elapsed += 0.5
        return result
    finally:
        server.shutdown()
        server.server_close()
