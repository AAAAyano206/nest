"""blob 存储后端。

- `local`：每个 blob 一个文件，按 sha 分两级目录（默认）
- `packed`：所有 blob 追加进一个 `blobs.pack`，偏移量记在 SQLite 索引里，
  适合文件很多、想少占 inode 的场景
- `s3`：丢进 S3 / S3 兼容对象存储（MinIO、Ceph、R2、AWS），配置见
  `s3_config_from_env`

用 `NEST_BLOB_BACKEND` 选择。
"""

from __future__ import annotations

import html
import os
import re
import sqlite3
import threading
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path
from typing import List, Optional

from . import s3sign

INDEX_NAME = "blobs.pack.db"
PACK_NAME = "blobs.pack"


class BlobError(RuntimeError):
    """blob 后端出错。"""


class LocalBlobs:
    kind = "local"

    def __init__(self, root: Path):
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)

    def path_for(self, sha: str) -> Path:
        return self.root / sha[:2] / sha[2:4] / sha

    def has(self, sha: str) -> bool:
        return self.path_for(sha).exists()

    def put(self, sha: str, data: bytes) -> None:
        target = self.path_for(sha)
        if target.exists():
            return
        target.parent.mkdir(parents=True, exist_ok=True)
        # 同一进程多线程写同一 blob 时不能用固定临时名，否则 os.replace 会踩空
        tmp = target.with_name("%s.tmp-%d-%s" % (target.name, os.getpid(), uuid.uuid4().hex[:8]))
        try:
            with open(tmp, "wb") as handle:
                handle.write(data)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp, target)
        except FileNotFoundError:
            # 另一个线程已经把它放进去了，内容相同，忽略
            if not target.exists():
                raise
        finally:
            if tmp.exists():
                try:
                    tmp.unlink()
                except OSError:
                    pass

    def get(self, sha: str) -> bytes:
        target = self.path_for(sha)
        if not target.exists():
            raise BlobError("blob 不存在：%s" % sha)
        return target.read_bytes()

    def size(self, sha: str) -> int:
        return self.path_for(sha).stat().st_size

    def list(self) -> List[str]:
        return [item.name for item in self.root.glob("*/*/*") if item.is_file()]

    def stats(self) -> dict:
        files = 0
        total = 0
        for item in self.root.glob("*/*/*"):
            if item.is_file():
                files += 1
                total += item.stat().st_size
        return {"backend": self.kind, "blobs": files, "bytes": total}


class PackedBlobs:
    kind = "packed"

    _lock = threading.Lock()

    def __init__(self, root: Path):
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        self.pack = self.root / PACK_NAME
        self.index = self.root / INDEX_NAME
        self._ensure_index()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.index), timeout=30)
        conn.execute("PRAGMA journal_mode=WAL")
        return conn

    def _ensure_index(self) -> None:
        with self._connect() as conn:
            conn.execute(
                "CREATE TABLE IF NOT EXISTS blob_index ("
                "sha TEXT PRIMARY KEY, offset INTEGER NOT NULL, size INTEGER NOT NULL, "
                "created_at TEXT NOT NULL DEFAULT (datetime('now')))"
            )

    def has(self, sha: str) -> bool:
        conn = self._connect()
        try:
            return conn.execute("SELECT 1 FROM blob_index WHERE sha = ?", (sha,)).fetchone() is not None
        finally:
            conn.close()

    def put(self, sha: str, data: bytes) -> None:
        with self._lock:
            conn = self._connect()
            try:
                if conn.execute("SELECT 1 FROM blob_index WHERE sha = ?", (sha,)).fetchone():
                    return
                self.pack.touch(exist_ok=True)
                offset = self.pack.stat().st_size
                with open(self.pack, "ab") as handle:
                    handle.write(data)
                    handle.flush()
                    os.fsync(handle.fileno())
                with conn:
                    conn.execute(
                        "INSERT OR IGNORE INTO blob_index (sha, offset, size) VALUES (?, ?, ?)",
                        (sha, offset, len(data)),
                    )
            finally:
                conn.close()

    def _locate(self, sha: str):
        conn = self._connect()
        try:
            row = conn.execute(
                "SELECT offset, size FROM blob_index WHERE sha = ?", (sha,)
            ).fetchone()
            return row
        finally:
            conn.close()

    def get(self, sha: str) -> bytes:
        row = self._locate(sha)
        if row is None:
            raise BlobError("blob 不存在：%s" % sha)
        with open(self.pack, "rb") as handle:
            handle.seek(row[0])
            data = handle.read(row[1])
        if len(data) != row[1]:
            raise BlobError("blob 被截断了：%s" % sha)
        return data

    def delete(self, sha: str) -> bool:
        conn = self._connect()
        try:
            with conn:
                cursor = conn.execute("DELETE FROM blob_index WHERE sha = ?", (sha,))
            return cursor.rowcount > 0
        finally:
            conn.close()

    def size(self, sha: str) -> int:
        row = self._locate(sha)
        if row is None:
            raise BlobError("blob 不存在：%s" % sha)
        return row[1]

    def list(self) -> List[str]:
        conn = self._connect()
        try:
            return [row[0] for row in conn.execute("SELECT sha FROM blob_index ORDER BY sha")]
        finally:
            conn.close()

    def stats(self) -> dict:
        conn = self._connect()
        try:
            row = conn.execute("SELECT COUNT(*) AS n, COALESCE(SUM(size), 0) AS total FROM blob_index").fetchone()
            return {"backend": self.kind, "blobs": row[0], "bytes": row[1]}
        finally:
            conn.close()


