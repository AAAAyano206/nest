<p align="center">
  <img src="https://img.shields.io/badge/tests-绿-brightgreen" alt="tests">
  <img src="https://img.shields.io/badge/python-3.9%2B-blue" alt="python">
  <img src="https://img.shields.io/badge/license-MIT-black" alt="license">
</p>

# nest 🪺 个人数据中枢

把自己散在各处的文件收进一个自己的服务里：**认证、内容寻址存储、文件版本、去重、HTTP API、CLI**。
没有云、没有账号体系之外的依赖，一个 `nest serve` 就能跑起来。

> M1（v0.1.x）= 核心：账号 / 会话 / 文件 / 版本 / 去重 / GC / CLI / API / Docker。
> M2（v0.2.x）= 同步：变更日志、blob 去重传输、目录增量同步、冲突留底、SSE 事件流。
> 后面还有 M3 搜索、M4 任务、M5 Web 控制台 + PWA、M6 运维。

## 能力

| 能力 | 说明 |
| --- | --- |
| 多用户 | 第一个注册的用户是 admin，之后是 member；口令用 scrypt 存（没有 OpenSSL scrypt 的构建自动回退 pbkdf2-SHA256） |
| 会话 | Bearer token，只存 sha256，支持多设备、按需吊销 |
| 文件 | 每个路径一条记录，`UNIQUE(user_id, path)`，路径做了规范化与穿越拦截 |
| 版本 | 每次上传追加一个版本，旧版本可以按前缀取回 |
| 去重 | 内容按 sha256 存一次；相同内容不重复占空间，`stats` 会报告省下多少 |
| GC | 删掉没有被任何版本引用的 blob，默认 dry-run |
| 协议 | 手写 HTTP/1.1 + JSON API，`docs/protocol.md` 是唯一契约 |
| 同步 | `nest sync` 增量推拉一个目录；只传服务端缺的 blob；冲突时本地留 `.conflict-<主机>-<时间>` 副本 |
| 事件流 | `GET /api/v1/events`（SSE）+ `nest watch`，改动实时可见 |
| 可观测 | `/metrics`（Prometheus）、`nest diag`、`nest doctor` 一键体检 |
| 备份 | `nest backup out.tar.gz` / `nest restore out.tar.gz`，整包搬走 db + blobs |
| 多租户 | 团队共享同一套文件视图，owner / admin / editor / viewer 四级角色，单条路径可以单独授权 |
| 审计 | 谁在什么时候对哪个文件做了什么，全部落 `audit_log`，可按动作和目标查 |
| 网页控制台 | 浏览器里管理文件、搜索、跑任务、看统计；带 manifest 与 service worker，可「添加到主屏幕」 |
| 后台任务 | 服务端小 worker：`index.reindex` / `blob.verify` / `storage.gc`，失败退避重试，进度可查 |
| 内容检索 | 文本文件入库时同时建 FTS5 词法索引和 256 维哈希向量，默认混合排序；支持 `path:` / `ext:` / `since:` 过滤 |
| 分享 | `nest share` 生成限时 / 一次性链接，拿到链接的人不用账号就能下载 |
| 单测 | 纯标准库 + pytest，不依赖外部服务 |

## 架构

```
┌──────────┐   HTTP/JSON    ┌──────────────────────────────┐
│ nest CLI │ ─────────────▶ │  api.py（路由 / 认证 / 错误） │
└──────────┘                └──────────────┬───────────────┘
                                           │
                    ┌──────────────────────┼──────────────────────┐
                    ▼                      ▼                      ▼
              auth.py（scrypt）      storage.py（CAS）        db.py（SQLite + 迁移）
                                           │
                                           ▼
                                  blobs/aa/bb/<sha256>
```

- SQLite 用 WAL 模式，每次请求开一个短连接（避免跨线程问题）。
- schema 版本写在 `meta.schema_version`，启动时自动 `migrate()`。
- blob 先写临时文件 + `fsync` + `os.replace`，断电不会留下半个文件。

## 安装

```bash
pipx install git+https://github.com/AAAAyano206/nest
# 或者
uv tool install git+https://github.com/AAAAyano206/nest
```

## 快速开始

```bash
nest init                     # 建 ~/.nest（可用 NEST_HOME 改）
nest serve                    # http://127.0.0.1:8780
```

另开一个终端：

```bash
nest user add alice           # 设口令
nest login alice              # token 存到 ~/.nest/token
nest upload ./note.md notes/note.md --note "第一版"
nest ls
nest versions notes/note.md
nest get notes/note.md -o note.md
nest stats
```

想要给别的机器签发 token：

```bash
nest token create alice --days 90
# AAAA... 只显示这一次
```

