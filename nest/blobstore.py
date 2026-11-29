"""blob 存储后端。

- `local`：每个 blob 一个文件，按 sha 分两级目录（默认）
- `packed`：所有 blob 追加进一个 `blobs.pack`，偏移量记在 SQLite 索引里，
  适合文件很多、想少占 inode 的场景

用 `NEST_BLOB_BACKEND` 选择，`file` 与 `s3` 留给后续。
"""

from __future__ import annotations

import os
import uuid
import sqlite3
import threading
from pathlib import Path
from typing import List, Optional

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


_STORES: dict = {}
_STORES_LOCK = threading.Lock()


def open_store(root: Path, kind: str = "") -> object:
    """按环境变量选择后端；同一个目录复用实例（packed 需要共享锁）。"""

    kind = (kind or os.environ.get("NEST_BLOB_BACKEND") or "local").strip().lower()
    if kind not in ("local", "packed"):
        raise BlobError("未知的 blob 后端：%s（可选 local / packed）" % kind)
    key = (str(Path(root).resolve()), kind)
    with _STORES_LOCK:
        if key not in _STORES:
            _STORES[key] = LocalBlobs(root) if kind == "local" else PackedBlobs(root)
        return _STORES[key]


def reset_cache() -> None:
    with _STORES_LOCK:
        _STORES.clear()
