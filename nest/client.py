"""给 CLI 用的 HTTP 客户端。"""

from __future__ import annotations

import hashlib
import json
import urllib.error
import urllib.parse
import urllib.request

DEFAULT_URL = "http://127.0.0.1:8780"


class ClientError(RuntimeError):
    def __init__(self, message: str, status: int = 0, code: str = ""):
        super().__init__(message)
        self.status = status
        self.code = code


def quote_path(path: str) -> str:
    return "/".join(urllib.parse.quote(part, safe="") for part in path.split("/") if part)


class NestClient:
    def __init__(self, base_url: str = DEFAULT_URL, token: str = "", timeout: int = 60, tenant: str = ""):
        self.base_url = base_url.rstrip("/")
        self.token = token
        self.timeout = timeout
        self.tenant = tenant

    def request(self, method: str, path: str, body=None, raw: bool = False, note: str = "", tenant: str = ""):
        url = self.base_url + path
        headers = {"User-Agent": "nest-cli"}
        if self.token:
            headers["Authorization"] = "Bearer " + self.token
        tenant = tenant or self.tenant
        if tenant:
            headers["X-Nest-Tenant"] = tenant
        data = None
        if body is not None:
            if isinstance(body, (bytes, bytearray)):
                data = bytes(body)
                headers["Content-Type"] = "application/octet-stream"
            else:
                data = json.dumps(body, ensure_ascii=False).encode("utf-8")
                headers["Content-Type"] = "application/json"
        if note:
            # header 只能是 latin-1，备注按 URL 编码传，服务端再解回来
            headers["X-Nest-Note"] = urllib.parse.quote(note, safe="")
        request = urllib.request.Request(url, data=data, headers=headers, method=method)

        def _send():
            try:
                with urllib.request.urlopen(request, timeout=self.timeout) as response:
                    return response.status, dict(response.headers), response.read()
            except urllib.error.HTTPError as exc:
                return exc.code, dict(exc.headers or {}), exc.read()
            except urllib.error.URLError as exc:
                raise ClientError("连不上 %s：%s" % (self.base_url, exc.reason))

        status, _headers, payload = _send()
        if status >= 400:
            message, code = "请求失败（%d）" % status, ""
            try:
                parsed = json.loads(payload.decode("utf-8"))
                message = parsed.get("error", {}).get("message", message)
                code = parsed.get("error", {}).get("code", "")
            except (UnicodeDecodeError, json.JSONDecodeError):
                pass
            raise ClientError(message, status=status, code=code)
        if raw:
            return payload
        if not payload:
            return None
        return json.loads(payload.decode("utf-8"))

    # ---- 便捷方法 ----
    def health(self):
        return self.request("GET", "/api/v1/health")

    def register(self, username: str, password: str, display_name: str = ""):
        return self.request(
            "POST",
            "/api/v1/auth/register",
            {"username": username, "password": password, "display_name": display_name},
        )

    def login(self, username: str, password: str):
        return self.request("POST", "/api/v1/auth/login", {"username": username, "password": password})

    def me(self):
        return self.request("GET", "/api/v1/me")

    def upload(self, path: str, data: bytes, note: str = ""):
        return self.request("PUT", "/api/v1/files/" + quote_path(path), data, note=note)

    def download(self, path: str, version: str = "") -> bytes:
        suffix = "?v=" + urllib.parse.quote(version) if version else ""
        return self.request("GET", "/api/v1/files/" + quote_path(path) + suffix, raw=True)

    def list_files(self):
        return self.request("GET", "/api/v1/files")["files"]

    def delete(self, path: str):
        return self.request("DELETE", "/api/v1/files/" + quote_path(path))

    def versions(self, path: str):
        return self.request("GET", "/api/v1/files/" + quote_path(path) + "/versions")["versions"]

    def stats(self):
        return self.request("GET", "/api/v1/stats")

    def share(self, path: str, ttl_hours: int = 168, one_time: bool = False):
        from urllib.parse import quote

        return self.request(
            "POST",
            "/api/v1/files/%s/share" % quote(path, safe="/"),
            body={"ttl_hours": int(ttl_hours), "one_time": bool(one_time)},
        )

    def shares(self):
        return self.request("GET", "/api/v1/shares")

    def unshare(self, token: str):
        return self.request("DELETE", "/api/v1/shares/%s" % token)

    # ---- 租户与审计 ----

    def tenants(self, tenant: str = ""):
        return self.request("GET", "/api/v1/tenants", tenant=tenant)

    def tenant(self, slug: str):
        return self.request("GET", "/api/v1/tenants/" + slug)

    def create_tenant(self, slug: str, name: str = ""):
        return self.request("POST", "/api/v1/tenants", {"slug": slug, "name": name})

    def members(self, slug: str):
        return self.request("GET", "/api/v1/tenants/%s/members" % slug)

    def add_member(self, slug: str, username: str, role: str = "viewer"):
        return self.request(
            "POST", "/api/v1/tenants/%s/members" % slug, {"username": username, "role": role}
        )

    def set_member_role(self, slug: str, username: str, role: str):
        return self.request(
            "PATCH", "/api/v1/tenants/%s/members/%s" % (slug, username), {"role": role}
        )

    def remove_member(self, slug: str, username: str):
        return self.request("DELETE", "/api/v1/tenants/%s/members/%s" % (slug, username))

    def acl(self, path: str, tenant: str = ""):
        return self.request("GET", "/api/v1/files/%s/acl" % quote_path(path), tenant=tenant)

    def set_acl(self, path: str, username: str, role: str = "viewer", tenant: str = ""):
        return self.request(
            "PUT",
            "/api/v1/files/%s/acl" % quote_path(path),
            {"username": username, "role": role},
            tenant=tenant,
        )

    def clear_acl(self, path: str, username: str, tenant: str = ""):
        return self.request(
            "DELETE", "/api/v1/files/%s/acl/%s" % (quote_path(path), username), tenant=tenant
        )

    def audit(self, tenant: str = "", limit: int = 50, action: str = "", target: str = ""):
        query = "?limit=%d" % limit
        if action:
            query += "&action=" + urllib.parse.quote(action)
        if target:
            query += "&target=" + urllib.parse.quote(target)
        return self.request("GET", "/api/v1/audit" + query, tenant=tenant)

    def search(self, query: str, limit: int = 20, mode: str = "hybrid",
               path: str = "", ext: str = "", since: str = ""):
        from urllib.parse import quote

        params = ["q=%s" % quote(query, safe=""), "limit=%d" % int(limit)]
        if mode and mode != "hybrid":
            params.append("mode=%s" % mode)
        if path:
            params.append("path=%s" % quote(path, safe=""))
        if ext:
            params.append("ext=%s" % quote(ext, safe=""))
        if since:
            params.append("since=%s" % quote(since, safe=""))
        return self.request("GET", "/api/v1/search?" + "&".join(params))

    def changes(self, since: int = 0, limit: int = 500):
        return self.request("GET", "/api/v1/changes?since=%d&limit=%d" % (since, limit))

    def diag(self):
        return self.request("GET", "/api/v1/diag")

    def metrics(self) -> str:
        import urllib.request

        url = self.base_url.rstrip("/") + "/metrics"
        with urllib.request.urlopen(url, timeout=self.timeout) as response:
            return response.read().decode("utf-8", "replace")

    def job(self, job_id: str):
        return self.request("GET", "/api/v1/jobs/" + job_id)

    def jobs(self, status: str = "", limit: int = 50):
        query = "/api/v1/jobs?limit=%d" % int(limit)
        if status:
            query += "&status=" + status
        return self.request("GET", query)

    def enqueue_job(self, kind: str, payload=None, delay: float = 0.0, max_attempts: int = 0):
        body = {"kind": kind, "payload": payload or {}, "delay": delay}
        if max_attempts:
            body["max_attempts"] = int(max_attempts)
        return self.request("POST", "/api/v1/jobs", body)

    def cancel_job(self, job_id: str):
        self.request("POST", "/api/v1/jobs/" + job_id + "/cancel")
        return True

    def check_blobs(self, shas):
        return self.request("POST", "/api/v1/blobs/check", {"shas": list(shas)})["missing"]

    def put_blob(self, data: bytes) -> str:
        sha = hashlib.sha256(data).hexdigest()
        self.request("PUT", "/api/v1/blobs/" + sha, data)
        return sha

    def get_blob(self, sha: str) -> bytes:
        return self.request("GET", "/api/v1/blobs/" + sha, raw=True)

    def commit(self, path: str, sha: str, note: str = ""):
        return self.request(
            "POST", "/api/v1/files/" + quote_path(path) + "/commit", {"sha": sha, "note": note}
        )