class S3Blobs:
    """S3 / S3 兼容对象存储（MinIO、Ceph、R2、AWS）。

    只做「一小块」：按 sha 命名的对象、HEAD 判存在、ListObjectsV2 枚举。
    配置走环境变量，见 `s3_config_from_env`。
    """

    kind = "s3"

    def __init__(
        self,
        endpoint: str,
        bucket: str,
        access_key: str,
        secret_key: str,
        region: str = "us-east-1",
        prefix: str = "",
        timeout: float = 30.0,
    ):
        if not endpoint or not bucket:
            raise BlobError("S3 后端需要 NEST_S3_ENDPOINT 与 NEST_S3_BUCKET")
        parsed = urllib.parse.urlparse(endpoint.rstrip("/"))
        if not parsed.scheme or not parsed.netloc:
            raise BlobError("NEST_S3_ENDPOINT 要写成 http://host:port")
        self.endpoint = "%s://%s" % (parsed.scheme, parsed.netloc)
        self.host = parsed.netloc
        self.bucket = bucket.strip("/")
        self.access_key = access_key
        self.secret_key = secret_key
        self.region = region or "us-east-1"
        self.prefix = prefix.strip("/")
        self.timeout = timeout

    # -- 基础 ---------------------------------------------------------
    def _key(self, sha: str) -> str:
        return "%s/%s" % (self.prefix, sha) if self.prefix else sha

    def _path(self, key: str = "") -> str:
        parts = ["", self.bucket]
        if key:
            parts.append(key)
        return "/".join(parts) if key else "/%s" % self.bucket

    def _request(self, method: str, key: str = "", query=None, body: bytes = b"", headers=None):
        path = self._path(key)
        url = self.endpoint + urllib.parse.quote(path, safe="/-_.~")
        if query:
            url += "?" + s3sign.canonical_query(query)
        signed = s3sign.sign(
            method,
            self.host,
            path,
            payload=body,
            access_key=self.access_key,
            secret_key=self.secret_key,
            region=self.region,
            query=query,
            headers=headers,
        )
        req = urllib.request.Request(url, data=body if method.upper() in ("PUT", "POST") else None, method=method.upper())
        for name, value in signed.items():
            req.add_header(name, value)
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                return resp.status, resp.read()
        except urllib.error.HTTPError as exc:
            payload = exc.read()
            return exc.code, payload
        except (urllib.error.URLError, OSError) as exc:
            raise BlobError("连不上 S3：%s" % exc)

    # -- 接口 ---------------------------------------------------------
    def has(self, sha: str) -> bool:
        status, _ = self._request("HEAD", self._key(sha))
        if status == 404:
            return False
        if status >= 300:
            raise BlobError("S3 HEAD 失败：HTTP %d" % status)
        return True

    def put(self, sha: str, data: bytes) -> None:
        status, body = self._request("PUT", self._key(sha), body=data)
        if status >= 300:
            raise BlobError("S3 PUT 失败：HTTP %d %s" % (status, body[:120].decode("utf-8", "replace")))

    def get(self, sha: str) -> bytes:
        status, body = self._request("GET", self._key(sha))
        if status == 404:
            raise BlobError("blob 不存在：%s" % sha)
        if status >= 300:
            raise BlobError("S3 GET 失败：HTTP %d" % status)
        return body

    def size(self, sha: str) -> int:
        status, _ = self._request("HEAD", self._key(sha))
        if status == 404:
            raise BlobError("blob 不存在：%s" % sha)
        if status >= 300:
            raise BlobError("S3 HEAD 失败：HTTP %d" % status)
        # 简单起见再取一次内容长度；head 的 Content-Length 也可以，但 mock 里不一定给
        return len(self.get(sha))

    def delete(self, sha: str) -> bool:
        existed = self.has(sha)
        status, _ = self._request("DELETE", self._key(sha))
        if status >= 300:
            raise BlobError("S3 DELETE 失败：HTTP %d" % status)
        return existed

    def _list_page(self, token: str = ""):
        query = [("list-type", "2")]
        if self.prefix:
            query.append(("prefix", self.prefix + "/"))
        if token:
            query.append(("continuation-token", token))
        status, body = self._request("GET", "", query=query)
        if status >= 300:
            raise BlobError("S3 LIST 失败：HTTP %d" % status)
        keys = re.findall(r"<Key>(.*?)</Key>", body.decode("utf-8", "replace"))
        sizes = re.findall(r"<Size>(\d+)</Size>", body.decode("utf-8", "replace"))
        token_match = re.search(r"<NextContinuationToken>(.*?)</NextContinuationToken>", body.decode("utf-8", "replace"))
        next_token = token_match.group(1) if token_match else ""
        return keys, [int(value) for value in sizes], next_token

    def list(self) -> List[str]:
        names: List[str] = []
        token = ""
        while True:
            keys, _sizes, token = self._list_page(token)
            names.extend(html.unescape(key).split("/")[-1] for key in keys)
            if not token:
                break
        return names

    def stats(self) -> dict:
        blobs = 0
        total = 0
        token = ""
        while True:
            keys, sizes, token = self._list_page(token)
            blobs += len(keys)
            total += sum(sizes)
            if not token:
                break
        return {"backend": self.kind, "blobs": blobs, "bytes": total}


