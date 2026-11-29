"""HTTP API v1。

路由是手写的小表：method + 正则。认证走 Bearer token，
每个请求开一个短连接，避免 SQLite 跨线程报错。
"""

from __future__ import annotations

import json
import re
import sqlite3
import sys
import time
import traceback
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Callable, Dict, List, Optional
from urllib.parse import parse_qs, unquote, urlparse

from . import audit, circuit, ratelimit, shares, slo, tenants, __version__, auth, db, jobs, ops, search, storage, web
from .config import MAX_BODY, Config


class ApiError(RuntimeError):
    def __init__(self, status: int, code: str, message: str):
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message


@dataclass
class Request:
    method: str
    path: str
    query: Dict[str, List[str]]
    headers: Dict[str, str]
    body: bytes
    params: Dict[str, str] = field(default_factory=dict)
    token: str = ""
    user: Optional[sqlite3.Row] = None
    tenant: Optional[sqlite3.Row] = None
    member_ids: List[int] = field(default_factory=list)
    app_config: Optional[Config] = None
    app: Optional[object] = None


@dataclass
class Response:
    status: int = 200
    body: bytes = b""
    headers: Dict[str, str] = field(default_factory=dict)
    content_type: str = "application/json; charset=utf-8"


def json_response(payload, status: int = 200) -> Response:
    return Response(status=status, body=json.dumps(payload, ensure_ascii=False).encode("utf-8"))


def _rate_key(request: Request) -> str:
    token = request.headers.get("authorization") or request.headers.get("x-nest-token") or ""
    if token.lower().startswith("bearer "):
        token = token[7:]
    return (token or request.query.get("token", [""])[0] or "anon")[:12]


def error_response(status: int, code: str, message: str) -> Response:
    return json_response({"error": {"code": code, "message": message}}, status=status)


ROUTES: List[tuple] = []


def route(method: str, pattern: str, auth_required: bool = True):
    def register(handler):
        ROUTES.append((method, re.compile(pattern), auth_required, handler))
        return handler

    return register


def _json_body(request: Request) -> dict:
    try:
        payload = json.loads(request.body.decode("utf-8") or "{}")
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise ApiError(400, "bad_json", "请求体不是合法的 JSON")
    if not isinstance(payload, dict):
        raise ApiError(400, "bad_json", "请求体必须是 JSON 对象")
    return payload


def _require(conn, request: Request, capability: str, path: str = "") -> str:
    """检查当前用户在（可选路径的）作用域里有没有这个权限，返回生效角色。"""

    if request.tenant is None or request.user is None:
        raise ApiError(403, "forbidden", "没有租户上下文")
    tenant_id = request.tenant["id"]
    role = (
        tenants.effective_role(conn, tenant_id, path, request.user["id"])
        if path
        else tenants.role_of(conn, tenant_id, request.user["id"])
    )
    if not tenants.can(role, capability):
        raise ApiError(403, "forbidden", "当前角色（%s）不能执行这个操作" % (role or "none"))
    return role or ""


def _token_from(request: Request) -> str:
    header = request.headers.get("authorization", "")
    if header.lower().startswith("bearer "):
        return header[7:].strip()
    return request.headers.get("x-nest-token", "") or request.query.get("token", [""])[0]


@route("GET", r"^/$", auth_required=False)
def index_page(conn, request: Request) -> Response:
    return Response(body=web.PAGE.encode("utf-8"), content_type="text/html; charset=utf-8")


@route("GET", r"^/manifest.webmanifest$", auth_required=False)
def manifest(conn, request: Request) -> Response:
    return Response(
        body=web.MANIFEST.encode("utf-8"), content_type="application/manifest+json; charset=utf-8"
    )


@route("GET", r"^/sw.js$", auth_required=False)
def service_worker(conn, request: Request) -> Response:
    return Response(
        body=web.SW.encode("utf-8"), content_type="application/javascript; charset=utf-8"
    )


@route("GET", r"^/icon.svg$", auth_required=False)
def icon(conn, request: Request) -> Response:
    return Response(body=web.ICON.encode("utf-8"), content_type="image/svg+xml; charset=utf-8")


@route("GET", r"^/metrics$", auth_required=False)
def metrics(conn, request: Request) -> Response:
    return Response(body=ops.metrics_text(conn, request.app_config).encode("utf-8"),
                    content_type="text/plain; version=0.0.4; charset=utf-8")


@route("GET", r"^/api/v1/diag$")
def diag(conn, request: Request) -> Response:
    return json_response(ops.diag(conn, request.app_config))


