"""一个够用的本地 S3 兼容服务，给测试和演示用。

只实现对象存储最常用的几个动作：PUT / GET / HEAD / DELETE 和
ListObjectsV2（list-type=2）。不校验签名，但要求带 Authorization 头，
方便确认客户端确实在走 SigV4 流程。

用法：

    python tools/s3_mock.py --port 9010 --root /tmp/s3-mock
    NEST_BLOB_BACKEND=s3 NEST_S3_ENDPOINT=http://127.0.0.1:9010 \
      NEST_S3_BUCKET=nest NEST_S3_ACCESS_KEY=test NEST_S3_SECRET_KEY=test \
      nest upload docs/a.md docs/a.md
"""

from __future__ import annotations

import argparse
import html
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Tuple
from urllib.parse import parse_qs, unquote, urlparse


class MockS3:
    def __init__(self, root: Path, bucket: str = "nest"):
        self.root = Path(root)
        self.bucket = bucket
        self.root.mkdir(parents=True, exist_ok=True)
        self.lock = threading.Lock()
        self.requests = 0

    def path_for(self, key: str) -> Path:
        safe = Path(*[part for part in key.split("/") if part not in ("", ".", "..")])
        return self.root / safe

    def keys(self, prefix: str = "") -> list:
        found = []
        for item in self.root.rglob("*"):
            if item.is_file():
                rel = item.relative_to(self.root).as_posix()
                if rel.startswith(prefix):
                    found.append((rel, item.stat().st_size))
        return sorted(found)


class Handler(BaseHTTPRequestHandler):
    server_version = "MockS3/1.0"

    def log_message(self, fmt, *args):  # noqa: D401 - 安静点
        return

    @property
    def store(self) -> MockS3:
        return self.server.store  # type: ignore[attr-defined]

    def _authorized(self) -> bool:
        return bool(self.headers.get("Authorization", "").startswith("AWS4-HMAC-SHA256"))

    def _split(self) -> Tuple[str, str, dict]:
        parsed = urlparse(self.path)
        parts = [unquote(part) for part in parsed.path.split("/") if part]
        bucket = parts[0] if parts else ""
        key = "/".join(parts[1:])
        return bucket, key, parse_qs(parsed.query)

    def _reply(self, status: int, body: bytes = b"", content_type: str = "application/xml") -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if body and self.command != "HEAD":
            self.wfile.write(body)

    def do_PUT(self):
        if not self._authorized():
            return self._reply(403, b"<Error><Code>AccessDenied</Code></Error>")
        bucket, key, _query = self._split()
        if not key:
            return self._reply(400, b"<Error><Code>MissingKey</Code></Error>")
        length = int(self.headers.get("Content-Length") or 0)
        data = self.rfile.read(length) if length else b""
        target = self.store.path_for(key)
        target.parent.mkdir(parents=True, exist_ok=True)
        with self.store.lock:
            target.write_bytes(data)
            self.store.requests += 1
        self._reply(200, b"", "text/plain")

    def do_GET(self):
        bucket, key, query = self._split()
        if not key and query.get("list-type"):
            if not self._authorized():
                return self._reply(403, b"<Error><Code>AccessDenied</Code></Error>")
            prefix = (query.get("prefix") or [""])[0]
            items = self.store.keys(prefix)
            xml = ['<?xml version="1.0" encoding="UTF-8"?>', "<ListBucketResult>"]
            xml.append("<KeyCount>%d</KeyCount>" % len(items))
            for name, size in items:
                xml.append("<Contents><Key>%s</Key><Size>%d</Size></Contents>" % (html.escape(name), size))
            xml.append("<IsTruncated>false</IsTruncated></ListBucketResult>")
            return self._reply(200, "".join(xml).encode("utf-8"))
        target = self.store.path_for(key)
        if not target.exists():
            return self._reply(404, b"<Error><Code>NoSuchKey</Code></Error>")
        data = target.read_bytes()
        self.store.requests += 1
        self._reply(200, data, "application/octet-stream")

    def do_HEAD(self):
        _bucket, key, _query = self._split()
        target = self.store.path_for(key)
        if not target.exists():
            return self._reply(404)
        self.send_response(200)
        self.send_header("Content-Length", str(target.stat().st_size))
        self.end_headers()

    def do_DELETE(self):
        if not self._authorized():
            return self._reply(403, b"<Error><Code>AccessDenied</Code></Error>")
        _bucket, key, _query = self._split()
        target = self.store.path_for(key)
        if target.exists():
            target.unlink()
        self._reply(204)


def start(root: Path, port: int = 0, bucket: str = "nest"):
    server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    server.store = MockS3(Path(root), bucket)  # type: ignore[attr-defined]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, thread


def main() -> int:
    parser = argparse.ArgumentParser(description="本地 S3 兼容 mock")
    parser.add_argument("--root", default="/tmp/s3-mock")
    parser.add_argument("--port", type=int, default=9010)
    parser.add_argument("--bucket", default="nest")
    args = parser.parse_args()
    server, _thread = start(Path(args.root), args.port, args.bucket)
    print("mock s3 在 http://127.0.0.1:%d，bucket=%s，root=%s" % (server.server_address[1], args.bucket, args.root))
    try:
        threading.Event().wait()
    except KeyboardInterrupt:
        server.shutdown()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
