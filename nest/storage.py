"""内容寻址存储 + 文件版本。

blob 按 sha256 存一次；文件只是「路径 → 当前版本」的指针，
每次上传都追加一个版本，旧版本照样能取回来。
"""

from __future__ import annotations

import hashlib
import os
import posixpath
import sqlite3
import tempfile
import uuid
from pathlib import Path
from typing import Optional

from .db import now


class StorageError(RuntimeError):
    """路径或内容不合法的时候抛这个。"""


def normalize_path(path: str) -> str:
    if not path or not str(path).strip():
        raise StorageError("路径不能为空")
    raw = str(path).replace("\\", "/").strip()
    if raw.startswith("/"):
        raise StorageError("路径要相对路径，不能以 / 开头")
    parts = [part for part in raw.split("/") if part not in ("", ".")]
    if any(part == ".." for part in parts):
        raise StorageError("路径里不能有 ..")
    if not parts:
        raise StorageError("路径不能为空")
    cleaned = posixpath.join(*parts)
    if len(cleaned) > 1024:
        raise StorageError("路径太长了")
    if any(ord(ch) < 32 for ch in cleaned):
        raise StorageError("路径里不能有控制字符")
    return cleaned


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def blob_path(blobs_dir: Path, sha: str) -> Path:
    return Path(blobs_dir) / sha[:2] / sha[2:4] / sha


def ensure_blob(blobs_dir: Path, data: bytes) -> str:
    """把内容写进 blob 后端（已存在就直接返回 sha）。"""

    from . import blobstore

    sha = sha256_bytes(data)
    store = blobstore.open_store(blobs_dir)
    if store.has(sha):
        return sha
    store.put(sha, data)
    return sha


def has_blob(blobs_dir: Path, sha: str) -> bool:
    from . import blobstore

    return blobstore.open_store(blobs_dir).has(sha)


def read_blob(blobs_dir: Path, sha: str) -> bytes:
    from . import blobstore

    try:
        return blobstore.open_store(blobs_dir).get(sha)
    except blobstore.BlobError:
        raise StorageError("blob %s 不见了，试试 nest fsck" % sha[:12])


def store_blob(conn: sqlite3.Connection, blobs_dir: Path, data: bytes) -> str:
    """只落 blob，不建文件版本（同步时客户端会先把内容推上来）。"""

    sha = ensure_blob(blobs_dir, data)
    with conn:
        conn.execute(
            "INSERT INTO blobs (sha, size, created_at) VALUES (?, ?, ?) "
            "ON CONFLICT(sha) DO NOTHING",
            (sha, len(data), now()),
        )
    return sha


def put_file(
    conn: sqlite3.Connection,
    blobs_dir: Path,
    user_id: int,
    path: str,
    data: bytes,
    note: str = "",
) -> dict:
    path = normalize_path(path)
    sha = store_blob(conn, blobs_dir, data)
    result = _write_version(conn, user_id, path, sha, len(data), note)
    _index(conn, user_id, path, data)
    return result


def commit_blob(
    conn: sqlite3.Connection,
    blobs_dir: Path,
    user_id: int,
    path: str,
    sha: str,
    note: str = "",
) -> dict:
    """在已经上传好的 blob 上建一个版本（同步用，避免重复传内容）。"""

    from . import blobstore

    path = normalize_path(path)
    store = blobstore.open_store(blobs_dir)
    if not store.has(sha):
        raise StorageError("服务端还没有这个 blob：%s" % sha[:12])
    result = _write_version(conn, user_id, path, sha, store.size(sha), note)
    _index(conn, user_id, path, read_blob(blobs_dir, sha))
    return result


def _index(conn: sqlite3.Connection, user_id: int, path: str, data: bytes) -> None:
    """顺手把文本内容加进检索索引；索引坏了也不该让写入失败。"""

    from . import search

    try:
        search.index_file(conn, user_id, path, data)
    except sqlite3.Error:
        pass


