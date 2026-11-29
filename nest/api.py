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

from . import __version__, auth, db, jobs, ops, search, storage, web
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
    app_config: Optional[Config] = None


@dataclass
class Response:
    status: int = 200
    body: bytes = b""
    headers: Dict[str, str] = field(default_factory=dict)
    content_type: str = "application/json; charset=utf-8"


def json_response(payload, status: int = 200) -> Response:
    return Response(status=status, body=json.dumps(payload, ensure_ascii=False).encode("utf-8"))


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


@route("GET", r"^/api/v1/files$")
def files_list(conn, request: Request) -> Response:
    return json_response({"files": storage.list_files(conn, request.user["id"])})


@route("PUT", r"^/api/v1/files/(?P<path>.+)$")
def file_put(conn, request: Request) -> Response:
    path = unquote(request.params["path"])
    result = storage.put_file(
        conn,
        request.app_blobs,
        request.user["id"],
        path,
        request.body,
        note=unquote(request.headers.get("x-nest-note", "")),
    )
    return json_response(result, status=201)


@route("GET", r"^/api/v1/files/(?P<path>.+)/versions$")
def file_versions(conn, request: Request) -> Response:
    path = unquote(request.params["path"])
    return json_response({"path": path, "versions": storage.history(conn, request.user["id"], path)})


@route("GET", r"^/api/v1/files/(?P<path>.+)$")
def file_get(conn, request: Request) -> Response:
    path = unquote(request.params["path"])
    version_id = request.query.get("v", [""])[0]
    _file_row, version = storage.resolve(conn, request.user["id"], path, version_id)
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
    if not storage.delete_file(conn, request.user["id"], path):
        raise ApiError(404, "not_found", "文件不存在：%s" % path)
    return Response(status=204)


@route("GET", r"^/api/v1/stats$")
def stats(conn, request: Request) -> Response:
    payload = storage.stats(conn, request.app_blobs)
    payload["users"] = auth.user_count(conn)
    payload["schema"] = db.current_version(conn)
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
    results = search.search(conn, request.user["id"], query, limit)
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
    missing = [
        str(sha)
        for sha in shas
        if not storage.blob_path(request.app_blobs, str(sha)).exists()
    ]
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

    def dispatch(self, method: str, target: str, headers: Dict[str, str], body: bytes) -> Response:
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
            conn = db.open_db(self.config.home)
            try:
                if auth_required:
                    request.token = _token_from(request)
                    user = auth.authenticate(conn, request.token)
                    if user is None:
                        raise ApiError(401, "unauthorized", "需要一个有效的 token")
                    request.user = user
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
