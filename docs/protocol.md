# nest 协议 v1

所有接口都在 `/api/v1` 下，请求与响应都是 JSON（文件内容除外）。
认证用 `Authorization: Bearer <token>`，也接受 `X-Nest-Token: <token>`。

## 错误格式

```json
{"error": {"code": "unauthorized", "message": "需要一个有效的 token"}}
```

| 状态 | code | 场景 |
| --- | --- | --- |
| 400 | `bad_json` / `auth_error` | 请求体不是 JSON / 用户名口令不对 |
| 401 | `unauthorized` | 缺 token 或 token 过期 |
| 404 | `not_found` / `storage_error` | 路由不存在 / 文件不存在、路径非法 |
| 410 | `blob_missing` | 版本还在，但内容文件被删了 |
| 413 | `too_large` | 请求体超过 64 MB |
| 500 | `internal` | 服务端异常 |

## 接口

### GET /health

```json
{"ok": true, "name": "nest", "version": "0.1.0", "schema": 1}
```

### POST /auth/register

```json
{"username": "alice", "password": "…", "display_name": "Alice"}
```

第一个注册的用户是 `admin`，之后是 `member`。成功返回 `201`：

```json
{"user": {"id": 1, "username": "alice", "role": "admin"},
 "token": "nest_…", "expires_at": "2026-12-29T02:00:00Z"}
```

### POST /auth/login

同注册的请求体，返回同上，状态 `200`。

### POST /auth/logout

吊销当前 token，`204`。

### GET /me

```json
{"id": 1, "username": "alice", "role": "admin", "display_name": "Alice", "sessions": 2}
```

### GET /files

```json
{"files": [{"path": "notes/a.md", "sha": "…", "size": 123, "version": "…",
            "versions": 2, "updated_at": "2026-11-29T02:00:00Z"}]}
```

### PUT /files/<path>

请求体是原始字节（`Content-Type: application/octet-stream`），可选 `X-Nest-Note` 写版本备注（值要 URL 编码，因为 header 只允许 latin-1）。
返回 `201` 与 `{"path", "sha", "size", "version", "created_at"}`。

### GET /files/<path>[?v=<版本前缀>]

返回文件字节，带响应头 `X-Nest-Sha`、`X-Nest-Version`、`X-Nest-Size`。
`v` 可以是版本 id 的任意唯一前缀；不传就是当前版本。

### GET /files/<path>/versions

```json
{"path": "notes/a.md", "versions": [{"id": "…", "sha": "…", "size": 10,
                                     "note": "", "created_at": "…"}]}
```

### DELETE /files/<path>

删除整条记录（连同它的所有版本），`204`；不存在返回 `404`。
内容 blob 交给 `nest gc` 回收。

### GET /changes?since=<seq>&limit=<n>

```json
{"changes": [{"seq": 12, "path": "notes/a.md", "op": "put", "version_id": "…",
              "sha": "…", "size": 10, "created_at": "…"}],
 "latest": 12}
```

`op` 是 `put` 或 `delete`；`since` 不含，按 `seq` 升序，最多 1000 条。

### POST /blobs/check

```json
{"shas": ["…"]}  →  {"missing": ["…"]}
```

### PUT /blobs/<sha>

请求体是原始字节，服务端校验 `sha256(body) == sha`，不符返回 `400 sha_mismatch`。

### GET /blobs/<sha>

返回内容字节；不存在返回 `404`。

### POST /files/<path>/commit

```json
{"sha": "…", "note": "nest sync"}
```

用已经上传的 blob 建一个版本（不重传内容），返回 `201` 与文件信息。

### GET /events?since=<seq>（SSE）

`text/event-stream`：每条变更一行 `id: <seq>` + `data: <JSON>`，没有新变更时每 2 秒发一次 `: ping`。
token 可以用 `Authorization` 头，也可以放在 `?token=`（浏览器 EventSource 用得上）。

### GET /search?q=<词>&limit=20

按文件内容搜索，返回：

