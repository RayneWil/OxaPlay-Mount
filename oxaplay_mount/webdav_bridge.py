"""Local WSGI WebDAV bridge exposing TeraBoxClient to Rclone."""

from __future__ import annotations

import io
import mimetypes
import posixpath
import socket
import tempfile
import threading
import time
from concurrent.futures import Future, ThreadPoolExecutor
from typing import Any

from cheroot import wsgi
from wsgidav.dav_error import HTTP_FORBIDDEN, HTTP_NOT_FOUND, DAVError
from wsgidav.dav_provider import DAVCollection, DAVNonCollection, DAVProvider
from wsgidav.wsgidav_app import WsgiDAVApp

from oxaplay_mount.terabox_client import TeraBoxClient, TeraBoxItem


class _SeekableTeraBoxStream(io.RawIOBase):
    """Seekable, chunk-streamed reader backed by HTTP Range requests to TeraBox."""

    def __init__(self, client: TeraBoxClient, item: TeraBoxItem) -> None:
        super().__init__()
        self._client = client
        self._item = item
        self._pos = 0
        self._resp = None
        self._raw_iter = None
        self._buf = bytearray()

    def readable(self) -> bool:
        return True

    def seekable(self) -> bool:
        return True

    def tell(self) -> int:
        return self._pos

    def _close_stream(self) -> None:
        if self._resp is not None:
            try:
                self._resp.close()
            except Exception:
                pass
            self._resp = None
            self._raw_iter = None
        self._buf.clear()

    def seek(self, offset: int, whence: int = io.SEEK_SET) -> int:
        if whence == io.SEEK_SET:
            target = offset
        elif whence == io.SEEK_CUR:
            target = self._pos + offset
        elif whence == io.SEEK_END:
            target = self._item.size + offset
        else:
            raise ValueError(f"Unsupported whence: {whence}")

        target = max(0, min(target, self._item.size))
        if target != self._pos:
            self._close_stream()
            self._pos = target
        return self._pos

    def _ensure_open(self) -> None:
        if self._resp is None and self._pos < self._item.size:
            self._resp = self._client.open_download_stream(self._item, start=self._pos)
            self._raw_iter = self._resp.iter_content(chunk_size=65536)

    def read(self, size: int = -1) -> bytes:
        if self._pos >= self._item.size or size == 0:
            return b""

        if size < 0:
            chunks = [bytes(self._buf)]
            self._buf.clear()
            self._ensure_open()
            if self._raw_iter is not None:
                for chunk in self._raw_iter:
                    if chunk:
                        chunks.append(chunk)
            data = b"".join(chunks)
            self._pos += len(data)
            return data

        while len(self._buf) < size and self._pos + len(self._buf) < self._item.size:
            self._ensure_open()
            if self._raw_iter is None:
                break
            try:
                chunk = next(self._raw_iter)
            except StopIteration:
                break
            if chunk:
                self._buf.extend(chunk)

        take = min(size, len(self._buf))
        out = bytes(self._buf[:take])
        del self._buf[:take]
        self._pos += len(out)
        return out

    def close(self) -> None:
        self._close_stream()
        super().close()


class _DirectStreamingUploadWriter:
    """Streams WebDAV PUT bytes directly to TeraBox in parallel 4 MiB chunks with zero temp disk file."""

    CHUNK_SIZE = 4 * 1024 * 1024

    def __init__(self, client: TeraBoxClient, path: str, total_size: int) -> None:
        self.client = client
        self.path = path
        self.total_size = total_size
        self._state = client.begin_streaming_upload(path, total_size)
        self._buf = bytearray()
        self._partseq = 0
        self._pool = ThreadPoolExecutor(max_workers=4)
        self._sema = threading.Semaphore(4)
        self._futures: list[Future[str]] = []

    def _submit_chunk(self, chunk: bytes) -> None:
        partseq = self._partseq
        self._partseq += 1
        self._sema.acquire()

        def task() -> str:
            try:
                return self.client.upload_streaming_chunk(self._state, partseq, chunk)
            finally:
                self._sema.release()

        self._futures.append(self._pool.submit(task))

    def write(self, data: bytes) -> int:
        if not data:
            return 0
        self._buf.extend(data)
        while len(self._buf) >= self.CHUNK_SIZE:
            chunk = bytes(self._buf[: self.CHUNK_SIZE])
            del self._buf[: self.CHUNK_SIZE]
            self._submit_chunk(chunk)
        return len(data)

    def close(self) -> None:
        return

    def finalize(self, with_errors: bool) -> None:
        try:
            if not with_errors:
                if self._buf or self._partseq == 0:
                    tail = bytes(self._buf)
                    self._buf.clear()
                    self._submit_chunk(tail)
                block_md5s = [fut.result() for fut in self._futures]
                self.client.finish_streaming_upload(self._state, block_md5s)
        finally:
            self._buf.clear()
            self._pool.shutdown(wait=True)