## 同步一个目录

```bash
nest sync ~/notes --dry-run    # 先看看会做什么
nest sync ~/notes              # 只传服务端没有的 blob，再建版本
nest changes                   # 看服务器上的变更日志
nest watch                     # 盯着事件流（SSE），Ctrl-C 退出
nest search 冲突                # 按内容搜（文本文件会自动建索引）
```

- 状态在 `~/.nest/sync.json`（`--state` 可改），记着最后同步到的 `seq`。
- 同一个文件两边都改了：本地文件改名成 `a.conflict-<主机>-<时间>.md` 留底，再把远端版本拉下来。
- 本地删掉的文件默认**不会**删远端；确定要删加 `--delete`。
- 远端删掉的、本地没改过的文件，会被同步删除。

## 故障演练

`python tools/chaos.py` 会真的把服务写坏再重启：SIGKILL 后数据是否还在、blob 改坏能不能被发现、
blob 缺失会不会返回脏数据、6 个线程同时写同一路径会不会丢版本。结果在 `docs/report.md`。

## 稳定性：限流、熔断、SLO

- **限流**：`NEST_RATE_LIMIT=100/60`（每分钟 100 次，按 token 分桶），超限返回 429 和 `Retry-After`。
- **熔断**：`nest.circuit.CircuitBreaker`，closed → open（连续失败到阈值）→ half_open 探测恢复；冷却时间翻倍、上限 300 秒。
- **SLO**：每个请求记延迟直方图，`GET /api/v1/slo` 返回可用性、p50/p95/p99 和各桶计数，同时挂在 `/metrics` 的请求计数器上。

```bash
NEST_RATE_LIMIT=600/60 nest serve
curl -H "Authorization: Bearer $TOKEN" http://127.0.0.1:8780/api/v1/slo
```

## gRPC

除 HTTP 之外还有一个 gRPC 面（`Ping / PutFile / GetFile / ListFiles`），protobuf 定义在 `proto/nest.proto`：

```bash
nest grpc --port 8791
```

认证走 metadata：`authorization: Bearer <token>`。生成代码在 `nest/grpc_gen/`，改 proto 之后用
`python -m grpc_tools.protoc -I proto --python_out=nest/grpc_gen --grpc_python_out=nest/grpc_gen proto/nest.proto`
重新生成（记得把 `import nest_pb2` 改成相对导入）。

## 存储后端

默认 SQLite + 每 blob 一个小文件；两个维度都能换：

| 维度 | 选项 | 怎么开 |
| --- | --- | --- |
| 元数据 | SQLite（默认）/ PostgreSQL | `NEST_PG_DSN=postgresql://…` + `nest.pgdb` |
| blob | local（默认）/ packed / S3 兼容对象存储 | `NEST_BLOB_BACKEND=packed` 或 `NEST_BLOB_BACKEND=s3` + 下面四个变量 |

Postgres 后端目前覆盖「写文件 / 读文件 / 列文件 / 变更日志」这几条主路径（`nest/pgdb.py`），
搜索、队列、分享仍走 SQLite；packed 把所有 blob 追加进一个 `blobs.pack`，偏移量记在 SQLite 索引里，
文件很多、不想占 inode 时用。

本机基准（200 个 2 KB 文件，blob 各存一份元数据）：

| 后端 | 写 p50 | 写 p95 | 读 p50 | 读 p95 |
| --- | --- | --- | --- | --- |
| SQLite | 0.30 ms | 0.37 ms | 0.01 ms | 0.01 ms |
| PostgreSQL | 0.41 ms | 0.47 ms | 0.03 ms | 0.04 ms |

blob 后端（300 个 1 KB 内容、去重后 100 个 blob）：local 写 0.01 ms / 读 0.02 ms、100 个文件；
packed 写 0.23 ms / 读 0.22 ms、4 个文件。细节和复现命令见 `docs/bench.md`。

### S3 兼容对象存储

```bash
export NEST_BLOB_BACKEND=s3
export NEST_S3_ENDPOINT=http://127.0.0.1:9000   # MinIO / Ceph / R2 / AWS
export NEST_S3_BUCKET=nest-blobs
export NEST_S3_ACCESS_KEY=...
export NEST_S3_SECRET_KEY=...
export NEST_S3_REGION=us-east-1                 # 可选
export NEST_S3_PREFIX=nest/                     # 可选，多环境隔离用
nest serve
```

签名是自带的 SigV4 实现（`nest/s3sign.py`），不需要 boto3。没有 MinIO 时可以用
`python tools/s3_mock.py --port 9010 --root /tmp/s3-mock` 起一个本地兼容服务来试：

