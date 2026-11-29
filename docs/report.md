# 基准与故障演练报告

版本：v1.0.0（2026-11-29）· 环境：Apple Silicon macOS / Python 3.9.6 / SQLite 3.54 / PostgreSQL 16.16

## 架构

单进程 Python 服务：HTTP（stdlib ThreadingHTTPServer）+ gRPC（grpcio），SQLite（或 PostgreSQL）存元数据，
内容寻址 blob（local / packed 两种），后台任务线程池，单文件 Web 控制台 + PWA。

## 基准

### 元数据（200 文件 × 2 KB）

| 后端 | 写 p50 | 写 p95 | 读 p50 |
| --- | --- | --- | --- |
| SQLite | 0.30 ms | 0.37 ms | 0.01 ms |
| PostgreSQL | 0.41 ms | 0.47 ms | 0.03 ms |

### Blob（300 × 1 KB，去重后 100 blob）

| 后端 | 写 p50 | 读 p50 | 磁盘文件 |
| --- | --- | --- | --- |
| local | 0.01 ms | 0.02 ms | 100 |
| packed | 0.23 ms | 0.22 ms | 4 |

### 并发（8 客户端 × 40 次，本机）

| 指标 | 值 |
| --- | --- |
| 吞吐 | 约 540–585 req/s |
| 上传 p95 | 46.9 ms |
| 下载 p95 | 14.8 ms |
| 检索 p95 | 33.8 ms |
| 失败 | 0 |

CI 门槛：`--max-p95 300 --max-errors 0`（runner 更慢，留了余量）。

## 故障演练（`python tools/chaos.py`）

| 场景 | 注入 | 结果 |
| --- | --- | --- |
| kill | 写完立即 SIGKILL，重启 | 数据读回一致（WAL 恢复） |
| corrupt | 改坏一个 blob 的首字节 | `blob.verify` 任务记下「内容对不上」，doctor 可用 |
| missing | 删掉一个 blob | 读取抛错（不返回脏数据） |
| race | 6 线程同时写同一路径 | 6 个版本、0 错误、最终版本一致 |

两个演练直接抓出了真 bug（已在 v0.11.0 / v1.0.0 修复）：

- 并发写同一 blob 时临时文件名用 `pid` 冲突 → `FileNotFoundError`（改成 pid + uuid）
- 并发首写同一路径时 `files` 表 INSERT 竞争 → `UNIQUE constraint failed`（改成失败后重试走 UPDATE）

## 已知限制

- SQLite 单写者，横向扩展要先接 PostgreSQL（`nest/pgdb.py` 覆盖主路径，搜索/队列仍走 SQLite）。
- 事件通道是 SSE 不是 WebSocket（stdlib 友好，浏览器 EventSource 自带重连）。
- 「向量」是哈希词袋，不是模型 embedding；语义检索能力有限，主要靠 BM25 + 字段过滤。
- 分享链接 URL 本身即凭证，没有独立口令/水印。
- 压测与演练都在单机，没有跨机网络延迟、崩溃一致性（fsync 顺序）的严格验证。