@route("GET", r"^/api/v1/health$", auth_required=False)
def health(conn, request: Request) -> Response:
    return json_response(
        {"ok": True, "name": "nest", "version": __version__, "schema": db.SCHEMA_VERSION}
    )


@route("POST", r"^/api/v1/auth/register$", auth_required=False)
def register(conn, request: Request) -> Response:
    payload = _json_body(request)
    username = str(payload.get("username") or "").strip()
    password = str(payload.get("password") or "")
    display_name = str(payload.get("display_name") or "")
    role = "admin" if auth.user_count(conn) == 0 else "member"
    user = auth.create_user(conn, username, password, display_name=display_name, role=role)
    token, expires = auth.create_session(conn, user["id"], kind="web")
    return json_response(
        {
            "user": {"id": user["id"], "username": user["username"], "role": user["role"]},
            "token": token,
            "expires_at": expires,
        },
        status=201,
    )


@route("POST", r"^/api/v1/auth/login$", auth_required=False)
def login(conn, request: Request) -> Response:
    payload = _json_body(request)
    user, token, expires = auth.login(
        conn, str(payload.get("username") or ""), str(payload.get("password") or "")
    )
    return json_response(
        {
            "user": {"id": user["id"], "username": user["username"], "role": user["role"]},
            "token": token,
            "expires_at": expires,
        }
    )


@route("POST", r"^/api/v1/auth/logout$")
def logout(conn, request: Request) -> Response:
    auth.revoke(conn, request.token)
    return Response(status=204)


@route("GET", r"^/api/v1/me$")
def me(conn, request: Request) -> Response:
    user = request.user
    return json_response(
        {
            "id": user["id"],
            "username": user["username"],
            "role": user["role"],
            "display_name": user["display_name"],
            "sessions": len(auth.list_sessions(conn, user["id"])),
        }
    )


def _user_by_name(conn, username: str):
    row = conn.execute("SELECT * FROM users WHERE username = ?", (username,)).fetchone()
    if row is None:
        raise ApiError(404, "no_user", "没有这个用户：%s" % username)
    return row


def _tenant_payload(conn, tenant, user_id: int) -> dict:
    return {
        "id": tenant["id"],
        "slug": tenant["slug"],
        "name": tenant["name"],
        "owner_user_id": tenant["owner_user_id"],
        "created_at": tenant["created_at"],
        "role": tenants.role_of(conn, tenant["id"], user_id),
        "members": tenants.members(conn, tenant["id"]),
    }


@route("POST", r"^/api/v1/tenants$")
def tenant_create(conn, request: Request) -> Response:
    payload = _json_body(request)
    slug = str(payload.get("slug") or payload.get("name") or "").strip()
    if not slug:
        raise ApiError(400, "bad_request", "需要 slug 或 name")
    try:
        tenant = tenants.create(conn, request.user["id"], slug, str(payload.get("name") or ""))
    except tenants.TenantError as exc:
        raise ApiError(409, "tenant_conflict", str(exc))
    audit.log(conn, tenant["id"], request.user["id"], audit.TENANT_CREATE, tenant["slug"])
    return json_response(_tenant_payload(conn, tenant, request.user["id"]), status=201)


@route("GET", r"^/api/v1/tenants$")
def tenant_list(conn, request: Request) -> Response:
    rows = tenants.list_for(conn, request.user["id"])
    return json_response(
        {
            "current": request.tenant["slug"] if request.tenant else "",
            "tenants": [
                {"id": row["id"], "slug": row["slug"], "name": row["name"], "role": row["role"]}
                for row in rows
            ],
        }
    )


@route("GET", r"^/api/v1/tenants/(?P<slug>[a-z0-9_-]{1,32})$")
def tenant_show(conn, request: Request) -> Response:
    tenant = tenants.get(conn, request.params["slug"])
    if tenant is None or tenants.role_of(conn, tenant["id"], request.user["id"]) is None:
        raise ApiError(404, "not_found", "租户不存在")
    return json_response(_tenant_payload(conn, tenant, request.user["id"]))


@route("GET", r"^/api/v1/tenants/(?P<slug>[a-z0-9_-]{1,32})/members$")
def tenant_members(conn, request: Request) -> Response:
    tenant = tenants.get(conn, request.params["slug"])
    if tenant is None or tenants.role_of(conn, tenant["id"], request.user["id"]) is None:
        raise ApiError(404, "not_found", "租户不存在")
    return json_response({"tenant": tenant["slug"], "members": tenants.members(conn, tenant["id"])})


