"""限时分享链接。

token 是随机的 URL 片段，只存哈希没有意义（链接本身就是凭证），
所以直接存 token，但加过期时间、一次性开关和命中计数。
"""

from __future__ import annotations

import datetime as dt
import secrets
import sqlite3
from typing import Optional

from . import db, storage

DEFAULT_TTL_HOURS = 168
MAX_TTL_HOURS = 24 * 365


class ShareError(RuntimeError):
    """分享链接出问题。"""


def _iso(moment: dt.datetime) -> str:
    return moment.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def create(
    conn: sqlite3.Connection,
    user_id: int,
    path: str,
    ttl_hours: int = DEFAULT_TTL_HOURS,
    one_time: bool = False,
    version_id: str = "",
) -> dict:
    path = storage.normalize_path(path)
    file_row = storage.get_file(conn, user_id, path)
    if file_row is None:
        raise ShareError("文件不存在：%s" % path)
    ttl_hours = max(1, min(MAX_TTL_HOURS, int(ttl_hours)))
    token = secrets.token_urlsafe(18)
    now = dt.datetime.now(dt.timezone.utc)
    expires = _iso(now + dt.timedelta(hours=ttl_hours))
    with conn:
        conn.execute(
            "INSERT INTO shares (token, user_id, path, version_id, created_at, expires_at, "
            "one_time, uses) VALUES (?, ?, ?, ?, ?, ?, ?, 0)",
            (token, user_id, path, version_id or "", db.now(), expires, 1 if one_time else 0),
        )
    return {"token": token, "path": path, "expires_at": expires, "one_time": bool(one_time)}


def get(conn: sqlite3.Connection, token: str) -> Optional[sqlite3.Row]:
    return conn.execute("SELECT * FROM shares WHERE token = ?", (token,)).fetchone()


def listing(conn: sqlite3.Connection, user_id: int) -> list:
    rows = conn.execute(
        "SELECT * FROM shares WHERE user_id = ? ORDER BY created_at DESC", (user_id,)
    ).fetchall()
    return [dict(row) for row in rows]


def revoke(conn: sqlite3.Connection, user_id: int, token: str) -> bool:
    with conn:
        cursor = conn.execute("DELETE FROM shares WHERE token = ? AND user_id = ?", (token, user_id))
    return cursor.rowcount > 0


def _expired(row: sqlite3.Row) -> bool:
    if not row["expires_at"]:
        return False
    return row["expires_at"] <= db.now()


def redeem(conn: sqlite3.Connection, token: str) -> dict:
    """校验并消费一个分享链接，返回 {user_id, path, version_id}。"""

    row = get(conn, token)
    if row is None:
        raise ShareError("链接不存在")
    if _expired(row):
        raise ShareError("链接已过期")
    if row["one_time"] and row["uses"] > 0:
        raise ShareError("一次性链接已经用过了")
    with conn:
        conn.execute(
            "UPDATE shares SET uses = uses + 1, last_used_at = ? WHERE token = ?",
            (db.now(), token),
        )
    return {"user_id": row["user_id"], "path": row["path"], "version_id": row["version_id"]}


def purge_expired(conn: sqlite3.Connection) -> int:
    with conn:
        cursor = conn.execute("DELETE FROM shares WHERE expires_at IS NOT NULL AND expires_at <= ?", (db.now(),))
    return cursor.rowcount
