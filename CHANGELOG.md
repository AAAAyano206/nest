# Changelog

## v1.1.0 — 2026-11-29

S3 blob 后端与迁移回滚演练。

- 新增 `s3` blob 后端（`nest/blobstore.py` 的 `S3Blobs`）：按 sha 命名对象、HEAD 判存在、
  ListObjectsV2 枚举；自带 SigV4（`nest/s3sign.py`），不依赖 boto3
- 新增 `tools/s3_mock.py`：本地 S3 兼容 mock，测试与演示用
- 新增 `tools/migrate_rollback.py`：v1 旧库 → 升级 → 备份回滚 → 再升级的完整演练，接入 CI
- 修复 `S3Blobs.size` 在 mock 不返回 Content-Length 时的取值方式


## v1.0.0 — 2026-11-29

第一个稳定版：把「能跑」推进到「坏了自己能说清楚」。

- `tools/chaos.py`：四个故障演练（kill / corrupt / missing / race），CI 里跑
- `docs/report.md`：基准 + 演练结果 + 已知限制
- CI 新增 `chaos` workflow
- 修复：并发首写同一路径的 `files` UNIQUE 竞争；并发写同一 blob 的临时文件名冲突
- Helm chart 版本对齐 1.0.0

## v0.11.0 — 2026-11-29

部署与压测门槛。

- `deploy/helm/nest`：Helm chart（Deployment / PVC / Service / 可选 Ingress / HPA / 探针）
- `docs/deploy.md`：镜像构建、helm 安装、values 说明、升级回滚、备份、多副本与 PostgreSQL
- `tools/load_test.py` 支持 `--max-p95` / `--max-errors`，超过门槛退出 1
- CI 新增 `load` workflow：8 并发 × 40 次操作，p95 > 300 ms 视为失败
- 修复：并发首连时 `tenants.personal` 的 UNIQUE slug 竞争（压测暴露的 500）

## v0.10.0 — 2026-11-29

稳定性与 gRPC。

- `nest/ratelimit.py`：按 token 分桶的令牌桶，`NEST_RATE_LIMIT=次数/秒数` 开启，超限 429 + Retry-After
- `nest/circuit.py`：closed/open/half_open 熔断器，冷却翻倍、半开探测
- `nest/slo.py`：延迟直方图，`GET /api/v1/slo` 返回可用性与 p50/p95/p99
- gRPC 面：`proto/nest.proto` + `nest/grpc_gen/` + `nest/grpcd.py`，`nest grpc --port 8791`
- 测试：限流/熔断/SLO 7 条、gRPC 3 条

## v0.9.0 — 2026-11-29

存储双后端与基准。

- `nest/pgdb.py`：PostgreSQL 元数据后端（users/files/versions/blobs/changes/租户/审计），覆盖写、读、列、变更
- `nest/blobstore.py`：blob 后端抽象，`local`（一 blob 一文件）与 `packed`（单 pack 文件 + SQLite 偏移索引）
- `NEST_BLOB_BACKEND` 选择 blob 后端；`gc` 支持 packed（删索引项）
- `tools/bench_backends.py` 对比 SQLite / PostgreSQL，`docs/bench.md` 记录方法与数据
- 测试：PG 后端 4 条（`NEST_TEST_PG_URL` 才跑），packed 后端下本地专属用例自动跳过

## v0.8.0 — 2026-11-29

多租户、RBAC 与审计。

- schema v5：`tenants`、`tenant_members`、`file_acl`、`audit_log`，老用户自动获得个人租户
- 四级角色 owner / admin / editor / viewer，能力表集中在 `nest/tenants.py`
- 租户内按成员集合聚合读取；写入、删除、分享按角色判断，路径级 ACL 可以单独提权
- 审计：文件写/删、分享、成员变更、ACL 变更、任务入队全部落库，`GET /api/v1/audit` 可查
- API：`/api/v1/tenants*`、`/files/<path>/acl`、`/api/v1/audit`
- CLI：`nest tenant list|create|members|add|role|remove|acl`、`nest audit`，全局 `--tenant`