```json
{"query": "同步", "count": 1,
 "results": [{"path": "docs/nest.md", "score": 0.57, "size": 4297, "snippet": "…"}]}
```

只索引文本文件（后缀白名单或能按 UTF-8 解码且小于 2MB），二进制自动跳过。

### POST /jobs

```json
{"kind": "index.reindex", "payload": {"path": "docs"}, "delay": 0, "max_attempts": 3}
→ 201 {"id": "…", "status": "pending", "kind": "index.reindex", …}
```

任务类型：`index.reindex`、`blob.verify`、`storage.gc`。

### GET /jobs?status=&limit=

```json
{"jobs": [ … ], "count": 3, "kinds": ["blob.verify", "index.reindex", "storage.gc"]}
```

### GET /jobs/<id>

支持 id 前缀；不存在返回 `404 job_not_found`。

### POST /jobs/<id>/cancel

只能取消 `pending` / `running` 的任务，成功返回 `204`，否则 `404`。

### GET /stats

```json
{"files": 12, "versions": 30, "blobs": 18, "blob_bytes": 4096,
 "logical_bytes": 8192, "saved_bytes": 4096, "users": 2, "schema": 4,
 "search": {"documents": 4, "bytes": 13478, "mode": "fts"}}
```

### GET /metrics

Prometheus 文本格式，不需要 token。包含 `nest_up`、`nest_uptime_seconds`、`nest_files`、
`nest_blobs`、`nest_jobs{status}`、`nest_http_requests_total{method,code}` 等。

### GET /api/v1/diag

需要 token。返回 `schema`、`db_bytes`、`wal_bytes`、`disk`、`stats`、`search`、`jobs`、
`stuck_jobs`、`last_error`、`requests`。

### 租户

请求头 `X-Nest-Tenant: <slug>`（或 query `?tenant=`）选择租户，缺省是个人租户。

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| POST | `/api/v1/tenants` | 建租户 `{slug, name}` |
| GET | `/api/v1/tenants` | 我所在的租户 |
| GET | `/api/v1/tenants/<slug>` | 租户详情与成员 |
| GET | `/api/v1/tenants/<slug>/members` | 成员列表 |
| POST | `/api/v1/tenants/<slug>/members` | 加成员 `{username, role}` |
| PATCH | `/api/v1/tenants/<slug>/members/<username>` | 改角色 `{role}` |
| DELETE | `/api/v1/tenants/<slug>/members/<username>` | 移除成员 |
| GET | `/api/v1/files/<path>/acl` | 看路径 ACL |
| PUT | `/api/v1/files/<path>/acl` | 设 ACL `{username, role}` |
| DELETE | `/api/v1/files/<path>/acl/<username>` | 清 ACL |
| GET | `/api/v1/audit?action=&target=&limit=&offset=` | 审计日志 |

### 静态页面

`GET /`（控制台 HTML）、`GET /manifest.webmanifest`、`GET /sw.js`、`GET /icon.svg` 不需要 token；控制台里的请求仍然走上面那些需要认证的接口。

### 分享

- `POST /api/v1/files/<path>/share`，body `{ttl_hours, one_time}` → 201 `{token, url, expires_at, one_time}`
- `GET /api/v1/shares` → `{count, shares[]}`
- `DELETE /api/v1/shares/<token>` → 204
- `GET /s/<token>`（公开）下载页；`GET /s/<token>/raw`（公开）文件本体
- 失效：过期 → 410；一次性已用 → 410；不存在 → 404

搜索的 `q` 支持 `path:` / `ext:` / `since:` 前缀，也可以直接用同名 query 参数；`mode` 取 `hybrid|fts|vector`。

## 约定

- 路径是相对路径，禁止 `..`、绝对路径与控制字符，最长 1024。
- 版本号是随机 hex，客户端可以只传前缀。
- 错误一律走上面的 JSON 结构；`204` 没有响应体。
- 服务端不保存请求体之外的任何客户端状态；同步状态存在客户端 `~/.nest/sync.json`。
