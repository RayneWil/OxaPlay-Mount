"""Integration tests for LocalWebDAVBridge using real HTTP requests."""

from __future__ import annotations

import io
import time
from typing import Iterator

import pytest
import requests

from oxaplay_mount.terabox_client import TeraBoxItem, TeraBoxQuota
from oxaplay_mount.webdav_bridge import LocalWebDAVBridge


class FakeTeraBoxClient:
    """In-memory TeraBoxClient fake for end-to-end WebDAV HTTP testing."""

    def __init__(self) -> None:
        self.dirs: set[str] = {"/", "/Videos"}
        self.files: dict[str, bytes] = {
            "/readme.txt": b"Hello OxaPlay Mount!",
            "/Videos/clip.bin": b"0123456789ABCDEF",
        }

    def get_quota(self, use_cache: bool = False) -> TeraBoxQuota:
        return TeraBoxQuota(total=1099511627776, used=107374182400, free=992137445376)

    def list_dir(self, remote_path: str, use_cache: bool = True) -> list[TeraBoxItem]:
        prefix = remote_path.rstrip("/")
        now = time.time()
        items: list[TeraBoxItem] = []

        for d in sorted(self.dirs):
            if d == "/":
                continue
            parent = "/" if "/" not in d.lstrip("/") else "/" + d.lstrip("/").rsplit("/", 1)[0]
            if parent == (prefix or "/"):
                items.append(
                    TeraBoxItem(
                        fs_id=abs(hash(d)) % 100000,
                        path=d,
                        name=d.rsplit("/", 1)[-1],
                        is_dir=True,
                        size=0,
                        mtime=now,
                        ctime=now,
                    )
                )

        for fpath, content in sorted(self.files.items()):
            parent = "/" if "/" not in fpath.lstrip("/") else "/" + fpath.lstrip("/").rsplit("/", 1)[0]
            if parent == (prefix or "/"):
                items.append(
                    TeraBoxItem(
                        fs_id=abs(hash(fpath)) % 100000,
                        path=fpath,
                        name=fpath.rsplit("/", 1)[-1],
                        is_dir=False,
                        size=len(content),
                        mtime=now,
                        ctime=now,
                    )
                )
        return items

    def get_item(self, remote_path: str) -> TeraBoxItem | None:
        norm = "/" + remote_path.lstrip("/")
        if norm != "/":
            norm = norm.rstrip("/")
        now = time.time()
        if norm in self.dirs:
            return TeraBoxItem(fs_id=1, path=norm, name=norm.rsplit("/", 1)[-1] or "/", is_dir=True, size=0, mtime=now, ctime=now)
        if norm in self.files:
            return TeraBoxItem(
                fs_id=2,
                path=norm,
                name=norm.rsplit("/", 1)[-1],
                is_dir=False,
                size=len(self.files[norm]),
                mtime=now,
                ctime=now,
            )
        return None

    def open_download_stream(self, item: TeraBoxItem, start: int = 0, end: int | None = None) -> requests.Response:
        data = self.files[item.path]
        slice_data = data[start:] if end is None else data[start : end + 1]
        resp = requests.Response()
        resp.status_code = 206 if (start > 0 or end is not None) else 200
        resp._content = slice_data
        resp.raw = io.BytesIO(slice_data)
        resp.iter_content = lambda chunk_size=65536: iter([slice_data[i : i + chunk_size] for i in range(0, len(slice_data), chunk_size)])  # type: ignore[method-assign]
        return resp

    def create_dir(self, remote_path: str) -> None:
        self.dirs.add("/" + remote_path.strip("/"))

    def upload_stream(self, remote_path: str, stream: io.BufferedReader, total_size: int | None = None) -> None:
        self.files["/" + remote_path.strip("/")] = stream.read()

    def begin_streaming_upload(self, remote_path: str, total_size: int) -> dict:
        return {"path": "/" + remote_path.strip("/"), "parts": {}}

    def upload_streaming_chunk(self, state: dict, partseq: int, chunk: bytes) -> str:
        state["parts"][partseq] = chunk
        return "md5"

    def finish_streaming_upload(self, state: dict, block_md5s: list[str]) -> None:
        ordered = b"".join(state["parts"][i] for i in sorted(state["parts"].keys()))
        self.files[state["path"]] = ordered

    def delete_path(self, remote_path: str) -> None:
        norm = "/" + remote_path.strip("/")
        self.files.pop(norm, None)
        self.dirs.discard(norm)

    def move_path(self, src_path: str, dst_path: str) -> None:
        src = "/" + src_path.strip("/")
        dst = "/" + dst_path.strip("/")
        if src in self.files:
            self.files[dst] = self.files.pop(src)
        elif src in self.dirs:
            self.dirs.discard(src)
            self.dirs.add(dst)