@route("POST", r"^/api/v1/tenants/(?P<slug>[a-z0-9_-]{1,32})/members$")
def tenant_member_add(conn, request: Request) -> Response:
    tenant = tenants.get(conn, request.params["slug"])
    if tenant is None:
        raise ApiError(404, "not_found", "租户不存在")
    role = tenants.role_of(conn, tenant["id"], request.user["id"])
    if not tenants.can(role, "members"):
        raise ApiError(403, "forbidden", "需要 admin 或 owner 才能管理成员")
    payload = _json_body(request)
    target = _user_by_name(conn, str(payload.get("username") or ""))
    member_role = str(payload.get("role") or "viewer")
    try:
        tenants.add_member(conn, tenant["id"], target["id"], member_role)
    except tenants.TenantError as exc:
        raise ApiError(400, "bad_member", str(exc))
    audit.log(conn, tenant["id"], request.user["id"], audit.TENANT_MEMBER_ADD, target["username"],
              {"role": member_role})
    return json_response({"tenant": tenant["slug"], "members": tenants.members(conn, tenant["id"])}, status=201)


@route("PATCH", r"^/api/v1/tenants/(?P<slug>[a-z0-9_-]{1,32})/members/(?P<username>[A-Za-z0-9_.-]{2,32})$")
def tenant_member_set(conn, request: Request) -> Response:
    tenant = tenants.get(conn, request.params["slug"])
    if tenant is None:
        raise ApiError(404, "not_found", "租户不存在")
    if not tenants.can(tenants.role_of(conn, tenant["id"], request.user["id"]), "members"):
        raise ApiError(403, "forbidden", "需要 admin 或 owner 才能管理成员")
    target = _user_by_name(conn, request.params["username"])
    role = str(_json_body(request).get("role") or "")
    try:
        tenants.set_role(conn, tenant["id"], target["id"], role)
    except tenants.TenantError as exc:
        raise ApiError(400, "bad_member", str(exc))
    audit.log(conn, tenant["id"], request.user["id"], audit.TENANT_MEMBER_SET, target["username"],
              {"role": role})
    return json_response({"tenant": tenant["slug"], "members": tenants.members(conn, tenant["id"])})


@route("DELETE", r"^/api/v1/tenants/(?P<slug>[a-z0-9_-]{1,32})/members/(?P<username>[A-Za-z0-9_.-]{2,32})$")
def tenant_member_remove(conn, request: Request) -> Response:
    tenant = tenants.get(conn, request.params["slug"])
    if tenant is None:
        raise ApiError(404, "not_found", "租户不存在")
    if not tenants.can(tenants.role_of(conn, tenant["id"], request.user["id"]), "members"):
        raise ApiError(403, "forbidden", "需要 admin 或 owner 才能管理成员")
    target = _user_by_name(conn, request.params["username"])
    try:
        removed = tenants.remove_member(conn, tenant["id"], target["id"])
    except tenants.TenantError as exc:
        raise ApiError(400, "bad_member", str(exc))
    if not removed:
        raise ApiError(404, "not_found", "这个用户不在租户里")
    audit.log(conn, tenant["id"], request.user["id"], audit.TENANT_MEMBER_REMOVE, target["username"])
    return Response(status=204)


@route("GET", r"^/api/v1/files/(?P<path>.+)/acl$")
def file_acl_list(conn, request: Request) -> Response:
    path = unquote(request.params["path"])
    _require(conn, request, "read", path)
    return json_response({"path": path, "acl": tenants.acl_entries(conn, request.tenant["id"], path)})


@route("PUT", r"^/api/v1/files/(?P<path>.+)/acl$")
def file_acl_set(conn, request: Request) -> Response:
    path = unquote(request.params["path"])
    if not tenants.can(tenants.role_of(conn, request.tenant["id"], request.user["id"]), "acl"):
        raise ApiError(403, "forbidden", "需要 admin 或 owner 才能设置 ACL")
    payload = _json_body(request)
    target = _user_by_name(conn, str(payload.get("username") or ""))
    role = str(payload.get("role") or "viewer")
    try:
        tenants.set_acl(conn, request.tenant["id"], path, target["id"], role)
    except tenants.TenantError as exc:
        raise ApiError(400, "bad_acl", str(exc))
    audit.log(conn, request.tenant["id"], request.user["id"], audit.ACL_SET, path,
              {"user": target["username"], "role": role})
    return json_response({"path": path, "acl": tenants.acl_entries(conn, request.tenant["id"], path)})


