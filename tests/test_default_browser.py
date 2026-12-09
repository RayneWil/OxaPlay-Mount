"""Tests for Default Browser detection, cookie filtering, and CDP WebSocket client."""

from __future__ import annotations

import base64
import hashlib
import json
import socket
import struct
import threading

from oxaplay_mount.default_browser import (
    _parse_command_exe,
    cdp_call,
    format_terabox_cookies,
)


def test_parse_command_exe_handles_quoted_and_args() -> None:
    assert (
        _parse_command_exe(r'"C:\Program Files\Google\Chrome\Application\chrome.exe" --single-argument %1')
        == r"C:\Program Files\Google\Chrome\Application\chrome.exe"
    )
    assert (
        _parse_command_exe(r"C:\Browser\brave.exe %1")
        == r"C:\Browser\brave.exe"
    )


def test_format_terabox_cookies_filters_relevant_domains() -> None:
    raw = [
        {"name": "ndus", "value": "cookie_123", "domain": ".1024tera.com"},
        {"name": "lang", "value": "en", "domain": "www.1024tera.com"},
        {"name": "unrelated", "value": "skip_me", "domain": ".google.com"},
    ]
    header, ndus = format_terabox_cookies(raw, "https://www.1024tera.com")
    assert ndus == "cookie_123"
    assert "ndus=cookie_123" in header
    assert "lang=en" in header
    assert "skip_me" not in header


def test_cdp_call_over_local_websocket() -> None:
    guid = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.bind(("127.0.0.1", 0))
    srv.listen(1)
    port = srv.getsockname()[1]

    def server_worker() -> None:
        conn, _ = srv.accept()
        with conn:
            req = conn.recv(4096).decode("latin-1")
            key_line = [ln for ln in req.splitlines() if ln.lower().startswith("sec-websocket-key:")][0]
            key = key_line.split(":", 1)[1].strip()
            accept = base64.b64encode(hashlib.sha1((key + guid).encode("ascii")).digest()).decode("ascii")
            conn.sendall(
                (
                    "HTTP/1.1 101 Switching Protocols\r\n"
                    "Upgrade: websocket\r\n"
                    "Connection: Upgrade\r\n"
                    f"Sec-WebSocket-Accept: {accept}\r\n\r\n"
                ).encode("ascii")
            )
            # Read masked client frame
            b1, b2 = conn.recv(2)
            length = b2 & 0x7F
            mask = conn.recv(4)
            masked = conn.recv(length)
            text = bytes(b ^ mask[i % 4] for i, b in enumerate(masked)).decode("utf-8")
            payload_in = json.loads(text)
            assert payload_in["method"] == "Network.getAllCookies"

            out = json.dumps({"id": payload_in["id"], "result": {"cookies": [{"name": "ndus", "value": "ok"}]}}).encode("utf-8")
            frame = bytearray([0x81, len(out)]) + out
            conn.sendall(bytes(frame))

    t = threading.Thread(target=server_worker, daemon=True)
    t.start()
    try:
        res = cdp_call(f"ws://127.0.0.1:{port}/devtools/page/1", "Network.getAllCookies")
        assert res["cookies"][0]["name"] == "ndus"
        assert res["cookies"][0]["value"] == "ok"
    finally:
        srv.close()