```bash
NEST_BLOB_BACKEND=s3 NEST_S3_ENDPOINT=http://127.0.0.1:9010 \
NEST_S3_BUCKET=nest NEST_S3_ACCESS_KEY=test NEST_S3_SECRET_KEY=test \
  .venv/bin/nest --home /tmp/nest-s3 upload README.md docs/readme.md
```

注意：S3 模式下 `nest backup` 只打包元数据库和本地 blobs 目录，对象存储里的内容由对象存储自己保证；
跨桶迁移用 `rclone`/`mc mirror` 更合适。

## 多租户与权限

资源仍记在创建者名下，租户通过成员表把一组人聚在一起：读的时候按成员集合聚合，写的时候看角色。

| 角色 | 能做 |
| --- | --- |
| viewer | 读文件、搜索、看审计 |
| editor | + 上传、改、删、分享、建任务 |
| admin | + 管成员、设置单条路径 ACL |
| owner | + 删租户（每个租户至少留一个） |

```bash
nest tenant create lab --name 实验室       # 建租户，自己是 owner
nest tenant add lab bob --role editor     # 把人加进来
nest --tenant lab ls                      # 以 lab 的身份列文件
nest tenant acl docs/report.md --user bob --role editor
nest --tenant lab audit -n 20             # 看审计
```

HTTP 上用 `X-Nest-Tenant: lab` 头选择租户，不传就是个人租户（slug 等于用户名）。

## 网页控制台

`nest serve` 之后打开 `http://127.0.0.1:8780/`：

- 文件：上传、下载、看版本、删除
- 搜索：按内容搜，结果带上下文片段
- 任务：一键重建索引 / 校验 blob / 清理孤儿 blob，看进度和错误
- 状态：文件、版本、去重省下的空间、索引文档数

![nest 控制台](docs/screenshot.png)

页面是单文件前端，没有构建步骤；带 `manifest.webmanifest` 与 `sw.js`，Safari/Chrome 里可以「添加到主屏幕」当小应用用。
`/?tab=jobs` 之类的深链会直接打开对应标签。

## 检索

文本文件（Markdown、代码、日志、CSV……）上传时就会建两种索引：

- **词法**：SQLite FTS5，英文按词、中文按「单字 + 相邻二字组」，`bm25()` 打分
- **向量**：256 维哈希词袋（`blake2b` 分桶 ±1、`1+log(tf)` 加权、L2 归一化）

默认 `hybrid`：`0.6 × 词法名次分 + 0.4 × 余弦`，两边都找不到就返回空。

```bash
nest search 冲突                     # 混合
nest search 预算 --mode fts          # 只看词法
nest search 备份 --mode vector       # 只看向量
nest search "path:docs ext:md 去重"  # 字段过滤也可以写进查询
```

200 篇 / 266 KB 的语料（`tools/bench_search.py --docs 200`）：

| 模式 | p50 | p95 |
| --- | --- | --- |
| hybrid | 2.6 ms | 3.0 ms |
| fts | 0.7 ms | 0.8 ms |
| vector | 2.2 ms | 2.5 ms |

1000 篇 / 1.3 MB 时分别是 13.9 / 2.9 / 11.3 ms p50（入库 p50 0.9 ms）。

## 分享

```bash
nest share docs/report.md --ttl 24             # 24 小时后过期
nest share docs/report.md --one-time           # 下载一次就失效
nest shares                                    # 列出所有链接
nest unshare <token>                           # 立刻撤销
```

链接形如 `http://127.0.0.1:8780/s/<token>`，打开是一个下载页；`/s/<token>/raw` 是文件本体。
拿到链接的人不需要账号，但链接就是凭证——别发到公开的地方。
过期、一次性、撤销三种失效方式都在服务端校验。

## 后台任务

服务端 `nest serve` 启动时会带一个后台 worker。可以把耗时的事排成任务：

```bash
nest jobs                      # 看最近的任务
nest jobs kinds                # 有哪些任务类型
nest jobs enqueue index.reindex --payload '{"path": "docs"}'
nest jobs enqueue blob.verify
nest jobs enqueue storage.gc
nest jobs show <id>            # 进度、重试次数、结果
nest jobs cancel <id>          # 取消还没开始的任务
```

- `index.reindex`：按当前版本重建内容索引（可只重建某个前缀）
- `blob.verify`：逐个 blob 重算 sha256，发现不一致就失败并列出前几个
- `storage.gc`：删掉没有版本引用的 blob

任务失败会按 `max_attempts`（默认 3）退避重试，最终失败会留下 `last_error`。

## 命令

