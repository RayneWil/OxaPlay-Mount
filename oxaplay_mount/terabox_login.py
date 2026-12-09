"""Interactive TeraBox login flows (Edge WebView2 browser sign-in + Official OAuth)."""

from __future__ import annotations

import json
import subprocess
import sys
import threading
import time
import urllib.parse
import webbrowser
from http.server import BaseHTTPRequestHandler, HTTPServer
from typing import Any

import requests

from oxaplay_mount.terabox_client import (
    TERABOX_OFFICIAL_OAUTH_BASE,
    TeraBoxAuthError,
    TeraBoxClient,
    TeraBoxError,
)


def _cookies_to_header(raw_cookies: list[Any]) -> tuple[str, str]:
    """Convert pywebview SimpleCookie list into a Cookie header string and ndus value."""
    kv: dict[str, str] = {}
    for cookie_obj in raw_cookies:
        if hasattr(cookie_obj, "items"):
            for name, morsel in cookie_obj.items():
                val = getattr(morsel, "value", str(morsel))
                kv[str(name)] = str(val)
    ndus = kv.get("ndus", "")
    header = "; ".join(f"{k}={v}" for k, v in kv.items() if v)
    return header, ndus


def run_browser_login_dialog(domain: str = "https://www.terabox.com") -> dict[str, Any]:
    """Open a real Edge WebView2 window so the user can sign into TeraBox directly."""
    import webview

    result: dict[str, Any] = {"ok": False, "error": "Login window closed before completion."}
    done_event = threading.Event()
    target_url = f"{domain.rstrip('/')}/main"

    window = webview.create_window(
        "Sign in to TeraBox — OxaPlay Mount",
        target_url,
        width=980,
        height=720,
        resizable=True,
    )

    def poll_cookies() -> None:
        while not done_event.is_set():
            time.sleep(1.5)
            try:
                cookies = window.get_cookies()
            except Exception:
                continue
            header, ndus = _cookies_to_header(cookies or [])
            if not ndus:
                continue
            try:
                client = TeraBoxClient(auth_mode="browser", domain=domain, cookie=header)
                info = client.verify_session()
                result.clear()
                result.update(
                    {
                        "ok": True,
                        "cookie": header,
                        "ndus": ndus,
                        "js_token": info.get("js_token", ""),
                        "total": info.get("total", 0),
                        "used": info.get("used", 0),
                    }
                )
                done_event.set()
                window.destroy()
                return
            except TeraBoxAuthError:
                # User might still be completing login or verification in the WebView.
                continue
            except Exception:
                continue

    def on_closed() -> None:
        done_event.set()

    window.events.closed += on_closed
    threading.Thread(target=poll_cookies, daemon=True).start()
    webview.start(private_mode=False)
    return result


def launch_terabox_login_subprocess(domain: str = "https://www.terabox.com", timeout: int = 300) -> dict[str, Any]:
    """Run the WebView2 login window in an isolated subprocess to avoid GUI event-loop conflicts."""
    if getattr(sys, "frozen", False):
        cmd = [sys.executable, "--terabox-login", "--domain", domain]
    else:
        cmd = [sys.executable, "-m", "oxaplay_mount.terabox_login", "--domain", domain]

    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    stdout = (proc.stdout or "").strip()
    if not stdout:
        err = (proc.stderr or "").strip() or "No response from login window."
        return {"ok": False, "error": err}
    last_line = stdout.splitlines()[-1]
    try:
        return json.loads(last_line)
    except json.JSONDecodeError:
        return {"ok": False, "error": stdout}


def run_official_oauth_browser_flow(
    client_id: str,
    client_secret: str,
    private_secret: str = "",
    timeout: int = 180,
) -> dict[str, Any]:
    """Run TeraBox Open Platform Authorization Code flow using a temporary localhost callback."""
    auth_result: dict[str, Any] = {}
    done = threading.Event()

    class _CallbackHandler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            parsed = urllib.parse.urlparse(self.path)
            qs = urllib.parse.parse_qs(parsed.query)
            if "code" in qs:
                auth_result["code"] = qs["code"][0]
                body = b"<h2>TeraBox linked to OxaPlay Mount!</h2><p>You can close this tab.</p>"
                self.send_response(200)
            else:
                auth_result["error"] = qs.get("error", ["Authorization cancelled"])[0]
                body = b"<h2>Authorization failed.</h2><p>Return to OxaPlay Mount.</p>"
                self.send_response(400)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            self.wfile.write(body)
            done.set()

        def log_message(self, format: str, *args: Any) -> None:
            return

    server = HTTPServer(("127.0.0.1", 0), _CallbackHandler)
    port = server.server_address[1]
    redirect_uri = f"http://127.0.0.1:{port}/callback"
    srv_thread = threading.Thread(target=server.serve_forever, daemon=True)
    srv_thread.start()

    try:
        auth_url = (
            f"{TERABOX_OFFICIAL_OAUTH_BASE}/authorize?"
            + urllib.parse.urlencode(
                {
                    "response_type": "code",
                    "client_id": client_id,
                    "redirect_uri": redirect_uri,
                    "scope": "basic,netdisk",
                }
            )
        )
        webbrowser.open(auth_url)
        if not done.wait(timeout=timeout):
            raise TeraBoxError("Timed out waiting for TeraBox OAuth authorization.")
        if "code" not in auth_result:
            raise TeraBoxAuthError(auth_result.get("error", "OAuth authorization failed."))

        token_params = {
            "grant_type": "authorization_code",
            "code": auth_result["code"],
            "client_id": client_id,
            "client_secret": client_secret,
            "redirect_uri": redirect_uri,
        }
        if private_secret:
            token_params["private_secret"] = private_secret

        resp = requests.get(f"{TERABOX_OFFICIAL_OAUTH_BASE}/token", params=token_params, timeout=20)
        token_data = resp.json()
        if "access_token" not in token_data:
            raise TeraBoxAuthError(f"TeraBox token exchange failed: {token_data}")

        client = TeraBoxClient(
            auth_mode="official_oauth",
            access_token=token_data["access_token"],
            refresh_token=token_data.get("refresh_token", ""),
            client_id=client_id,
            client_secret=client_secret,
            private_secret=private_secret,
        )
        client.ensure_official_domains()
        return {
            "ok": True,
            "access_token": client.access_token,
            "refresh_token": client.refresh_token,
            "expires_in": int(token_data.get("expires_in", 172800)),
            "api_domain": client.api_domain,
            "upload_domain": client.upload_domain,
        }
    finally:
        server.shutdown()
        server.server_close()


def _cli_main() -> None:
    import argparse

    parser = argparse.ArgumentParser(description="OxaPlay Mount TeraBox WebView2 Login")
    parser.add_argument("--domain", default="https://www.terabox.com")
    args = parser.parse_args()
    res = run_browser_login_dialog(domain=args.domain)
    print(json.dumps(res), flush=True)


if __name__ == "__main__":
    _cli_main()
