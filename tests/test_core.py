"""Unit tests for config, DPAPI protection, TeraBoxClient, and MountManager."""

from __future__ import annotations

import io
import json
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from oxaplay_mount.config import AppSettings, ConfigManager, DriveProfile
from oxaplay_mount.mount_manager import MountManager
from oxaplay_mount.terabox_client import (
    TeraBoxAuthError,
    TeraBoxClient,
    TeraBoxItem,
    _extract_js_token,
)


def test_config_roundtrip_and_dpapi_encryption(tmp_path: Path) -> None:
    cfg_path = tmp_path / "config.json"
    cm = ConfigManager(config_path=cfg_path)
    profile = DriveProfile(
        id="tb01",
        name="Personal TeraBox",
        provider="terabox",
        drive_letter="T",
        terabox_auth_mode="browser",
        terabox_cookie="ndus=super_secret_cookie_value",
        terabox_js_token="ABC123TOKEN",
        auto_mount=True,
    )
    cm.upsert_drive(profile)
    cm.settings.vfs_cache_max_size = "25G"
    cm.save()

    raw_text = cfg_path.read_text(encoding="utf-8")
    assert "super_secret_cookie_value" not in raw_text
    assert "dpapi:" in raw_text

    reloaded = ConfigManager(config_path=cfg_path)
    assert reloaded.settings.vfs_cache_max_size == "25G"
    loaded_drive = reloaded.get_drive("tb01")
    assert loaded_drive is not None
    assert loaded_drive.terabox_cookie == "ndus=super_secret_cookie_value"
    assert loaded_drive.terabox_js_token == "ABC123TOKEN"
    assert loaded_drive.is_authenticated() is True


def test_extract_js_token_variants() -> None:
    html1 = '<script>eval(decodeURIComponent("fn%28%22XYZ987ABC%22%29"))</script>'
    html2 = '<script>window.jsToken="TOKEN_VALUE_42";</script>'
    assert _extract_js_token(html1) == "XYZ987ABC"
    assert _extract_js_token(html2) == "TOKEN_VALUE_42"


def test_terabox_client_web_list_quota_and_auth_refresh() -> None:
    client = TeraBoxClient(auth_mode="browser", cookie="ndus=abc")

    mock_session = MagicMock()
    main_resp = MagicMock(status_code=200, text='fn%28%22FRESH_JS_TOKEN%22%29')
    quota_resp = MagicMock()
    quota_resp.json.return_value = {"errno": 0, "total": 1099511627776, "used": 2147483648}
    list_resp = MagicMock()
    list_resp.json.return_value = {
        "errno": 0,
        "list": [
            {
                "fs_id": 101,
                "path": "/Movies",
                "server_filename": "Movies",
                "isdir": 1,
                "size": 0,
                "server_mtime": 1700000000,
                "server_ctime": 1700000000,
            },
            {
                "fs_id": 102,
                "path": "/sample.mp4",
                "server_filename": "sample.mp4",
                "isdir": 0,
                "size": 102400,
                "server_mtime": 1700000100,
                "server_ctime": 1700000100,
                "md5": "deadbeef",
            },
        ],
    }

    mock_session.get.side_effect = [main_resp, quota_resp, list_resp]
    client.session = mock_session

    quota = client.get_quota()
    assert quota.total == 1099511627776
    assert quota.used == 2147483648
    assert client.js_token == "FRESH_JS_TOKEN"

    items = client.list_dir("/")
    assert len(items) == 2
    assert items[0].is_dir is True
    assert items[1].name == "sample.mp4"
    assert items[1].size == 102400


def test_terabox_client_updates_domain_on_redirect_and_blocks_login_redirect() -> None:
    client = TeraBoxClient(auth_mode="browser", domain="https://www.1024tera.com", cookie="ndus=abc")
    mock_session = MagicMock()
    mock_session.headers = {}
    redirected_main = MagicMock(
        status_code=200,
        url="https://dm.1024terabox.com/main?category=all",
        text='fn%28%22REDIRECTED_JS_TOKEN%22%29',
    )
    mock_session.get.return_value = redirected_main
    client.session = mock_session

    tok = client.refresh_web_tokens()
    assert tok == "REDIRECTED_JS_TOKEN"
    assert client.domain == "https://dm.1024terabox.com"
    assert client.session.headers["Referer"] == "https://dm.1024terabox.com/main"

    login_redirect = MagicMock(
        status_code=200,
        url="https://www.1024terabox.com/login",
        text='fn%28%22SOME_TOKEN%22%29',
    )
    mock_session.get.return_value = login_redirect
    with pytest.raises(TeraBoxAuthError):
        client.refresh_web_tokens()