| 命令 | 作用 |
| --- | --- |
| `nest init` | 建数据目录与数据库 |
| `nest serve [--host --port]` | 启动 HTTP 服务 |
| `nest user add <名字>` | 新建用户 |
| `nest token create <名字> [--days]` | 给用户签 token |
| `nest login <名字>` / `logout` | 登录 / 登出（token 落在本地） |
| `nest upload <本地> [远端]` | 上传（`-` 表示读 stdin） |
| `nest ls` / `rm <路径...>` | 列出 / 删除 |
| `nest get <路径> [-o 文件] [--version]` | 下载当前或历史版本 |
| `nest versions <路径>` | 看版本历史 |
| `nest stats` / `status` | 服务端统计 / 连通性与登录态 |
| `nest sync <目录> [--dry-run] [--delete]` | 增量同步一个目录 |
| `nest changes [--since]` / `watch` | 看变更日志 / 盯事件流 |
| `nest search <词> [-n] [--mode] [--path/--ext/--since]` | 混合检索（也可靠 `path:docs ext:md` 写在查询里） |
| `nest share <路径> [--ttl 小时] [--one-time]` | 生成分享链接 |
| `nest shares` / `unshare <token>` | 列出 / 撤销分享链接 |
| `nest jobs [enqueue/show/cancel/kinds]` | 后台任务：排队、查看、取消 |
| `nest migrate` / `gc [--apply]` | 迁移 schema / 清理孤儿 blob |
| `nest passwd <名字>` | 改口令 |

全局参数：`--home`、`--url`、`--token`、`--json`。
token 解析顺序：`--token` → `NEST_TOKEN` → `~/.nest/token`。

## 部署

```bash
docker compose up -d
# 数据在 ./data，服务在 http://127.0.0.1:8780
```

或者直接跑：

```bash
docker build -t nest:0.1 .
docker run -d -p 8780:8780 -v "$PWD/data:/data" -e NEST_HOME=/data nest:0.1
```

## 压测

```bash
python tools/load_test.py --clients 8 --ops 20
```

本机（M 系列 Mac，单进程 stdlib 服务，未调优）8 并发 × 480 次操作：

| 操作 | p50 | p95 |
| --- | --- | --- |
| 上传 2.3 KB | 10.2 ms | 46.9 ms |
| 下载 | 3.6 ms | 10.2 ms |
| 混合检索 | 10.3 ms | 28.1 ms |

合计约 585 req/s，0 失败。要更高吞吐就多开几个进程 + 前置 Caddy。

## 运维

```bash
nest doctor                      # 一键体检：连通性、磁盘、卡住的任务、最近错误
nest diag                        # 版本、库大小、blob 占用、任务分布、磁盘
nest metrics                     # Prometheus 文本格式（也可以直接 curl /metrics）
nest backup ~/nest-$(date +%F).tar.gz   # 停服务前后都能跑，db 用 SQLite backup 快照
nest restore ~/nest-2026-11-29.tar.gz --force
```

- `/metrics` 不需要 token（只有聚合数，没有路径与内容）
- `/api/v1/diag` 需要 token，返回服务端诊断详情
- 备份包里是 `nest.db` + `blobs/` + `meta.json`，恢复要求目标目录空或 `--force`
- 部署模板与升级、备份、排障步骤见 [docs/ops.md](docs/ops.md)

## 数据放在哪

```
~/.nest/
├── nest.db        # SQLite（users / sessions / files / versions / blobs）
├── blobs/         # blobs/aa/bb/<sha256>
├── tmp/           # 上传临时文件
└── token          # `nest login` 存下来的 token（0600）
```

备份只要打包整个 `~/.nest`；`nest gc` 会告诉你哪里还能省。

## 开发

```bash
git clone git@github.com:AAAAyano206/nest.git
cd nest
uv venv --python 3.9 && source .venv/bin/activate
uv pip install -e ".[dev]"
pytest
```

测试不碰真实 `~/.nest`：每个用例用 `tmp_path` 里的临时 home，HTTP 用例在本机随机端口起一个服务。

## 发版

改版本号 + 补 `CHANGELOG.md`，然后：

```bash
git tag -a v0.2.0 && git push origin v0.2.0
```

tag 触发的 Action 会跑测试、构建 wheel/sdist 并创建 Release（notes 从 CHANGELOG 里抽）。
重发旧版本用 Actions 里的 `release` 工作流手动填 tag。

## 隐私

nest 只跑在你自己的机器上：没有遥测，不向任何第三方发请求。
账号口令用 scrypt 存（没有 OpenSSL scrypt 的构建自动回退 pbkdf2-SHA256），token 只存哈希；真正的数据永远在 `~/.nest` 里。

## License

MIT © 2026 ayano
