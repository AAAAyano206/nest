"""账号、口令与会话。

口令用 scrypt 存；token 只存 sha256，明文只在创建时出现一次。
"""

from __future__ import annotations

import base64
import datetime as dt
import hashlib
import hmac
import re
import secrets
import sqlite3
import uuid
from typing import Optional

from .db import now

SCRYPT_N = 1 << 14
SCRYPT_R = 8
SCRYPT_P = 1
PBKDF2_ROUNDS = 260_000
TOKEN_PREFIX = "nest_"
DEFAULT_TTL_DAYS = 30
USERNAME_RE = re.compile(r"^[A-Za-z0-9_.-]{2,32}$")


class AuthError(RuntimeError):
    """认证失败的时候抛这个。"""


def _b64(raw: bytes) -> str:
    return base64.b64encode(raw).decode("ascii")


def _unb64(text: str) -> bytes:
    return base64.b64decode(text.encode("ascii"))


def scrypt_available() -> bool:
    """有些 Python 构建没带 OpenSSL 的 scrypt（比如部分静态构建）。"""

    return hasattr(hashlib, "scrypt")


def hash_password(password: str, n: int = SCRYPT_N) -> str:
    if not password:
        raise AuthError("口令不能为空")
    salt = secrets.token_bytes(16)
    if scrypt_available():
        digest = hashlib.scrypt(
            password.encode("utf-8"), salt=salt, n=n, r=SCRYPT_R, p=SCRYPT_P, dklen=32
        )
        return "scrypt$%d$%d$%d$%s$%s" % (n, SCRYPT_R, SCRYPT_P, _b64(salt), _b64(digest))
    digest = hashlib.pbkdf2_hmac(
        "sha256", password.encode("utf-8"), salt, PBKDF2_ROUNDS, dklen=32
    )
    return "pbkdf2$%d$%s$%s" % (PBKDF2_ROUNDS, _b64(salt), _b64(digest))


def verify_password(password: str, encoded: str) -> bool:
    try:
        parts = encoded.split("$")
        if parts[0] == "scrypt" and len(parts) == 6:
            _scheme, n, r, p, salt, digest = parts
            expected = hashlib.scrypt(
                password.encode("utf-8"),
                salt=_unb64(salt),
                n=int(n),
                r=int(r),
                p=int(p),
                dklen=len(_unb64(digest)),
            )
            return hmac.compare_digest(expected, _unb64(digest))
        if parts[0] == "pbkdf2" and len(parts) == 4:
            _scheme, rounds, salt, digest = parts
            expected = hashlib.pbkdf2_hmac(
                "sha256",
                password.encode("utf-8"),
                _unb64(salt),
                int(rounds),
                dklen=len(_unb64(digest)),
            )
            return hmac.compare_digest(expected, _unb64(digest))
        return False
    except (ValueError, TypeError):
        return False


def create_user(
    conn: sqlite3.Connection,
    username: str,
    password: str,
    display_name: str = "",
    role: str = "member",
) -> sqlite3.Row:
    if not USERNAME_RE.match(username or ""):
        raise AuthError("用户名只能包含字母、数字、_ . -，长度 2~32")
    exists = conn.execute("SELECT id FROM users WHERE username = ?", (username,)).fetchone()
    if exists:
        raise AuthError("用户名 %s 已经存在" % username)
    with conn:
        conn.execute(
            "INSERT INTO users (username, password_hash, display_name, role, created_at) "
            "VALUES (?, ?, ?, ?, ?)",
            (username, hash_password(password), display_name, role, now()),
        )
    return conn.execute("SELECT * FROM users WHERE username = ?", (username,)).fetchone()


def find_user(conn: sqlite3.Connection, username: str) -> Optional[sqlite3.Row]:
    return conn.execute("SELECT * FROM users WHERE username = ?", (username,)).fetchone()


def user_count(conn: sqlite3.Connection) -> int:
    return int(conn.execute("SELECT COUNT(*) AS n FROM users").fetchone()["n"])


def change_password(conn: sqlite3.Connection, user_id: int, old: str, new: str) -> None:
    row = conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
    if row is None or not verify_password(old, row["password_hash"]):
        raise AuthError("原口令不对")
    with conn:
        conn.execute(
            "UPDATE users SET password_hash = ? WHERE id = ?", (hash_password(new), user_id)
        )


def token_hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def create_session(
    conn: sqlite3.Connection,
    user_id: int,
    ttl_days: int = DEFAULT_TTL_DAYS,
    kind: str = "cli",
) -> tuple:
    token = TOKEN_PREFIX + secrets.token_urlsafe(32)
    expires = (
        dt.datetime.now(dt.timezone.utc) + dt.timedelta(days=ttl_days)
    ).strftime("%Y-%m-%dT%H:%M:%SZ")
    with conn:
        conn.execute(
            "INSERT INTO sessions (id, user_id, token_hash, kind, created_at, expires_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (uuid.uuid4().hex, user_id, token_hash(token), kind, now(), expires),
        )
    return token, expires


def login(conn: sqlite3.Connection, username: str, password: str, ttl_days: int = DEFAULT_TTL_DAYS):
    user = find_user(conn, username)
    if user is None or not verify_password(password, user["password_hash"]):
        raise AuthError("用户名或口令不对")
    token, expires = create_session(conn, user["id"], ttl_days=ttl_days)
    return user, token, expires


def authenticate(conn: sqlite3.Connection, token: str) -> Optional[sqlite3.Row]:
    if not token:
        return None
    row = conn.execute(
        "SELECT s.id AS session_id, s.kind, s.expires_at, s.last_used_at, "
        "u.id, u.username, u.role, u.display_name "
        "FROM sessions s JOIN users u ON u.id = s.user_id "
        "WHERE s.token_hash = ?",
        (token_hash(token),),
    ).fetchone()
    if row is None:
        return None
    if row["expires_at"] and row["expires_at"] < now():
        return None
    with conn:
        conn.execute(
            "UPDATE sessions SET last_used_at = ? WHERE id = ?", (now(), row["session_id"])
        )
    return row


def revoke(conn: sqlite3.Connection, token: str) -> bool:
    with conn:
        cursor = conn.execute("DELETE FROM sessions WHERE token_hash = ?", (token_hash(token),))
    return cursor.rowcount > 0


def revoke_all(conn: sqlite3.Connection, user_id: int) -> int:
    with conn:
        cursor = conn.execute("DELETE FROM sessions WHERE user_id = ?", (user_id,))
    return cursor.rowcount


def list_sessions(conn: sqlite3.Connection, user_id: int):
    return conn.execute(
        "SELECT id, kind, created_at, expires_at, last_used_at FROM sessions "
        "WHERE user_id = ? ORDER BY created_at DESC",
        (user_id,),
    ).fetchall()