@route("DELETE", r"^/api/v1/files/(?P<path>.+)/acl/(?P<username>[A-Za-z0-9_.-]{2,32})$")
def file_acl_clear(conn, request: Request) -> Response:
    path = unquote(request.params["path"])
    if not tenants.can(tenants.role_of(conn, request.tenant["id"], request.user["id"]), "acl"):
        raise ApiError(403, "forbidden", "需要 admin 或 owner 才能设置 ACL")
    target = _user_by_name(conn, request.params["username"])
    if not tenants.clear_acl(conn, request.tenant["id"], path, target["id"]):
        raise ApiError(404, "not_found", "没有这条 ACL")
    audit.log(conn, request.tenant["id"], request.user["id"], audit.ACL_CLEAR, path,
              {"user": target["username"]})
    return Response(status=204)


@route("GET", r"^/api/v1/audit$")
def audit_list(conn, request: Request) -> Response:
    _require(conn, request, "read")
    try:
        limit = int(request.query.get("limit", ["50"])[0] or 50)
        offset = int(request.query.get("offset", ["0"])[0] or 0)
    except ValueError:
        raise ApiError(400, "bad_query", "limit / offset 要是整数")
    entries = audit.query(
        conn,
        request.tenant["id"],
        limit=limit,
        offset=offset,
        action=(request.query.get("action", [""])[0] or ""),
        target=(request.query.get("target", [""])[0] or ""),
    )
    return json_response({"entries": entries, "stats": audit.stats(conn, request.tenant["id"])})


@route("GET", r"^/api/v1/files$")
def files_list(conn, request: Request) -> Response:
    _require(conn, request, "read")
    return json_response(
        {
            "tenant": request.tenant["slug"],
            "role": tenants.role_of(conn, request.tenant["id"], request.user["id"]),
            "files": storage.list_files(conn, request.user["id"], request.member_ids),
        }
    )


@route("PUT", r"^/api/v1/files/(?P<path>.+)$")
def file_put(conn, request: Request) -> Response:
    path = unquote(request.params["path"])
    _require(conn, request, "write", path)
    result = storage.put_file(
        conn,
        request.app_blobs,
        request.user["id"],
        path,
        request.body,
        note=unquote(request.headers.get("x-nest-note", "")),
    )
    audit.log(conn, request.tenant["id"], request.user["id"], audit.FILES_WRITE, path,
              {"sha": result["sha"], "size": result["size"], "version": result["version"]})
    return json_response(result, status=201)


@route("GET", r"^/api/v1/files/(?P<path>.+)/versions$")
def file_versions(conn, request: Request) -> Response:
    path = unquote(request.params["path"])
    _require(conn, request, "read", path)
    return json_response(
        {"path": path, "versions": storage.history(conn, request.user["id"], path, request.member_ids)}
    )


@route("GET", r"^/api/v1/files/(?P<path>.+)$")
def file_get(conn, request: Request) -> Response:
    path = unquote(request.params["path"])
    version_id = request.query.get("v", [""])[0]
    _require(conn, request, "read", path)
    _file_row, version = storage.resolve(
        conn, request.user["id"], path, version_id, request.member_ids
    )
    try:
        body = storage.read_blob(request.app_blobs, version["sha"])
    except storage.StorageError as exc:
        raise ApiError(410, "blob_missing", str(exc))
    return Response(
        status=200,
        body=body,
        content_type="application/octet-stream",
        headers={
            "X-Nest-Sha": version["sha"],
            "X-Nest-Version": version["id"],
            "X-Nest-Size": str(version["size"]),
        },
    )


@route("DELETE", r"^/api/v1/files/(?P<path>.+)$")
def file_delete(conn, request: Request) -> Response:
    path = unquote(request.params["path"])
    _require(conn, request, "delete", path)
    if not storage.delete_file(conn, request.user["id"], path, request.member_ids):
        raise ApiError(404, "not_found", "文件不存在：%s" % path)
    audit.log(conn, request.tenant["id"], request.user["id"], audit.FILES_DELETE, path)
    return Response(status=204)


@route("GET", r"^/api/v1/slo$")
def slo_status(conn, request: Request) -> Response:
    payload = slo.snapshot()
    app = request.app
    payload["rate_limit"] = {
        "enabled": bool(app and app.limiter.enabled),
        "count": app.limiter.count if app else 0,
        "window": app.limiter.window if app else 0,
    }
    payload["circuits"] = [breaker.snapshot() for breaker in (app.circuits.values() if app else [])]
    return json_response(payload)