def test_terabox_client_raises_auth_error_when_verification_required() -> None:
    client = TeraBoxClient(auth_mode="browser", cookie="ndus=expired")
    mock_session = MagicMock()
    mock_session.get.return_value = MagicMock(status_code=200, text="<html>captcha required</html>")
    client.session = mock_session

    with pytest.raises(TeraBoxAuthError):
        client.get_quota()


def test_terabox_official_oauth_list_and_upload() -> None:
    client = TeraBoxClient(
        auth_mode="official_oauth",
        access_token="tok_123",
        api_domain="https://d.terabox.com",
        upload_domain="https://c-jp.terabox.com",
    )
    mock_session = MagicMock()
    pre_resp = MagicMock()
    pre_resp.json.return_value = {"errno": 0, "uploadid": "up_999"}
    chunk_resp = MagicMock()
    chunk_resp.json.return_value = {"md5": "098f6bcd4621d373cade4e832627b4f6"}
    create_resp = MagicMock()
    create_resp.json.return_value = {"errno": 0, "fs_id": 555}

    mock_session.request.side_effect = [pre_resp, create_resp]
    mock_session.post.return_value = chunk_resp
    client.session = mock_session

    client.upload_stream("/hello.txt", io.BytesIO(b"test"), total_size=4)
    assert mock_session.request.call_count == 2
    assert mock_session.post.call_count == 1


def test_mount_manager_builds_expected_rclone_command(tmp_path: Path) -> None:
    cm = ConfigManager(config_path=tmp_path / "config.json")
    mm = MountManager(cm)
    profile = DriveProfile(name="OxaDrive", provider="gdrive", drive_letter="g", rclone_remote="gdrive_1")
    settings = AppSettings(vfs_cache_mode="minimal", vfs_cache_max_size="2G", vfs_cache_max_age="10s", network_mode=True)

    cmd = mm.build_mount_command(r"C:\bin\rclone.exe", "gdrive_1:", profile, settings)
    assert cmd[0] == r"C:\bin\rclone.exe"
    assert "mount" in cmd
    assert "gdrive_1:" in cmd
    assert "G:" in cmd
    assert "--cache-dir" in cmd
    assert "--vfs-cache-mode" in cmd
    assert "minimal" in cmd
    assert "--vfs-cache-max-age" in cmd
    assert "10s" in cmd
    assert "--transfers" in cmd
    assert "4" in cmd
    assert "--network-mode" in cmd
    assert "--no-console" in cmd


def test_config_migrates_v1_heavy_cache_defaults(tmp_path: Path) -> None:
    cfg_path = tmp_path / "config.json"
    cfg_path.write_text(
        json.dumps({"settings": {"vfs_cache_mode": "full", "vfs_cache_max_size": "10G"}, "drives": []}),
        encoding="utf-8",
    )
    cm = ConfigManager(config_path=cfg_path)
    assert cm.settings.vfs_cache_mode == "minimal"
    assert cm.settings.vfs_cache_max_size == "2G"
    assert cm.settings.vfs_cache_max_age == "10s"
    assert cm.settings.auto_clear_cache_on_unmount is True
    assert cm.settings.settings_schema == 5


def test_mount_manager_clear_cache_frees_disk_space_and_preserves_dirty_uploads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cache_root = tmp_path / "localdata"
    vfs_dir = cache_root / "vfs_cache" / "vfs"
    meta_dir = cache_root / "vfs_cache" / "vfsMeta"
    vfs_dir.mkdir(parents=True)
    meta_dir.mkdir(parents=True)

    clean_movie = vfs_dir / "watched.mkv"
    clean_movie.write_bytes(b"x" * 4096)
    (meta_dir / "watched.mkv").write_text(json.dumps({"Dirty": False}), encoding="utf-8")

    pending_movie = vfs_dir / "uploading.mkv"
    pending_movie.write_bytes(b"y" * 2048)
    (meta_dir / "uploading.mkv").write_text(json.dumps({"Dirty": True}), encoding="utf-8")

    monkeypatch.setattr("oxaplay_mount.mount_manager.get_local_data_dir", lambda: cache_root)
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "empty_local"))

    cm = ConfigManager(config_path=tmp_path / "config.json")
    mm = MountManager(cm)
    assert mm.get_pending_uploads() == ["uploading.mkv"]
    assert mm.get_cache_usage_bytes() > 4096

    freed = mm.clear_cache()
    assert freed == 4096
    assert not clean_movie.exists()
    assert pending_movie.exists()
    assert (meta_dir / "uploading.mkv").exists()

    force_freed = mm.clear_cache(include_dirty=True)
    assert force_freed == 2048
    assert not pending_movie.exists()
    assert not (meta_dir / "uploading.mkv").exists()