def s3_config_from_env() -> dict:
    return {
        "endpoint": os.environ.get("NEST_S3_ENDPOINT", ""),
        "bucket": os.environ.get("NEST_S3_BUCKET", ""),
        "access_key": os.environ.get("NEST_S3_ACCESS_KEY", ""),
        "secret_key": os.environ.get("NEST_S3_SECRET_KEY", ""),
        "region": os.environ.get("NEST_S3_REGION", "us-east-1"),
        "prefix": os.environ.get("NEST_S3_PREFIX", ""),
    }


_STORES: dict = {}
_STORES_LOCK = threading.Lock()


def open_store(root: Path, kind: str = "") -> object:
    """按环境变量选择后端；同一个目录复用实例（packed 需要共享锁）。"""

    kind = (kind or os.environ.get("NEST_BLOB_BACKEND") or "local").strip().lower()
    if kind not in ("local", "packed", "s3"):
        raise BlobError("未知的 blob 后端：%s（可选 local / packed / s3）" % kind)
    key = (str(Path(root).resolve()), kind)
    with _STORES_LOCK:
        if key not in _STORES:
            if kind == "local":
                _STORES[key] = LocalBlobs(root)
            elif kind == "packed":
                _STORES[key] = PackedBlobs(root)
            else:
                _STORES[key] = S3Blobs(**s3_config_from_env())
        return _STORES[key]


def reset_cache() -> None:
    with _STORES_LOCK:
        _STORES.clear()
