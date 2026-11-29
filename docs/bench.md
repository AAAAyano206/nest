# 基准

## 方法

| 项 | 值 |
| --- | --- |
| 机器 | Apple Silicon macOS，16 GB |
| Python | 3.9.6（venv） |
| SQLite | 3.54.0 |
| PostgreSQL | 16.16（`/tmp` Unix socket，端口 55432） |
| 负载 | 200 个文件 × 2 KB，10% 内容重复 |
| blob 负载 | 300 次写入 × 1 KB，去重后 100 个 blob |

元数据基准用 `tools/bench_backends.py`：

```bash
NEST_PG_DSN="postgresql://nest@/postgres?host=/tmp&port=55432" \
  .venv/bin/python tools/bench_backends.py --files 200 --size 2048
```

两个后端用同一个临时 blob 目录，比的只是元数据层；每次操作单独计时，报 p50 / p95。

## 结果

### 元数据：SQLite vs PostgreSQL

| 后端 | 操作 | p50 | p95 | 合计 |
| --- | --- | --- | --- | --- |
| SQLite | 写 | 0.30 ms | 0.37 ms | 0.07 s |
| SQLite | 读 | 0.01 ms | 0.01 ms | 0.004 s |
| SQLite | 列表 | 0.21 ms | 0.22 ms | 0.004 s |
| PostgreSQL | 写 | 0.41 ms | 0.47 ms | 0.08 s |
| PostgreSQL | 读 | 0.03 ms | 0.04 ms | 0.01 s |
| PostgreSQL | 列表 | 0.22 ms | 0.26 ms | 0.005 s |

### blob：local vs packed

| 后端 | 写 p50 | 写 p95 | 读 p50 | 读 p95 | 磁盘文件数 |
| --- | --- | --- | --- | --- | --- |
| local | 0.01 ms | 0.24 ms | 0.02 ms | 0.03 ms | 100 |
| packed | 0.23 ms | 2.03 ms | 0.22 ms | 0.26 ms | 4（pack + 索引 + WAL） |

## 怎么读

- 单次操作都在亚毫秒到毫秒级，差距在总量上才明显：200 次写入 SQLite 快约 15%，PostgreSQL 走 socket 也只要 0.4 ms/次。
- packed 把 100 个文件压成 4 个，代价是写入串行化（一把锁 + fsync）和读时的 seek：写慢约 20 倍，读慢约 10 倍，但绝对值仍是 0.2 ms 量级。
- 这两个后端是为「文件多、inode 紧张」和「想把元数据放到已有 PG」准备的，默认路径不变。

## 局限

- 只测了单机单进程；没有测并发、崩溃恢复、跨机网络延迟。
- PostgreSQL 后端还没有跑搜索/队列，基准只覆盖文件元数据。
- packed 没有做压实（compact），删掉的 blob 会在 pack 里留空洞。
