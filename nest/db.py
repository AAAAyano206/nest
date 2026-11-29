"""SQLite 连接与 schema 迁移。

每次启动都跑一遍 migrate()，把库升到最新版本；升级路径写在 MIGRATIONS 里，
以后加字段只追加一条，不要改旧的。
"""

from __future__ import annotations

import datetime as dt
import sqlite3
from pathlib import Path
from typing import List, Tuple

SCHEMA_VERSION = 5


class DbError(RuntimeError):
    """数据库不听话的时候抛这个。"""


def now() -> str:
    return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


MIGRATIONS: List[Tuple[int, List[str]]] = [
    (
        1,
        [
            """
            CREATE TABLE IF NOT EXISTS users (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                username TEXT NOT NULL UNIQUE,
                password_hash TEXT NOT NULL,
                display_name TEXT NOT NULL DEFAULT '',
                role TEXT NOT NULL DEFAULT 'member',
                created_at TEXT NOT NULL
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS sessions (
                id TEXT PRIMARY KEY,
                user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                token_hash TEXT NOT NULL UNIQUE,
                kind TEXT NOT NULL DEFAULT 'cli',
                created_at TEXT NOT NULL,
                expires_at TEXT,
                last_used_at TEXT
            )
            """,
            "CREATE INDEX IF NOT EXISTS sessions_user ON sessions(user_id)",
            """
            CREATE TABLE IF NOT EXISTS files (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                path TEXT NOT NULL,
                current_version TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                UNIQUE(user_id, path)
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS versions (
                id TEXT PRIMARY KEY,
                file_id INTEGER NOT NULL REFERENCES files(id) ON DELETE CASCADE,
                sha TEXT NOT NULL,
                size INTEGER NOT NULL,
                note TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL
            )
            """,
            "CREATE INDEX IF NOT EXISTS versions_file ON versions(file_id, created_at)",
            """
            CREATE TABLE IF NOT EXISTS blobs (
                sha TEXT PRIMARY KEY,
                size INTEGER NOT NULL,
                created_at TEXT NOT NULL
            )
            """,
        ],
    ),
    (
        2,
        [
            """
            CREATE TABLE IF NOT EXISTS changes (
                seq INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                path TEXT NOT NULL,
                op TEXT NOT NULL,
                version_id TEXT,
                sha TEXT,
                size INTEGER,
                created_at TEXT NOT NULL
            )
            """,
            "CREATE INDEX IF NOT EXISTS changes_user_seq ON changes(user_id, seq)",
            "CREATE INDEX IF NOT EXISTS changes_user_path ON changes(user_id, path)",
        ],
    ),
    (
        3,
        [
            """
            CREATE TABLE IF NOT EXISTS jobs (
                id TEXT PRIMARY KEY,
                user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                kind TEXT NOT NULL,
                payload TEXT NOT NULL DEFAULT '{}',
                status TEXT NOT NULL DEFAULT 'pending',
                progress REAL NOT NULL DEFAULT 0,
                attempts INTEGER NOT NULL DEFAULT 0,
                max_attempts INTEGER NOT NULL DEFAULT 3,
                run_at TEXT NOT NULL,
                started_at TEXT,
                finished_at TEXT,
                last_error TEXT,
                result TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
            """,
            "CREATE INDEX IF NOT EXISTS jobs_user_created ON jobs(user_id, created_at DESC)",
            "CREATE INDEX IF NOT EXISTS jobs_status_run ON jobs(status, run_at)",
        ],
    ),
    (
        4,
        [
            """
            CREATE TABLE IF NOT EXISTS shares (
                token TEXT PRIMARY KEY,
                user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                path TEXT NOT NULL,
                version_id TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL,
                expires_at TEXT,
                one_time INTEGER NOT NULL DEFAULT 0,
                uses INTEGER NOT NULL DEFAULT 0,
                last_used_at TEXT
            )
            """,
            "CREATE INDEX IF NOT EXISTS shares_user ON shares(user_id, created_at DESC)",
        ],
    ),
    (
        5,
        [
            """
            CREATE TABLE IF NOT EXISTS tenants (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                slug TEXT NOT NULL UNIQUE,
                name TEXT NOT NULL,
                owner_user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                created_at TEXT NOT NULL
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS tenant_members (
                tenant_id INTEGER NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
                user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                role TEXT NOT NULL DEFAULT 'viewer',
                created_at TEXT NOT NULL,
                PRIMARY KEY (tenant_id, user_id)
            )
            """,
            "CREATE INDEX IF NOT EXISTS tenant_members_user ON tenant_members(user_id)",
            """
            CREATE TABLE IF NOT EXISTS file_acl (
                tenant_id INTEGER NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
                path TEXT NOT NULL,
                user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                role TEXT NOT NULL DEFAULT 'viewer',
                created_at TEXT NOT NULL,
                PRIMARY KEY (tenant_id, path, user_id)
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS audit_log (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                tenant_id INTEGER,
                user_id INTEGER,
                action TEXT NOT NULL,
                target TEXT NOT NULL DEFAULT '',
                detail TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL
            )
            """,
            "CREATE INDEX IF NOT EXISTS audit_tenant_created ON audit_log(tenant_id, created_at DESC)",
            "CREATE INDEX IF NOT EXISTS audit_action ON audit_log(action, created_at DESC)",
            # 每个已有用户一个个人租户 + owner 成员身份
            """
            INSERT INTO tenants (slug, name, owner_user_id, created_at)
            SELECT u.username, u.username, u.id, u.created_at FROM users u
            WHERE NOT EXISTS (SELECT 1 FROM tenants t WHERE t.owner_user_id = u.id)
            """,
            """
            INSERT OR IGNORE INTO tenant_members (tenant_id, user_id, role, created_at)
            SELECT t.id, t.owner_user_id, 'owner', t.created_at FROM tenants t
            """,
        ],
    ),
]


def connect(path: Path) -> sqlite3.Connection:
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), timeout=20)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA busy_timeout=20000")
    return conn


def current_version(conn: sqlite3.Connection) -> int:
    conn.execute(
        "CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)"
    )
    row = conn.execute("SELECT value FROM meta WHERE key = 'schema_version'").fetchone()
    return int(row["value"]) if row else 0


def migrate(conn: sqlite3.Connection) -> int:
    """把库升到最新 schema，返回迁移后的版本号。"""

    version = current_version(conn)
    for target, statements in MIGRATIONS:
        if target <= version:
            continue
        with conn:
            for statement in statements:
                conn.execute(statement)
            conn.execute(
                "INSERT INTO meta (key, value) VALUES ('schema_version', ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (str(target),),
            )
        version = target
    return version


def open_db(home: Path) -> sqlite3.Connection:
    home.mkdir(parents=True, exist_ok=True)
    conn = connect(home / "nest.db")
    migrate(conn)
    return conn