@pytest.fixture()
def bridge_url() -> Iterator[tuple[str, tuple[str, str], FakeTeraBoxClient]]:
    fake = FakeTeraBoxClient()
    bridge = LocalWebDAVBridge(fake, username="oxaplay", password="secret")  # type: ignore[arg-type]
    url = bridge.start()
    try:
        yield url, ("oxaplay", "secret"), fake
    finally:
        bridge.stop()


def test_webdav_propfind_get_range_put_mkcol_move_delete(
    bridge_url: tuple[str, tuple[str, str], FakeTeraBoxClient],
) -> None:
    url, auth, fake = bridge_url

    # Unauthorized request must return 401
    unauth = requests.request("PROPFIND", f"{url}/", headers={"Depth": "1"})
    assert unauth.status_code == 401

    # PROPFIND root includes real quota properties (TB instead of fake PB)
    prop = requests.request("PROPFIND", f"{url}/", auth=auth, headers={"Depth": "1"})
    assert prop.status_code == 207
    assert "readme.txt" in prop.text
    assert "Videos" in prop.text

    quota_prop = requests.request(
        "PROPFIND",
        f"{url}/",
        auth=auth,
        headers={"Depth": "0"},
        data='<?xml version="1.0"?><D:propfind xmlns:D="DAV:"><D:prop><D:quota-available-bytes/><D:quota-used-bytes/></D:prop></D:propfind>',
    )
    assert quota_prop.status_code == 207
    assert "992137445376" in quota_prop.text
    assert "107374182400" in quota_prop.text

    # GET full file
    get_full = requests.get(f"{url}/readme.txt", auth=auth)
    assert get_full.status_code == 200
    assert get_full.content == b"Hello OxaPlay Mount!"

    # GET with HTTP Range (streaming seek)
    get_range = requests.get(f"{url}/Videos/clip.bin", auth=auth, headers={"Range": "bytes=4-9"})
    assert get_range.status_code == 206
    assert get_range.content == b"456789"

    # MKCOL new folder
    mkcol = requests.request("MKCOL", f"{url}/Docs", auth=auth)
    assert mkcol.status_code in (200, 201)
    assert "/Docs" in fake.dirs

    # PUT new file
    put_resp = requests.put(f"{url}/Docs/note.txt", auth=auth, data=b"uploaded payload")
    assert put_resp.status_code in (200, 201, 204)
    assert fake.files["/Docs/note.txt"] == b"uploaded payload"

    # MOVE / rename file
    mv_resp = requests.request(
        "MOVE",
        f"{url}/Docs/note.txt",
        auth=auth,
        headers={"Destination": f"{url}/Docs/note2.txt"},
    )
    assert mv_resp.status_code in (200, 201, 204)
    assert "/Docs/note2.txt" in fake.files

    # DELETE file
    del_resp = requests.delete(f"{url}/Docs/note2.txt", auth=auth)
    assert del_resp.status_code in (200, 204)
    assert "/Docs/note2.txt" not in fake.files