def test_mount_manager_obscure_passes_double_dash_for_hyphen_passwords(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cm = ConfigManager(config_path=tmp_path / "config.json")
    mm = MountManager(cm)
    seen_cmd: list[str] = []

    class _FakeProc:
        returncode = 0
        stdout = "OBSCURED\n"
        stderr = ""

    def fake_run(cmd, **_kwargs):
        seen_cmd.extend(cmd)
        return _FakeProc()

    monkeypatch.setattr("oxaplay_mount.mount_manager.subprocess.run", fake_run)
    out = mm._obscure_password(r"C:\bin\rclone.exe", "-3abc")
    assert out == "OBSCURED"
    assert seen_cmd == [r"C:\bin\rclone.exe", "obscure", "--", "-3abc"]


def test_terabox_web_upload_resolves_domain_matching_upload_host() -> None:
    client = TeraBoxClient(auth_mode="browser", domain="https://dm.1024terabox.com", cookie="ndus=abc", js_token="JT")
    client.bdstoken = "BDS1"
    mock_session = MagicMock()
    loc_resp = MagicMock()
    loc_resp.json.return_value = {"host": "kul-cdata.1024terabox.com"}
    mock_session.get.return_value = loc_resp
    pre_resp = MagicMock()
    pre_resp.json.return_value = {"errno": 0, "uploadid": "up_web_1"}
    chunk_resp = MagicMock()
    chunk_resp.json.return_value = {"md5": "098f6bcd4621d373cade4e832627b4f6"}
    create_resp = MagicMock()
    create_resp.json.return_value = {"errno": 0, "fs_id": 888}

    mock_session.post.side_effect = [pre_resp, chunk_resp, create_resp]
    client.session = mock_session

    client.upload_stream("/Movies/test.bin", io.BytesIO(b"test"), total_size=4)
    assert client.upload_domain == "https://kul-cdata.1024terabox.com"
    superfile_call_url = mock_session.post.call_args_list[1].args[0]
    assert superfile_call_url.startswith("https://kul-cdata.1024terabox.com/")


def test_terabox_parallel_chunked_upload_with_progress() -> None:
    import hashlib
    import threading

    client = TeraBoxClient(
        auth_mode="browser",
        domain="https://dm.1024terabox.com",
        cookie="ndus=abc",
        js_token="JT",
        upload_domain="https://c-jp.1024terabox.com",
    )

    seen_parts: list[str] = []
    lock = threading.Lock()
    progress_events: list[tuple[int, int]] = []

    def fake_web_post(path: str, params=None, data=None, retry_auth=True):
        if path == "/api/precreate":
            return {"errno": 0, "uploadid": "up_parallel"}
        if path == "/api/create":
            return {"errno": 0, "fs_id": 999}
        raise AssertionError(path)

    def fake_chunk_upload(url: str, params: dict, filename: str, chunk: bytes, retries: int = 2) -> dict:
        with lock:
            seen_parts.append(str(params["partseq"]))
        return {"md5": hashlib.md5(chunk).hexdigest()}

    client._web_post = fake_web_post  # type: ignore[method-assign]
    client._upload_single_chunk = fake_chunk_upload  # type: ignore[method-assign]

    payload = b"A" * (9 * 1024 * 1024)  # 9 MiB -> 3 chunks (4 + 4 + 1)
    client.upload_stream(
        "/Movies/big.mkv",
        io.BytesIO(payload),
        total_size=len(payload),
        max_workers=4,
        progress_cb=lambda done, total: progress_events.append((done, total)),
    )
    assert sorted(seen_parts) == ["0", "1", "2"]
    assert progress_events[-1] == (3, 3)