class _UploadBufferWrapper:
    """Fallback upload buffer when Content-Length is unavailable."""

    def __init__(self) -> None:
        self.file = tempfile.SpooledTemporaryFile(max_size=8 * 1024 * 1024)

    def write(self, data: bytes) -> int:
        return self.file.write(data)

    def close(self) -> None:
        return

    def finalize_and_close(self) -> None:
        self.file.close()


class TeraBoxFileResource(DAVNonCollection):
    """WebDAV file resource mapped to a TeraBox file."""

    def __init__(
        self,
        path: str,
        environ: dict[str, Any],
        client: TeraBoxClient,
        item: TeraBoxItem | None,
    ) -> None:
        super().__init__(path, environ)
        self.client = client
        self.item = item
        self._upload_wrapper: _UploadBufferWrapper | _DirectStreamingUploadWriter | None = None

    def get_content_length(self) -> int:
        return self.item.size if self.item else 0

    def get_content_type(self) -> str:
        guessed, _ = mimetypes.guess_type(self.path)
        return guessed or "application/octet-stream"

    def get_creation_date(self) -> float:
        return self.item.ctime if self.item else time.time()

    def get_last_modified(self) -> float:
        return self.item.mtime if self.item else time.time()

    def support_etag(self) -> bool:
        return bool(self.item and (self.item.md5 or self.item.fs_id))

    def get_etag(self) -> str | None:
        if not self.item:
            return None
        return self.item.md5 or f"{self.item.fs_id}-{int(self.item.mtime)}"

    def support_ranges(self) -> bool:
        return True

    def get_content(self) -> _SeekableTeraBoxStream:
        if not self.item:
            raise DAVError(HTTP_NOT_FOUND)
        return _SeekableTeraBoxStream(self.client, self.item)

    def begin_write(self, *, content_type: str | None = None) -> _UploadBufferWrapper | _DirectStreamingUploadWriter:
        raw_len = self.environ.get("CONTENT_LENGTH")
        if raw_len not in (None, "") and hasattr(self.client, "begin_streaming_upload"):
            try:
                total_size = int(raw_len)
                if total_size >= 0:
                    self._upload_wrapper = _DirectStreamingUploadWriter(self.client, self.path, total_size)
                    return self._upload_wrapper
            except (TypeError, ValueError):
                pass
        self._upload_wrapper = _UploadBufferWrapper()
        return self._upload_wrapper

    def end_write(self, *, with_errors: bool) -> None:
        if self._upload_wrapper is None:
            return
        if isinstance(self._upload_wrapper, _DirectStreamingUploadWriter):
            try:
                self._upload_wrapper.finalize(with_errors)
                if not with_errors:
                    self.item = self.client.get_item(self.path)
            finally:
                self._upload_wrapper = None
            return
        try:
            if not with_errors:
                buf = self._upload_wrapper.file
                buf.seek(0, io.SEEK_END)
                size = buf.tell()
                buf.seek(0)
                self.client.upload_stream(self.path, buf, total_size=size)
                self.item = self.client.get_item(self.path)
        finally:
            self._upload_wrapper.finalize_and_close()
            self._upload_wrapper = None

    def delete(self) -> None:
        self.client.delete_path(self.path)

    def support_recursive_delete(self) -> bool:
        return False

    def handle_move(self, dest_path: str) -> bool:
        self.client.move_path(self.path, dest_path)
        return True

    def copy_move_single(self, dest_path: str, *, is_move: bool) -> bool:
        if is_move:
            self.client.move_path(self.path, dest_path)
            return True
        raise DAVError(HTTP_FORBIDDEN)