@route("GET", r"^/api/v1/stats$")
def stats(conn, request: Request) -> Response:
    payload = storage.stats(conn, request.app_blobs)
    payload["users"] = auth.user_count(conn)
    payload["schema"] = db.current_version(conn)
    payload["tenant"] = request.tenant["slug"]
    payload["search"] = search.stats(conn, request.user["id"])
    payload["version"] = __version__
    return json_response(payload)


@route("GET", r"^/api/v1/search$")
def search_files(conn, request: Request) -> Response:
    query = request.query.get("q", [""])[0].strip()
    if not query:
        raise ApiError(400, "bad_query", "缺少 q 参数")
    try:
        limit = int(request.query.get("limit", ["20"])[0] or 20)
    except ValueError:
        raise ApiError(400, "bad_query", "limit 要是整数")
    mode = (request.query.get("mode", ["hybrid"])[0] or "hybrid").lower()
    if mode not in ("hybrid", "fts", "vector"):
        raise ApiError(400, "bad_query", "mode 只能是 hybrid、fts 或 vector")
    results = search.search(
        conn,
        request.user["id"],
        query,
        limit,
        mode=mode,
        path=(request.query.get("path", [""])[0] or ""),
        ext=(request.query.get("ext", [""])[0] or ""),
        since=(request.query.get("since", [""])[0] or ""),
        member_ids=request.member_ids,
    )
    return json_response({"query": query, "count": len(results), "results": results})


@route("POST", r"^/api/v1/files/(?P<path>.+)/commit$")
def file_commit(conn, request: Request) -> Response:
    path = unquote(request.params["path"])
    payload = _json_body(request)
    sha = str(payload.get("sha") or "")
    if len(sha) != 64:
        raise ApiError(400, "bad_request", "sha 要是 64 位 hex")
    result = storage.commit_blob(
        conn, request.app_blobs, request.user["id"], path, sha, note=str(payload.get("note") or "")
    )
    return json_response(result, status=201)


@route("POST", r"^/api/v1/jobs$")
def job_create(conn, request: Request) -> Response:
    payload = _json_body(request)
    kind = str(payload.get("kind") or "").strip()
    if not kind:
        raise ApiError(400, "bad_request", "缺少 kind")
    try:
        job = jobs.enqueue(
            conn,
            request.user["id"],
            kind,
            payload.get("payload") or {},
            delay=float(payload.get("delay") or 0),
            max_attempts=int(payload.get("max_attempts") or jobs.MAX_ATTEMPTS),
        )
    except jobs.JobError as exc:
        raise ApiError(400, "bad_job", str(exc))
    return json_response(job, status=201)


@route("GET", r"^/api/v1/jobs$")
def job_list(conn, request: Request) -> Response:
    status = request.query.get("status", [""])[0]
    try:
        limit = int(request.query.get("limit", ["50"])[0] or 50)
    except ValueError:
        raise ApiError(400, "bad_query", "limit 要是整数")
    rows = jobs.list_jobs(conn, request.user["id"], status, limit)
    return json_response({"jobs": rows, "count": len(rows), "kinds": jobs.kinds()})


@route("POST", r"^/api/v1/jobs/(?P<job_id>[0-9a-f]+)/cancel$")
def job_cancel(conn, request: Request) -> Response:
    if not jobs.cancel(conn, request.user["id"], request.params["job_id"]):
        raise ApiError(404, "job_not_found", "任务不存在或已经结束")
    return Response(status=204)


@route("GET", r"^/api/v1/jobs/(?P<job_id>[0-9a-f]+)$")
def job_show(conn, request: Request) -> Response:
    job = jobs.get(conn, request.user["id"], request.params["job_id"])
    if job is None:
        raise ApiError(404, "job_not_found", "任务不存在")
    return json_response(job)


@route("GET", r"^/api/v1/changes$")
def changes_list(conn, request: Request) -> Response:
    try:
        since = int(request.query.get("since", ["0"])[0] or 0)
        limit = int(request.query.get("limit", ["500"])[0] or 500)
    except ValueError:
        raise ApiError(400, "bad_query", "since / limit 要是整数")
    limit = max(1, min(1000, limit))
    rows = storage.changes(conn, request.user["id"], since, limit)
    return json_response({"changes": rows, "latest": storage.latest_seq(conn, request.user["id"])})


