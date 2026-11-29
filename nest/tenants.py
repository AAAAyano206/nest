"""租户与 RBAC。

资源仍然记在创建者名下（user_id），租户通过成员表把「同一组人」聚在一起：
读取时按租户成员聚合，写入时按角色判断权限。per-file ACL 可以给单个用户
在某条路径上临时提权（比如只读成员可以改一个共享目录）。
"""

from __future__ import annotations

import re
import sqlite3
from typing import List, Optional

from . import db

ROLES = ("owner", "admin", "editor", "viewer")
RANK = {"owner": 4, "admin": 3, "editor": 2, "viewer": 1}
# viewer 只读；editor 能写文件、分享；admin 能管成员和 ACL；owner 能删租户
CAPABILITIES = {
    "viewer": {"read"},
    "editor": {"read", "write", "delete", "share"},
    "admin": {"read", "write", "delete", "share", "members", "acl"},
    "owner": {"read", "write", "delete", "share", "members", "acl", "tenant"},
}
SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{1,31}$")


class TenantError(RuntimeError):
    """租户操作出错。"""


def can(role: Optional[str], capability: str) -> bool:
    if not role:
        return False
    return capability in CAPABILITIES.get(role, set())


def _slugify(name: str, fallback: str) -> str:
    slug = re.sub(r"[^a-z0-9_-]+", "-", (name or "").strip().lower()).strip("-_")
    if not slug:
        slug = fallback
    return slug[:32]


def create(conn: sqlite3.Connection, owner_user_id: int, slug: str, name: str = "") -> dict:
    slug = _slugify(slug, "team-%d" % owner_user_id)
    if conn.execute("SELECT 1 FROM tenants WHERE slug = ?", (slug,)).fetchone():
        raise TenantError("租户标识已被占用：%s" % slug)
    now = db.now()
    with conn:
        cursor = conn.execute(
            "INSERT INTO tenants (slug, name, owner_user_id, created_at) VALUES (?, ?, ?, ?)",
            (slug, name or slug, owner_user_id, now),
        )
        tenant_id = cursor.lastrowid
        conn.execute(
            "INSERT INTO tenant_members (tenant_id, user_id, role, created_at) VALUES (?, ?, 'owner', ?)",
            (tenant_id, owner_user_id, now),
        )
    return get(conn, slug)


def get(conn: sqlite3.Connection, slug_or_id) -> Optional[sqlite3.Row]:
    try:
        tenant_id = int(slug_or_id)
        row = conn.execute("SELECT * FROM tenants WHERE id = ?", (tenant_id,)).fetchone()
        if row:
            return row
    except (TypeError, ValueError):
        pass
    return conn.execute("SELECT * FROM tenants WHERE slug = ?", (str(slug_or_id),)).fetchone()


def personal(conn: sqlite3.Connection, user: sqlite3.Row) -> sqlite3.Row:
    """拿到（必要时创建）用户的个人租户。"""

    row = conn.execute(
        "SELECT * FROM tenants WHERE owner_user_id = ? AND slug = ?",
        (user["id"], user["username"]),
    ).fetchone()
    if row:
        return row
    row = conn.execute("SELECT * FROM tenants WHERE owner_user_id = ?", (user["id"],)).fetchone()
    if row:
        return row
    slug = _slugify(user["username"], "user-%d" % user["id"])
    if conn.execute("SELECT 1 FROM tenants WHERE slug = ?", (slug,)).fetchone():
        slug = "%s-%d" % (slug, user["id"])
    try:
        with conn:
            cursor = conn.execute(
                "INSERT INTO tenants (slug, name, owner_user_id, created_at) VALUES (?, ?, ?, ?)",
                (slug, user["username"], user["id"], db.now()),
            )
            conn.execute(
                "INSERT INTO tenant_members (tenant_id, user_id, role, created_at) "
                "VALUES (?, ?, 'owner', ?)",
                (cursor.lastrowid, user["id"], db.now()),
            )
    except sqlite3.IntegrityError:
        # 并发首连：另一个请求已经建好了，直接读回来
        row = conn.execute("SELECT * FROM tenants WHERE owner_user_id = ?", (user["id"],)).fetchone()
        if row:
            return row
        raise
    return conn.execute("SELECT * FROM tenants WHERE slug = ?", (slug,)).fetchone()


def list_for(conn: sqlite3.Connection, user_id: int) -> List[dict]:
    rows = conn.execute(
        "SELECT t.*, m.role AS role FROM tenants t JOIN tenant_members m ON m.tenant_id = t.id "
        "WHERE m.user_id = ? ORDER BY t.created_at",
        (user_id,),
    ).fetchall()
    return [dict(row) for row in rows]


def members(conn: sqlite3.Connection, tenant_id: int) -> List[dict]:
    rows = conn.execute(
        "SELECT u.id AS user_id, u.username, u.display_name, m.role, m.created_at "
        "FROM tenant_members m JOIN users u ON u.id = m.user_id "
        "WHERE m.tenant_id = ? ORDER BY m.created_at",
        (tenant_id,),
    ).fetchall()
    return [dict(row) for row in rows]


def role_of(conn: sqlite3.Connection, tenant_id: int, user_id: int) -> Optional[str]:
    row = conn.execute(
        "SELECT role FROM tenant_members WHERE tenant_id = ? AND user_id = ?",
        (tenant_id, user_id),
    ).fetchone()
    return row["role"] if row else None


