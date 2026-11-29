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
| 网页控制台 | 浏览器里管理文件、搜索、跑任务、看统计；带 manifest 与 service worker，可「添加到主屏幕」 |
| 后台任务 | 服务端小 worker：`index.reindex` / `blob.verify` / `storage.gc`，失败退避重试，进度可查 |
| 内容检索 | 文本文件入库时建索引，`nest search 关键词` 按内容找文件；英文按词、中文按二字组 |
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

## 网页控制台

`nest serve` 之后打开 `http://127.0.0.1:8780/`：

- 文件：上传、下载、看版本、删除
- 搜索：按内容搜，结果带上下文片段
- 任务：一键重建索引 / 校验 blob / 清理孤儿 blob，看进度和错误
- 状态：文件、版本、去重省下的空间、索引文档数

![nest 控制台](docs/screenshot.png)

页面是单文件前端，没有构建步骤；带 `manifest.webmanifest` 与 `sw.js`，Safari/Chrome 里可以「添加到主屏幕」当小应用用。
`/?tab=jobs` 之类的深链会直接打开对应标签。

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
| `nest search <词> [-n]` | 按文件内容搜索（中文二字词也可以） |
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