@route("POST", r"^/api/v1/blobs/check$")
def blobs_check(conn, request: Request) -> Response:
    payload = _json_body(request)
    shas = payload.get("shas") or []
    if not isinstance(shas, list):
        raise ApiError(400, "bad_request", "shas 要是数组")
    missing = [str(sha) for sha in shas if not storage.has_blob(request.app_blobs, str(sha))]
    return json_response({"missing": missing})


@route("PUT", r"^/api/v1/blobs/(?P<sha>[0-9a-f]{64})$")
def blob_put(conn, request: Request) -> Response:
    sha = request.params["sha"]
    if storage.sha256_bytes(request.body) != sha:
        raise ApiError(400, "sha_mismatch", "内容与 sha 对不上")
    stored = storage.store_blob(conn, request.app_blobs, request.body)
    return json_response({"sha": stored, "size": len(request.body)}, status=201)


@route("GET", r"^/api/v1/blobs/(?P<sha>[0-9a-f]{64})$")
def blob_get(conn, request: Request) -> Response:
    sha = request.params["sha"]
    try:
        body = storage.read_blob(request.app_blobs, sha)
    except storage.StorageError as exc:
        raise ApiError(404, "not_found", str(exc))
    return Response(
        status=200,
        body=body,
        content_type="application/octet-stream",
        headers={"X-Nest-Sha": sha},
    )


class App:
    """把配置、路由和请求日志黏在一起。"""

    def __init__(self, config: Config):
        self.config = config.ensure()
        self.blobs = config.blobs_dir
        self.limiter = ratelimit.from_env()
        self.circuits = {}

    def breaker(self, name: str) -> circuit.CircuitBreaker:
        if name not in self.circuits:
            self.circuits[name] = circuit.CircuitBreaker(name)
        return self.circuits[name]

    def dispatch(self, method: str, target: str, headers: Dict[str, str], body: bytes) -> Response:
        started = time.time()
        response = self._dispatch(method, target, headers, body)
        slo.record((time.time() - started) * 1000, ok=response.status < 500)
        return response

    def _dispatch(self, method: str, target: str, headers: Dict[str, str], body: bytes) -> Response:
        parsed = urlparse(target)
        path = parsed.path or "/"
        query = parse_qs(parsed.query or "")
        request = Request(
            method=method.upper(),
            path=path,
            query=query,
            headers={key.lower(): value for key, value in headers.items()},
            body=body,
        )
        try:
            match = None
            for route_method, pattern, auth_required, handler in ROUTES:
                if route_method != request.method:
                    continue
                candidate = pattern.match(path)
                if candidate:
                    match = (auth_required, handler, candidate)
                    break
            if match is None:
                raise ApiError(404, "not_found", "没有这个接口：%s %s" % (request.method, path))

            auth_required, handler, candidate = match
            request.params = {key: value for key, value in candidate.groupdict().items()}
            allowed, retry_after = self.limiter.allow(_rate_key(request))
            if not allowed:
                response = error_response(429, "rate_limited", "请求太快了，%.1f 秒后再试" % retry_after)
                response.headers["Retry-After"] = str(int(retry_after) + 1)
                return response
            conn = db.open_db(self.config.home)
            try:
                if auth_required:
                    request.token = _token_from(request)
                    user = auth.authenticate(conn, request.token)
                    if user is None:
                        raise ApiError(401, "unauthorized", "需要一个有效的 token")
                    request.user = user
                    hint = request.headers.get("x-nest-tenant", "") or request.query.get("tenant", [""])[0]
                    try:
                        request.tenant = tenants.resolve(conn, user, hint)
                    except tenants.TenantError as exc:
                        raise ApiError(403, "tenant_denied", str(exc))
                    request.member_ids = tenants.tenant_user_ids(conn, request.tenant["id"])
                request.app = self
                request.app_blobs = self.blobs  # type: ignore[attr-defined]
                request.app_config = self.config  # type: ignore[attr-defined]
                response = handler(conn, request)
            finally:
                conn.close()
            return response
        except ApiError as exc:
            return error_response(exc.status, exc.code, exc.message)
        except auth.AuthError as exc:
            return error_response(400, "auth_error", str(exc))
        except storage.StorageError as exc:
            return error_response(404, "storage_error", str(exc))
        except Exception:  # pragma: no cover - 兜底
            traceback.print_exc()
            return error_response(500, "internal", "服务端出错了")

    def handle(self, method: str, target: str, headers: Dict[str, str], body: bytes) -> Response:
        started = time.time()
        response = self.dispatch(method, target, headers, body)
        ops.record_request(method.upper(), response.status)
        elapsed = (time.time() - started) * 1000
        print(
            "%s %s -> %d (%.1f ms)" % (method.upper(), target, response.status, elapsed),
            file=sys.stderr,
        )
        return response