def _write_version(
    conn: sqlite3.Connection, user_id: int, path: str, sha: str, size: int, note: str
) -> dict:
    stamp = now()
    version_id = uuid.uuid4().hex
    for attempt in (0, 1):
        try:
            with conn:
                row = conn.execute(
                    "SELECT * FROM files WHERE user_id = ? AND path = ?", (user_id, path)
                ).fetchone()
                if row is None:
                    cursor = conn.execute(
                        "INSERT INTO files (user_id, path, current_version, created_at, updated_at) "
                        "VALUES (?, ?, ?, ?, ?)",
                        (user_id, path, version_id, stamp, stamp),
                    )
                    file_id = cursor.lastrowid
                else:
                    file_id = row["id"]
                    conn.execute(
                        "UPDATE files SET current_version = ?, updated_at = ? WHERE id = ?",
                        (version_id, stamp, file_id),
                    )
                conn.execute(
                    "INSERT INTO versions (id, file_id, sha, size, note, created_at) "
                    "VALUES (?, ?, ?, ?, ?, ?)",
                    (version_id, file_id, sha, size, note, stamp),
                )
                conn.execute(
                    "INSERT INTO changes (user_id, path, op, version_id, sha, size, created_at) "
                    "VALUES (?, ?, 'put', ?, ?, ?, ?)",
                    (user_id, path, version_id, sha, size, stamp),
                )
            break
        except sqlite3.IntegrityError:
            # 并发首写同一路径：另一个请求刚插入了 files 行，重试时会走 UPDATE 分支
            if attempt:
                raise
    return {"path": path, "sha": sha, "size": size, "version": version_id, "created_at": stamp}


def _scope(column: str, user_id: int, member_ids=None) -> tuple:
    """租户共享读取：给了成员列表就按 IN 聚合，否则只查自己。"""

    if member_ids:
        ids = [int(item) for item in member_ids]
        return "%s IN (%s)" % (column, ",".join("?" for _ in ids)), list(ids)
    return "%s = ?" % column, [int(user_id)]


def get_file(
    conn: sqlite3.Connection, user_id: int, path: str, member_ids=None
) -> Optional[sqlite3.Row]:
    try:
        path = normalize_path(path)
    except StorageError:
        return None
    clause, params = _scope("user_id", user_id, member_ids)
    return conn.execute(
        "SELECT * FROM files WHERE %s AND path = ? ORDER BY updated_at DESC LIMIT 1" % clause,
        params + [path],
    ).fetchone()


def current_version(conn: sqlite3.Connection, file_id: int) -> Optional[sqlite3.Row]:
    return conn.execute(
        "SELECT v.* FROM versions v JOIN files f ON f.current_version = v.id WHERE f.id = ?",
        (file_id,),
    ).fetchone()


def resolve(
    conn: sqlite3.Connection, user_id: int, path: str, version_id: str = "", member_ids=None
) -> tuple:
    """返回 (file_row, version_row)；找不到就抛错。"""

    file_row = get_file(conn, user_id, path, member_ids)
    if file_row is None:
        raise StorageError("文件不存在：%s" % path)
    if version_id:
        version = conn.execute(
            "SELECT * FROM versions WHERE file_id = ? AND id LIKE ?",
            (file_row["id"], version_id + "%"),
        ).fetchone()
        if version is None:
            raise StorageError("版本不存在：%s" % version_id)
        return file_row, version
    version = current_version(conn, file_row["id"])
    if version is None:
        raise StorageError("文件没有内容：%s" % path)
    return file_row, version


def list_files(conn: sqlite3.Connection, user_id: int, member_ids=None) -> list:
    clause, params = _scope("f.user_id", user_id, member_ids)
    rows = conn.execute(
        """
        SELECT f.user_id, f.path, f.updated_at, v.sha, v.size, v.id AS version,
               (SELECT COUNT(*) FROM versions v2 WHERE v2.file_id = f.id) AS versions
        FROM files f
        LEFT JOIN versions v ON v.id = f.current_version
        WHERE %s
        ORDER BY f.path, f.updated_at DESC
        """ % clause,
        params,
    ).fetchall()
    # 多成员共享时同一路径可能出现多份；保留最新的一份
    seen = {}
    for row in rows:
        item = dict(row)
        if item["path"] not in seen:
            seen[item["path"]] = item
    return list(seen.values())


