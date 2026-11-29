# 部署

## 镜像

仓库自带 `Dockerfile`（python:3.12-slim + 非 root 可选的 10001 用户）：

```bash
docker build -t ghcr.io/aaaaayano206/nest:0.11.0 .
docker run --rm -p 8780:8780 -v nest-data:/data \
  -e NEST_HOME=/data -e NEST_RATE_LIMIT=600/60 \
  ghcr.io/aaaaayano206/nest:0.11.0
```

## Helm

```bash
helm install nest deploy/helm/nest \
  --set image.repository=ghcr.io/aaaaayano206/nest \
  --set image.tag=0.11.0 \
  --set persistence.size=20Gi
kubectl port-forward svc/nest-nest 8780:8780
```

打开 `http://127.0.0.1:8780/`，注册的第一个用户会成为 admin。

### 常用 values

| 值 | 默认 | 说明 |
| --- | --- | --- |
| `image.repository` / `image.tag` | `ghcr.io/aaaaayano206/nest` / `0.11.0` | 镜像 |
| `replicaCount` | `1` | 副本数；SQLite 只能 1 个写者 |
| `persistence.size` | `10Gi` | `/data` 的 PVC 大小 |
| `nest.rateLimit` | `600/60` | 注入 `NEST_RATE_LIMIT` |
| `ingress.enabled` / `ingress.host` | `false` / `nest.local` | 可选 Ingress |
| `autoscaling.enabled` | `false` | HPA（需 PostgreSQL 才能多副本） |
| `resources` | 100m/128Mi → 1/512Mi | 请求与上限 |

### Ingress

```bash
helm upgrade nest deploy/helm/nest --reuse-values \
  --set ingress.enabled=true --set ingress.host=nest.example.com \
  --set ingress.className=nginx
```

### 多副本

SQLite 只支持单写者，`replicaCount > 1` 时会写冲突。要横向扩，先接 PostgreSQL
（`NEST_PG_DSN`，见 `docs/bench.md`），再把 `replicaCount` 或 HPA 打开；blob 目录还需要 RWX 存储
（或 `NEST_BLOB_BACKEND=packed` + 共享卷，仍受单文件写入限制）。

## 备份

```bash
kubectl exec deploy/nest-nest -- nest backup /data/backup-$(date +%F).tar.gz
kubectl cp nest-nest-xxxx:/data/backup-2026-11-29.tar.gz ./backup.tar.gz
```

恢复：`nest restore backup.tar.gz --force`（会覆盖当前 `/data`，先确认）。

## 升级与回滚

```bash
helm upgrade nest deploy/helm/nest --set image.tag=0.12.0
helm rollback nest 1
```

升级前先跑一次 `nest doctor`，再 `nest backup`。回滚镜像后，如果 schema 已迁移到更高版本，
需要恢复对应备份（`schema_version` 只增不减）。

## CI 压测门槛

`.github/workflows/load.yml` 每次 push 跑：

```bash
python tools/load_test.py --clients 8 --ops 40 --max-p95 300 --max-errors 0
```

8 个并发客户端 × 40 次（上传 / 下载 / 检索交替），任何一类 p95 超过 300 ms 或出现错误就失败。
本机基准在 `docs/bench.md`，CI 的数字会随 runner 波动，门槛留了余量。