def add_member(conn: sqlite3.Connection, tenant_id: int, user_id: int, role: str = "viewer") -> None:
    if role not in ROLES or role == "owner":
        raise TenantError("成员角色只能是 admin / editor / viewer")
    if not conn.execute("SELECT 1 FROM users WHERE id = ?", (user_id,)).fetchone():
        raise TenantError("用户不存在")
    with conn:
        conn.execute(
            "INSERT INTO tenant_members (tenant_id, user_id, role, created_at) VALUES (?, ?, ?, ?) "
            "ON CONFLICT(tenant_id, user_id) DO UPDATE SET role = excluded.role",
            (tenant_id, user_id, role, db.now()),
        )


def set_role(conn: sqlite3.Connection, tenant_id: int, user_id: int, role: str) -> None:
    if role not in ROLES:
        raise TenantError("未知角色：%s" % role)
    current = role_of(conn, tenant_id, user_id)
    if current is None:
        raise TenantError("这个用户不在租户里")
    if current == "owner" and role != "owner":
        owners = conn.execute(
            "SELECT COUNT(*) AS n FROM tenant_members WHERE tenant_id = ? AND role = 'owner'",
            (tenant_id,),
        ).fetchone()["n"]
        if owners <= 1:
            raise TenantError("至少要留一个 owner")
    with conn:
        conn.execute(
            "UPDATE tenant_members SET role = ? WHERE tenant_id = ? AND user_id = ?",
            (role, tenant_id, user_id),
        )


def remove_member(conn: sqlite3.Connection, tenant_id: int, user_id: int) -> bool:
    role = role_of(conn, tenant_id, user_id)
    if role is None:
        return False
    if role == "owner":
        owners = conn.execute(
            "SELECT COUNT(*) AS n FROM tenant_members WHERE tenant_id = ? AND role = 'owner'",
            (tenant_id,),
        ).fetchone()["n"]
        if owners <= 1:
            raise TenantError("不能移除最后一个 owner")
    with conn:
        cursor = conn.execute(
            "DELETE FROM tenant_members WHERE tenant_id = ? AND user_id = ?", (tenant_id, user_id)
        )
    return cursor.rowcount > 0


def tenant_user_ids(conn: sqlite3.Connection, tenant_id: int) -> List[int]:
    rows = conn.execute(
        "SELECT user_id FROM tenant_members WHERE tenant_id = ?", (tenant_id,)
    ).fetchall()
    return [row["user_id"] for row in rows]


# ---------- per-file ACL ----------


def set_acl(conn: sqlite3.Connection, tenant_id: int, path: str, user_id: int, role: str) -> None:
    if role not in ("viewer", "editor"):
        raise TenantError("ACL 角色只能是 viewer 或 editor")
    if role_of(conn, tenant_id, user_id) is None:
        raise TenantError("要先把这个用户加进租户")
    with conn:
        conn.execute(
            "INSERT INTO file_acl (tenant_id, path, user_id, role, created_at) VALUES (?, ?, ?, ?, ?) "
            "ON CONFLICT(tenant_id, path, user_id) DO UPDATE SET role = excluded.role",
            (tenant_id, path, user_id, role, db.now()),
        )


def clear_acl(conn: sqlite3.Connection, tenant_id: int, path: str, user_id: int) -> bool:
    with conn:
        cursor = conn.execute(
            "DELETE FROM file_acl WHERE tenant_id = ? AND path = ? AND user_id = ?",
            (tenant_id, path, user_id),
        )
    return cursor.rowcount > 0


def acl_role(conn: sqlite3.Connection, tenant_id: int, path: str, user_id: int) -> Optional[str]:
    row = conn.execute(
        "SELECT role FROM file_acl WHERE tenant_id = ? AND path = ? AND user_id = ?",
        (tenant_id, path, user_id),
    ).fetchone()
    return row["role"] if row else None


def effective_role(conn: sqlite3.Connection, tenant_id: int, path: str, user_id: int) -> Optional[str]:
    base = role_of(conn, tenant_id, user_id)
    override = acl_role(conn, tenant_id, path, user_id)
    if override and (base is None or RANK[override] > RANK[base]):
        return override
    return base


def acl_entries(conn: sqlite3.Connection, tenant_id: int, path: str = "") -> List[dict]:
    sql = (
        "SELECT a.*, u.username FROM file_acl a JOIN users u ON u.id = a.user_id "
        "WHERE a.tenant_id = ?"
    )
    params: list = [tenant_id]
    if path:
        sql += " AND a.path = ?"
        params.append(path)
    rows = conn.execute(sql + " ORDER BY a.path, u.username", params).fetchall()
    return [dict(row) for row in rows]


def resolve(conn: sqlite3.Connection, user: sqlite3.Row, slug: str = "") -> sqlite3.Row:
    """把请求里的租户标识解析成租户行；空字符串表示个人租户。"""

    if not slug or slug in ("personal", "me"):
        tenant = personal(conn, user)
        if tenant is None:
            raise TenantError("无法创建个人租户")
        return tenant
    tenant = get(conn, slug)
    if tenant is None:
        raise TenantError("租户不存在：%s" % slug)
    if role_of(conn, tenant["id"], user["id"]) is None:
        raise TenantError("不在这个租户里")
    return tenant