def make_handler(app: App):
    class Handler(BaseHTTPRequestHandler):
        server_version = "nest/%s" % __version__
        protocol_version = "HTTP/1.1"

        def _read_body(self) -> bytes:
            length = int(self.headers.get("content-length") or 0)
            if length > MAX_BODY:
                return None  # 交给调用方报 413
            return self.rfile.read(length) if length else b""

        def _send(self, response: Response) -> None:
            self.send_response(response.status)
            self.send_header("Content-Type", response.content_type)
            self.send_header("Content-Length", str(len(response.body)))
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Access-Control-Allow-Headers", "Authorization, Content-Type, X-Nest-Token, X-Nest-Note")
            self.send_header("Access-Control-Allow-Methods", "GET, PUT, POST, DELETE, OPTIONS")
            self.send_header("Access-Control-Expose-Headers", "X-Nest-Sha, X-Nest-Version, X-Nest-Size")
            for key, value in response.headers.items():
                self.send_header(key, value)
            self.end_headers()
            if response.body:
                self.wfile.write(response.body)

        def do_OPTIONS(self) -> None:  # noqa: N802
            self._send(Response(status=204))

        def _sse(self) -> None:
            """变更事件流（SSE）：比 WebSocket 省事，curl / 浏览器都能读。"""

            from urllib.parse import parse_qs as _parse_qs

            parsed = urlparse(self.path)
            query = _parse_qs(parsed.query or "")
            token = (dict(self.headers).get("Authorization") or "")[7:].strip()
            if not token:
                token = (query.get("token") or [""])[0]
            try:
                since = int((query.get("since") or ["0"])[0] or 0)
            except ValueError:
                since = 0
            conn = db.open_db(app.config.home)
            user = auth.authenticate(conn, token)
            if user is None:
                conn.close()
                self._send(error_response(401, "unauthorized", "需要一个有效的 token"))
                return
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Connection", "close")
            self.send_header("Access-Control-Allow-Origin", "*")
            self.end_headers()
            try:
                while True:
                    rows = storage.changes(conn, user["id"], since, 100)
                    if rows:
                        for row in rows:
                            since = int(row["seq"])
                            payload = json.dumps(row, ensure_ascii=False)
                            self.wfile.write(
                                ("id: %d\ndata: %s\n\n" % (row["seq"], payload)).encode("utf-8")
                            )
                        self.wfile.flush()
                    else:
                        self.wfile.write(b": ping\n\n")
                        self.wfile.flush()
                        time.sleep(2)
            except (BrokenPipeError, ConnectionResetError):
                pass
            finally:
                conn.close()

        def do_GET(self) -> None:  # noqa: N802
            if urlparse(self.path).path == "/api/v1/events":
                self._sse()
                return
            self._send(app.handle("GET", self.path, dict(self.headers), b""))

        def do_POST(self) -> None:  # noqa: N802
            body = self._read_body()
            if body is None:
                self._send(error_response(413, "too_large", "请求体超过 %d 字节" % MAX_BODY))
                return
            self._send(app.handle("POST", self.path, dict(self.headers), body))

        def do_PUT(self) -> None:  # noqa: N802
            body = self._read_body()
            if body is None:
                self._send(error_response(413, "too_large", "请求体超过 %d 字节" % MAX_BODY))
                return
            self._send(app.handle("PUT", self.path, dict(self.headers), body))

        def do_DELETE(self) -> None:  # noqa: N802
            self._send(app.handle("DELETE", self.path, dict(self.headers), b""))

        def log_message(self, fmt, *args):  # 静音默认日志，App.handle 已经打了
            return

    return Handler


def serve(config: Config) -> ThreadingHTTPServer:
    app = App(config)
    jobs.start_worker(config)
    server = ThreadingHTTPServer((config.host, config.port), make_handler(app))
    server.daemon_threads = True
    return server


def serve_in_thread(config: Config):
    server = serve(config)
    import threading

    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, thread

