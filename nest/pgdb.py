"""PostgreSQL 后端。

和 SQLite 后端并存：元数据表在 Postgres 里，blob 仍然落在本地磁盘
（同一个 blobs 目录）。先覆盖「写文件 / 读文件 / 列文件 / 变更日志」，
搜索、队列等仍然走 SQLite 的那一套。
"""

from __future__ import annotations

import hashlib
import sqlite3
from pathlib import Path
from typing import Optional

from . import storage

try:  # psycopg 是可选依赖
    import psycopg
    from psycopg.rows import dict_row
except ImportError:  # pragma: no cover - 没装就退回 SQLite
    psycopg = None
    dict_row = None

DEFAULT_DSN = "postgresql://nest@/postgres?host=/tmp&port=55432"

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    id SERIAL PRIMARY KEY,
    username TEXT NOT NULL UNIQUE,
    password_hash TEXT NOT NULL,
    role TEXT NOT NULL DEFAULT 'member',
    display_name TEXT NOT NULL DEFAULT '',
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS files (
    id BIGSERIAL PRIMARY KEY,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    path TEXT NOT NULL,
    current_version BIGINT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (user_id, path)
);
CREATE TABLE IF NOT EXISTS versions (
    id BIGSERIAL PRIMARY KEY,
    file_id BIGINT NOT NULL REFERENCES files(id) ON DELETE CASCADE,
    sha TEXT NOT NULL,
    size BIGINT NOT NULL,
    note TEXT NOT NULL DEFAULT '',
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS versions_file ON versions(file_id);
CREATE TABLE IF NOT EXISTS blobs (
    sha TEXT PRIMARY KEY,
    size BIGINT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS changes (
    seq BIGSERIAL PRIMARY KEY,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    path TEXT NOT NULL,
    op TEXT NOT NULL,
    version_id BIGINT,
    sha TEXT,
    size BIGINT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS changes_user_seq ON changes(user_id, seq);
CREATE TABLE IF NOT EXISTS tenants (
    id SERIAL PRIMARY KEY,
    slug TEXT NOT NULL UNIQUE,
    name TEXT NOT NULL,
    owner_user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS tenant_members (
    tenant_id INTEGER NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    role TEXT NOT NULL DEFAULT 'viewer',
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (tenant_id, user_id)
);
CREATE TABLE IF NOT EXISTS file_acl (
    tenant_id INTEGER NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
    path TEXT NOT NULL,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    role TEXT NOT NULL DEFAULT 'viewer',
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (tenant_id, path, user_id)
);
CREATE TABLE IF NOT EXISTS audit_log (
    id BIGSERIAL PRIMARY KEY,
    tenant_id INTEGER,
    user_id INTEGER,
    action TEXT NOT NULL,
    target TEXT NOT NULL DEFAULT '',
    detail TEXT NOT NULL DEFAULT '',
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS audit_tenant_created ON audit_log(tenant_id, created_at DESC);
"""


class PgError(RuntimeError):
    """Postgres 后端出错。"""


def available() -> bool:
    return psycopg is not None


def connect(dsn: str = ""):
    if psycopg is None:
        raise PgError("没有安装 psycopg，先 `uv pip install \"psycopg[binary]\"`")
    return psycopg.connect(dsn or DEFAULT_DSN, row_factory=dict_row)


def ensure_schema(conn) -> None:
    with conn.transaction():
        conn.execute(SCHEMA)


class PgStore:
    """Postgres 上的文件元数据存储（blob 仍落本地目录）。"""

    def __init__(self, dsn: str, blobs_dir: Path):
        self.dsn = dsn or DEFAULT_DSN
        self.blobs_dir = Path(blobs_dir)

    def connect(self):
        return connect(self.dsn)

    # ---- 基础 ----

    def ensure(self) -> None:
        with self.connect() as conn:
            ensure_schema(conn)

    def ensure_user(self, username: str = "pg-bench", role: str = "admin") -> int:
        with self.connect() as conn:
            con, table = conn, "users"
            row = con.execute("SELECT id FROM %s WHERE username = %%s" % table, (username,)).fetchone()
            if row:
                return row["id"]
            row = con.execute(
                "INSERT INTO users (username, password_hash, role) VALUES (%s, %s, %s) RETURNING id",
                (username, "pg-bench", role),
            ).fetchone()
            return row["id"]

    # ---- 文件 ----

    def put_file(self, conn, user_id: int, path: str, data: bytes, note: str = "") -> dict:
        path = storage.normalize_path(path)
        sha = hashlib.sha256(data).hexdigest()
        storage.ensure_blob(self.blobs_dir, data)
        with conn.transaction():
            conn.execute(
                "INSERT INTO blobs (sha, size) VALUES (%s, %s) ON CONFLICT (sha) DO NOTHING",
                (sha, len(data)),
            )
            row = conn.execute(
                "SELECT id FROM files WHERE user_id = %s AND path = %s", (user_id, path)
            ).fetchone()
            if row:
                file_id = row["id"]
                conn.execute(
                    "UPDATE files SET updated_at = now() WHERE id = %s", (file_id,)
                )
            else:
                file_id = conn.execute(
                    "INSERT INTO files (user_id, path) VALUES (%s, %s) RETURNING id",
                    (user_id, path),
                ).fetchone()["id"]
            version_id = conn.execute(
                "INSERT INTO versions (file_id, sha, size, note) VALUES (%s, %s, %s, %s) RETURNING id",
                (file_id, sha, len(data), note),
            ).fetchone()["id"]
            conn.execute("UPDATE files SET current_version = %s WHERE id = %s", (version_id, file_id))
            conn.execute(
                "INSERT INTO changes (user_id, path, op, version_id, sha, size) "
                "VALUES (%s, %s, 'put', %s, %s, %s)",
                (user_id, path, version_id, sha, len(data)),
            )
        return {"path": path, "sha": sha, "size": len(data), "version": version_id}

    def get_file(self, conn, user_id: int, path: str) -> Optional[dict]:
        path = storage.normalize_path(path)
        row = conn.execute(
            "SELECT f.*, v.sha, v.size, v.id AS version, v.note FROM files f "
            "LEFT JOIN versions v ON v.id = f.current_version "
            "WHERE f.user_id = %s AND f.path = %s",
            (user_id, path),
        ).fetchone()
        return dict(row) if row else None

    def read(self, conn, user_id: int, path: str) -> bytes:
        file_row = self.get_file(conn, user_id, path)
        if file_row is None or not file_row.get("sha"):
            raise PgError("文件不存在：%s" % path)
        return storage.read_blob(self.blobs_dir, file_row["sha"])

    def list_files(self, conn, user_id: int) -> list:
        rows = conn.execute(
            "SELECT f.path, f.updated_at, v.sha, v.size, v.id AS version "
            "FROM files f LEFT JOIN versions v ON v.id = f.current_version "
            "WHERE f.user_id = %s ORDER BY f.path",
            (user_id,),
        ).fetchall()
        return [dict(row) for row in rows]

    def changes(self, conn, user_id: int, since: int = 0, limit: int = 500) -> list:
        rows = conn.execute(
            "SELECT seq, path, op, version_id, sha, size, created_at FROM changes "
            "WHERE user_id = %s AND seq > %s ORDER BY seq LIMIT %s",
            (user_id, int(since), int(limit)),
        ).fetchall()
        return [dict(row) for row in rows]

    def stats(self, conn) -> dict:
        return {
            "files": conn.execute("SELECT COUNT(*) AS n FROM files").fetchone()["n"],
            "versions": conn.execute("SELECT COUNT(*) AS n FROM versions").fetchone()["n"],
            "blobs": conn.execute("SELECT COUNT(*) AS n FROM blobs").fetchone()["n"],
        }
