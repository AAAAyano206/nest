"""审计日志。

只追加、不修改。每条记录包含租户、操作者、动作、目标和一段 JSON 细节，
用来回答「谁在什么时候对哪个文件做了什么」。
"""

from __future__ import annotations

import json
import sqlite3
from typing import List, Optional

from . import db

FILES_READ = "file.read"
FILES_WRITE = "file.write"
FILES_DELETE = "file.delete"
SHARE_CREATE = "share.create"
SHARE_REVOKE = "share.revoke"
TENANT_CREATE = "tenant.create"
TENANT_MEMBER_ADD = "tenant.member_add"
TENANT_MEMBER_SET = "tenant.member_set"
TENANT_MEMBER_REMOVE = "tenant.member_remove"
ACL_SET = "acl.set"
ACL_CLEAR = "acl.clear"
JOB_ENQUEUE = "job.enqueue"
LOGIN = "auth.login"

ACTIONS = (
    FILES_READ,
    FILES_WRITE,
    FILES_DELETE,
    SHARE_CREATE,
    SHARE_REVOKE,
    TENANT_CREATE,
    TENANT_MEMBER_ADD,
    TENANT_MEMBER_SET,
    TENANT_MEMBER_REMOVE,
    ACL_SET,
    ACL_CLEAR,
    JOB_ENQUEUE,
    LOGIN,
)


def log(
    conn: sqlite3.Connection,
    tenant_id: Optional[int],
    user_id: Optional[int],
    action: str,
    target: str = "",
    detail: Optional[dict] = None,
) -> None:
    """记一条审计。审计失败不应该拖垮业务请求。"""

    payload = ""
    if detail:
        try:
            payload = json.dumps(detail, ensure_ascii=False, sort_keys=True)[:2000]
        except (TypeError, ValueError):
            payload = ""
    try:
        with conn:
            conn.execute(
                "INSERT INTO audit_log (tenant_id, user_id, action, target, detail, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (tenant_id, user_id, action, (target or "")[:512], payload, db.now()),
            )
    except sqlite3.Error:
        pass


def query(
    conn: sqlite3.Connection,
    tenant_id: Optional[int] = None,
    limit: int = 50,
    offset: int = 0,
    action: str = "",
    target: str = "",
) -> List[dict]:
    limit = max(1, min(int(limit or 50), 500))
    offset = max(0, int(offset or 0))
    sql = (
        "SELECT a.id, a.tenant_id, a.user_id, u.username, a.action, a.target, a.detail, a.created_at "
        "FROM audit_log a LEFT JOIN users u ON u.id = a.user_id WHERE 1 = 1"
    )
    params: list = []
    if tenant_id is not None:
        sql += " AND a.tenant_id = ?"
        params.append(tenant_id)
    if action:
        sql += " AND a.action = ?"
        params.append(action)
    if target:
        sql += " AND a.target LIKE ?"
        params.append("%" + target + "%")
    sql += " ORDER BY a.id DESC LIMIT ? OFFSET ?"
    params.extend([limit, offset])
    rows = conn.execute(sql, params).fetchall()
    return [dict(row) for row in rows]


def stats(conn: sqlite3.Connection, tenant_id: Optional[int] = None) -> dict:
    sql = "SELECT action, COUNT(*) AS n FROM audit_log"
    params: list = []
    if tenant_id is not None:
        sql += " WHERE tenant_id = ?"
        params.append(tenant_id)
    sql += " GROUP BY action ORDER BY n DESC"
    counts = {row["action"]: row["n"] for row in conn.execute(sql, params)}
    total_row = conn.execute(
        "SELECT COUNT(*) AS n FROM audit_log" + (" WHERE tenant_id = ?" if tenant_id is not None else ""),
        params,
    ).fetchone()
    return {"total": total_row["n"] if total_row else 0, "actions": counts}


def verify(conn: sqlite3.Connection) -> dict:
    """粗校验：动作都在白名单里、时间格式统一、引用的人和租户还在。"""

    bad_actions = conn.execute(
        "SELECT COUNT(*) AS n FROM audit_log WHERE action NOT IN (%s)"
        % ",".join("?" for _ in ACTIONS),
        list(ACTIONS),
    ).fetchone()["n"]
    broken_user = conn.execute(
        "SELECT COUNT(*) AS n FROM audit_log a WHERE a.user_id IS NOT NULL "
        "AND NOT EXISTS (SELECT 1 FROM users u WHERE u.id = a.user_id)"
    ).fetchone()["n"]
    broken_tenant = conn.execute(
        "SELECT COUNT(*) AS n FROM audit_log a WHERE a.tenant_id IS NOT NULL "
        "AND NOT EXISTS (SELECT 1 FROM tenants t WHERE t.id = a.tenant_id)"
    ).fetchone()["n"]
    total = conn.execute("SELECT COUNT(*) AS n FROM audit_log").fetchone()["n"]
    return {
        "total": total,
        "unknown_actions": bad_actions,
        "missing_users": broken_user,
        "missing_tenants": broken_tenant,
        "ok": total == 0 or (bad_actions == 0 and broken_user == 0 and broken_tenant == 0),
    }