class TeraBoxFolderResource(DAVCollection):
    """WebDAV directory resource mapped to a TeraBox folder."""

    def __init__(
        self,
        path: str,
        environ: dict[str, Any],
        client: TeraBoxClient,
        item: TeraBoxItem | None,
    ) -> None:
        super().__init__(path, environ)
        self.client = client
        self.item = item

    def get_creation_date(self) -> float:
        return self.item.ctime if self.item else time.time()

    def get_last_modified(self) -> float:
        return self.item.mtime if self.item else time.time()

    def get_used_bytes(self) -> int | None:
        if self.path != "/":
            return None
        try:
            return int(self.client.get_quota(use_cache=True).used)
        except Exception:
            return None

    def get_available_bytes(self) -> int | None:
        if self.path != "/":
            return None
        try:
            return int(self.client.get_quota(use_cache=True).free)
        except Exception:
            return None

    def get_member_names(self) -> list[str]:
        return [entry.name for entry in self.client.list_dir(self.path)]

    def get_member(self, name: str) -> DAVCollection | DAVNonCollection | None:
        child_path = posixpath.join(self.path.rstrip("/") or "/", name)
        if not child_path.startswith("/"):
            child_path = "/" + child_path
        for entry in self.client.list_dir(self.path):
            if entry.name == name:
                if entry.is_dir:
                    return TeraBoxFolderResource(child_path, self.environ, self.client, entry)
                return TeraBoxFileResource(child_path, self.environ, self.client, entry)
        return None

    def create_empty_resource(self, name: str) -> TeraBoxFileResource:
        child_path = posixpath.join(self.path.rstrip("/") or "/", name)
        if not child_path.startswith("/"):
            child_path = "/" + child_path
        return TeraBoxFileResource(child_path, self.environ, self.client, None)

    def create_collection(self, name: str) -> None:
        child_path = posixpath.join(self.path.rstrip("/") or "/", name)
        if not child_path.startswith("/"):
            child_path = "/" + child_path
        self.client.create_dir(child_path)

    def delete(self) -> None:
        if self.path == "/":
            raise DAVError(HTTP_FORBIDDEN)
        self.client.delete_path(self.path)

    def support_recursive_delete(self) -> bool:
        return True

    def handle_move(self, dest_path: str) -> bool:
        self.client.move_path(self.path, dest_path)
        return True

    def copy_move_single(self, dest_path: str, *, is_move: bool) -> bool:
        if is_move:
            self.client.move_path(self.path, dest_path)
            return True
        raise DAVError(HTTP_FORBIDDEN)


class TeraBoxDAVProvider(DAVProvider):
    """WsgiDAV provider routing requests to a TeraBoxClient."""

    def __init__(self, client: TeraBoxClient) -> None:
        super().__init__()
        self.client = client

    def get_resource_inst(self, path: str, environ: dict[str, Any]) -> Any:
        item = self.client.get_item(path)
        if item is None:
            return None
        if item.is_dir:
            return TeraBoxFolderResource(item.path, environ, self.client, item)
        return TeraBoxFileResource(item.path, environ, self.client, item)


def _find_free_localhost_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


class LocalWebDAVBridge:
    """Manages an in-process localhost WebDAV server for a TeraBox drive."""

    def __init__(self, client: TeraBoxClient, username: str, password: str) -> None:
        self.client = client
        self.username = username
        self.password = password
        self.port = _find_free_localhost_port()
        self._server: wsgi.Server | None = None
        self._thread: threading.Thread | None = None

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def start(self) -> str:
        """Start the local Cheroot + WsgiDAV server on 127.0.0.1."""
        if self._server is not None:
            return self.url

        config = {
            "host": "127.0.0.1",
            "port": self.port,
            "provider_mapping": {"/": TeraBoxDAVProvider(self.client)},
            "simple_dc": {
                "user_mapping": {
                    "*": {
                        self.username: {
                            "password": self.password,
                        }
                    }
                }
            },
            "http_authenticator": {
                "domain_controller": None,
                "accept_basic": True,
                "accept_digest": False,
                "default_to_digest": False,
            },
            "verbose": 0,
            "logging": {"enable_loggers": []},
            "dir_browser": {"enable": False},
        }
        app = WsgiDAVApp(config)
        self._server = wsgi.Server(("127.0.0.1", self.port), app, numthreads=32)
        self._thread = threading.Thread(target=self._server.start, daemon=True)
        self._thread.start()

        # Wait briefly until socket is ready
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            try:
                with socket.create_connection(("127.0.0.1", self.port), timeout=0.2):
                    break
            except OSError:
                time.sleep(0.05)
        return self.url

    def stop(self) -> None:
        """Stop the local WebDAV server."""
        if self._server is not None:
            try:
                self._server.stop()
            except Exception:
                pass
            self._server = None
        if self._thread is not None:
            self._thread.join(timeout=2.0)
            self._thread = None