SHARE_PAGE = """<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>%(name)s · nest</title>
<style>
  body{margin:0;font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,sans-serif;
       background:#0d1017;color:#e6e9ef;display:flex;min-height:100vh;align-items:center;justify-content:center}
  .card{background:#161a23;border:1px solid #262c3a;border-radius:18px;padding:34px 38px;max-width:420px;width:90%%}
  h1{font-size:17px;margin:0 0 6px;word-break:break-all}
  p{margin:0 0 18px;color:#98a2b3;font-size:13px}
  a{display:block;text-align:center;background:#4c8dff;color:#fff;text-decoration:none;
    padding:12px 16px;border-radius:10px;font-weight:600}
  small{display:block;margin-top:14px;color:#5f6b7d;font-size:12px}
</style></head><body><div class="card">
<h1>%(name)s</h1><p>%(size)s · 由 nest 分享</p>
<a href="/s/%(token)s/raw">下载文件</a><small>%(hint)s</small></div></body></html>"""


def _share_page(token: str, row) -> str:
    name = row["path"].rsplit("/", 1)[-1]
    size = "%d B" % row["size"] if row["size"] < 1024 else "%.1f KB" % (row["size"] / 1024.0)
    hint = "一次性链接，下载后失效" if row["one_time"] else "过期时间：%s" % (row["expires_at"] or "不过期")
    return SHARE_PAGE % {"name": name, "size": size, "token": token, "hint": hint}


@route("POST", r"^/api/v1/files/(?P<path>.+)/share$")
def create_share(conn, request: Request) -> Response:
    payload = _json_body(request)
    try:
        ttl = int(payload.get("ttl_hours", shares.DEFAULT_TTL_HOURS) or shares.DEFAULT_TTL_HOURS)
    except (TypeError, ValueError):
        raise ApiError(400, "bad_request", "ttl_hours 要是整数")
    one_time = bool(payload.get("one_time", False))
    try:
        record = shares.create(conn, request.user["id"], request.params["path"], ttl, one_time)
    except (shares.ShareError, storage.StorageError) as error:
        raise ApiError(404, "not_found", str(error))
    return json_response(
        {
            "token": record["token"],
            "path": record["path"],
            "url": "/s/" + record["token"],
            "expires_at": record["expires_at"],
            "one_time": record["one_time"],
        },
        status=201,
    )


@route("GET", r"^/api/v1/shares$")
def list_shares(conn, request: Request) -> Response:
    rows = shares.listing(conn, request.user["id"])
    for row in rows:
        row["url"] = "/s/" + row["token"]
    return json_response({"count": len(rows), "shares": rows})


@route("DELETE", r"^/api/v1/shares/(?P<token>[A-Za-z0-9_-]+)$")
def revoke_share(conn, request: Request) -> Response:
    if not shares.revoke(conn, request.user["id"], request.params["token"]):
        raise ApiError(404, "not_found", "没有这个分享链接")
    return Response(status=204)


@route("GET", r"^/s/(?P<token>[A-Za-z0-9_-]+)/raw$", auth_required=False)
def share_raw(conn, request: Request) -> Response:
    try:
        target = shares.redeem(conn, request.params["token"])
    except shares.ShareError as error:
        status = 404 if "不存在" in str(error) else 410
        raise ApiError(status, "share_unusable", str(error))
    try:
        file_row, version = storage.resolve(conn, target["user_id"], target["path"], target["version_id"])
        data = storage.read_blob(request.app_config.blobs_dir, version["sha"])
    except (storage.StorageError, FileNotFoundError):
        raise ApiError(404, "not_found", "文件已经不在了")
    name = target["path"].rsplit("/", 1)[-1]
    return Response(
        body=data,
        content_type="application/octet-stream",
        headers={"Content-Disposition": 'attachment; filename="%s"' % name.replace('"', "")},
    )


@route("GET", r"^/s/(?P<token>[A-Za-z0-9_-]+)$", auth_required=False)
def share_page(conn, request: Request) -> Response:
    row = shares.get(conn, request.params["token"])
    if row is None:
        raise ApiError(404, "not_found", "链接不存在")
    file_row = storage.get_file(conn, row["user_id"], row["path"])
    if file_row is None:
        raise ApiError(410, "gone", "文件已经不在了")
    version = storage.resolve(conn, row["user_id"], row["path"], row["version_id"])[1]
    view = {
        "path": row["path"],
        "size": version["size"],
        "one_time": row["one_time"],
        "expires_at": row["expires_at"],
    }
    return Response(
        body=_share_page(request.params["token"], view).encode("utf-8"),
        content_type="text/html; charset=utf-8",
    )