def history(conn: sqlite3.Connection, user_id: int, path: str, member_ids=None) -> list:
    file_row = get_file(conn, user_id, path, member_ids)
    if file_row is None:
        raise StorageError("文件不存在：%s" % path)
    rows = conn.execute(
        "SELECT id, sha, size, note, created_at FROM versions "
        "WHERE file_id = ? ORDER BY created_at DESC",
        (file_row["id"],),
    ).fetchall()
    return [dict(row) for row in rows]


def delete_file(conn: sqlite3.Connection, user_id: int, path: str, member_ids=None) -> bool:
    file_row = get_file(conn, user_id, path, member_ids)
    if file_row is None:
        return False
    from . import search

    search.remove(conn, file_row["user_id"], file_row["path"])
    with conn:
        conn.execute("DELETE FROM files WHERE id = ?", (file_row["id"],))
        conn.execute(
            "INSERT INTO changes (user_id, path, op, version_id, sha, size, created_at) "
            "VALUES (?, ?, 'delete', NULL, NULL, NULL, ?)",
            (file_row["user_id"], file_row["path"], now()),
        )
    return True


def changes(
    conn: sqlite3.Connection, user_id: int, since: int = 0, limit: int = 500, member_ids=None
) -> list:
    """返回 since 之后的变更（含），按 seq 升序。"""

    clause, params = _scope("user_id", user_id, member_ids)
    rows = conn.execute(
        "SELECT seq, path, op, version_id, sha, size, created_at FROM changes "
        "WHERE %s AND seq > ? ORDER BY seq LIMIT ?" % clause,
        params + [int(since), int(limit)],
    ).fetchall()
    return [dict(row) for row in rows]


def latest_seq(conn: sqlite3.Connection, user_id: int) -> int:
    row = conn.execute(
        "SELECT COALESCE(MAX(seq), 0) AS seq FROM changes WHERE user_id = ?", (user_id,)
    ).fetchone()
    return int(row["seq"] or 0)


def stats(conn: sqlite3.Connection, blobs_dir: Path) -> dict:
    files = conn.execute("SELECT COUNT(*) AS n FROM files").fetchone()["n"]
    versions = conn.execute("SELECT COUNT(*) AS n FROM versions").fetchone()["n"]
    blobs = conn.execute("SELECT COUNT(*) AS n, COALESCE(SUM(size), 0) AS total FROM blobs").fetchone()
    logical = conn.execute(
        "SELECT COALESCE(SUM(size), 0) AS total FROM versions"
    ).fetchone()["total"]
    return {
        "files": int(files),
        "versions": int(versions),
        "blobs": int(blobs["n"]),
        "blob_bytes": int(blobs["total"]),
        "logical_bytes": int(logical),
        "saved_bytes": max(0, int(logical) - int(blobs["total"])),
    }


def gc(conn: sqlite3.Connection, blobs_dir: Path, dry_run: bool = True) -> list:
    """删掉没有被任何版本引用的 blob。"""

    used = {
        row["sha"]
        for row in conn.execute("SELECT DISTINCT sha FROM versions").fetchall()
    }
    from . import blobstore

    removed = []
    store = blobstore.open_store(blobs_dir)
    if isinstance(store, blobstore.PackedBlobs):
        for sha in store.list():
            if sha in used:
                continue
            removed.append(sha)
            if not dry_run:
                store.delete(sha)
    else:
        _collect_local(blobs_dir, used, removed, dry_run)
    if not dry_run:
        with conn:
            conn.execute("DELETE FROM blobs WHERE sha NOT IN (SELECT DISTINCT sha FROM versions)")
    return removed


def _collect_local(blobs_dir: Path, used: set, removed: list, dry_run: bool) -> None:
    root = Path(blobs_dir)
    if not root.exists():
        return
    for prefix in sorted(root.iterdir()):
        if not prefix.is_dir():
            continue
        for middle in sorted(prefix.iterdir()):
            if not middle.is_dir():
                continue
            for blob in sorted(middle.iterdir()):
                if blob.name in used:
                    continue
                removed.append(blob.name)
                if not dry_run:
                    blob.unlink(missing_ok=True)
