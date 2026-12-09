"""Tests for the Open-Chrome Extension HTTP bridge."""

from __future__ import annotations

import threading
import time
import urllib.parse
from pathlib import Path
from unittest.mock import patch

import requests

from oxaplay_mount.chrome_extension_bridge import (
    ensure_extension_folder,
    run_open_chrome_extension_login,
)


def test_ensure_extension_folder_copies_manifest_and_scripts(tmp_path: Path) -> None:
    with patch("oxaplay_mount.chrome_extension_bridge.get_local_data_dir", return_value=tmp_path):
        dest = ensure_extension_folder()
    assert (dest / "manifest.json").is_file()
    assert (dest / "background.js").is_file()
    assert (dest / "popup.html").is_file()
    assert (dest / "popup.js").is_file()


def test_extension_bridge_receives_callback_and_verifies_session(tmp_path: Path) -> None:
    captured_urls: list[str] = []

    def fake_open(url: str) -> bool:
        captured_urls.append(url)
        return True

    with (
        patch("oxaplay_mount.chrome_extension_bridge.get_local_data_dir", return_value=tmp_path),
        patch("oxaplay_mount.chrome_extension_bridge.webbrowser.open", side_effect=fake_open),
        patch(
            "oxaplay_mount.chrome_extension_bridge.TeraBoxClient.verify_session",
            return_value={"ok": True, "total": 1000, "used": 250, "free": 750, "js_token": "JS123"},
        ),
    ):
        holder: dict = {}

        def runner() -> None:
            holder["res"] = run_open_chrome_extension_login(
                domain="https://dm.1024terabox.com",
                timeout=10,
                open_browser=True,
            )

        t = threading.Thread(target=runner, daemon=True)
        t.start()

        deadline = time.monotonic() + 5.0
        while not captured_urls and time.monotonic() < deadline:
            time.sleep(0.05)

        assert len(captured_urls) == 1
        parsed = urllib.parse.urlparse(captured_urls[0])
        qs = urllib.parse.parse_qs(parsed.query)
        nonce = qs["nonce"][0]
        base = f"{parsed.scheme}://{parsed.netloc}"

        # Connect page renders setup instructions
        page = requests.get(captured_urls[0], timeout=3)
        assert page.status_code == 200
        assert "OxaPlay Mount" in page.text

        # Wrong nonce is rejected
        bad = requests.post(
            f"{base}/callback",
            json={"nonce": "wrong", "cookie": "ndus=abc", "ndus": "abc"},
            timeout=3,
        )
        assert bad.status_code == 403

        # Valid nonce succeeds
        good = requests.post(
            f"{base}/callback",
            json={
                "nonce": nonce,
                "cookie": "ndus=abc",
                "ndus": "abc",
                "domain": "https://dm.1024terabox.com",
            },
            timeout=3,
        )
        assert good.status_code == 200
        t.join(timeout=5)
        assert holder["res"]["ok"] is True
        assert holder["res"]["ndus"] == "abc"
        assert holder["res"]["js_token"] == "JS123"