## v0.7.0 — 2026-11-29

检索升级 + 分享链接。

- 检索：FTS5 词法 + 256 维哈希向量，`hybrid|fts|vector` 三种模式，`path:` / `ext:` / `since:` 过滤
- `tools/bench_search.py` 基准脚本；200 篇 hybrid p50 2.6 ms，1000 篇 13.9 ms
- 分享：`POST /files/<path>/share`、`GET /shares`、`DELETE /shares/<token>`，公开下载页 `/s/<token>`
- CLI：`nest share` / `shares` / `unshare`，支持 `--ttl` 与 `--one-time`
- 老库的文档会自动补算向量（首次检索时回填）


## v0.6.0 — 2026-11-29

运维。

- `GET /metrics`：Prometheus 文本指标（运行时长、用户/文件/版本/blob、索引、任务、HTTP 计数）
- `GET /api/v1/diag`：诊断详情（库大小、WAL、磁盘、卡住的任务、最近错误）
- `nest doctor` 一键体检、`nest diag`、`nest metrics`
- `nest backup` / `nest restore`：整包备份恢复（SQLite backup API + blobs）
- `docs/ops.md`：systemd / launchd / 定时备份 / 抓指标 / 升级与排障

## v0.5.0 — 2026-11-29

网页控制台 + PWA。

- `GET /` 单文件前端：登录、文件上传/下载/版本/删除、内容搜索、后台任务、统计面板
- 深链 `/?tab=files|search|jobs|stats`
- `manifest.webmanifest` + `sw.js`（shell 缓存，离线也能打开壳）+ `/icon.svg`
- `/api/v1/stats` 增加 `version`

## v0.4.0 — 2026-11-29

后台任务。

- schema v3：`jobs` 表（状态、进度、重试次数、结果、错误）
- 服务端 worker：`nest serve` 自动启动，按 `run_at` 领取 pending 任务
- 内置任务：`index.reindex`、`blob.verify`、`storage.gc`
- 失败按次数退避重试（默认 3 次），最终失败留 `last_error`
- API：`POST /jobs`、`GET /jobs`、`GET /jobs/<id>`、`POST /jobs/<id>/cancel`
- CLI：`nest jobs`、`nest jobs kinds/enqueue/show/cancel`

## v0.3.0 — 2026-11-29

按内容搜索。

- 文本文件在入库 / 建版本时自动建索引（后缀白名单 + UTF-8 可解码 + 小于 2MB）
- FTS5 全文索引；英文按词、中文按字与相邻二字组，两字词也能搜
- 没有 FTS5 的 SQLite 构建自动退回 LIKE
- `GET /api/v1/search?q=&limit=` 与 `nest search <词> [-n]`
- `GET /stats` 增加 `search` 段（索引文档数、索引字节、模式）

## v0.2.0 — 2026-11-29

同步。

- 变更日志（schema v2）：每次 put / delete 追加一条 changes，`GET /changes?since=`
- blob 接口：`POST /blobs/check`、`PUT /blobs/<sha>`、`GET /blobs/<sha>`，同步时只传服务端没有的内容
- `POST /files/<path>/commit`：先传 blob，再用 sha 建版本，避免重复传内容
- `nest sync <目录>`：增量上传 / 下载，状态存 `~/.nest/sync.json`；冲突时本地改名成 `.conflict-<主机>-<时间>` 留底
- `nest changes` 看变更日志；`nest watch` 通过 SSE（`/api/v1/events`）实时跟进
- `--dry-run` 预演、`--delete` 才把本地删除同步到远端

## v0.1.0 — 2026-11-29

第一个版本。

- 多用户与 scrypt 口令、Bearer 会话（只存 token 哈希）
- 内容寻址存储（sha256 去重）+ 文件版本历史
- HTTP/JSON API v1：health / auth / me / files / stats
- `nest` CLI：init、serve、user、token、login、upload、ls、get、versions、rm、stats、gc、passwd
- schema 迁移框架（meta.schema_version）
- Dockerfile + docker-compose
- 单测覆盖认证、存储、API、HTTP 客户端与 CLI
