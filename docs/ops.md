# 运维手册

nest 是一个单进程服务：一个 SQLite 库 + 一个 blob 目录。运维的重点是「备份好、看得见、升级不慌」。

## 目录

- 数据目录：`$NEST_HOME`（默认 `~/.nest`）
  - `nest.db`（WAL 模式下还会有 `-wal` / `-shm`）
  - `blobs/ab/cd/<sha256>` 内容寻址存储
  - `token`（CLI 登录后保存的 token，0600）

## 部署

### systemd（Linux）

```ini
# /etc/systemd/system/nest.service
[Unit]
Description=nest personal data hub
After=network.target

[Service]
Type=simple
User=nest
Environment=NEST_HOME=/var/lib/nest
ExecStart=/usr/local/bin/nest serve --host 127.0.0.1 --port 8780
Restart=on-failure
RestartSec=3
NoNewPrivileges=true
PrivateTmp=true
ProtectSystem=strict
ReadWritePaths=/var/lib/nest

[Install]
WantedBy=multi-user.target
```

```bash
sudo systemctl daemon-reload && sudo systemctl enable --now nest
curl -s localhost:8780/api/v1/health
```

### launchd（macOS）

```xml
<!-- ~/Library/LaunchAgents/dev.nest.serve.plist -->
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>Label</key><string>dev.nest.serve</string>
  <key>ProgramArguments</key>
  <array>
    <string>/Users/me/.local/bin/nest</string>
    <string>serve</string>
    <string>--host</string><string>127.0.0.1</string>
  </array>
  <key>EnvironmentVariables</key><dict><key>NEST_HOME</key><string>/Users/me/.nest</string></dict>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><true/>
  <key>StandardOutPath</key><string>/tmp/nest.log</string>
  <key>StandardErrorPath</key><string>/tmp/nest.err</string>
</dict></plist>
```

```bash
launchctl load ~/Library/LaunchAgents/dev.nest.serve.plist
```

### 反向代理

想让别的设备访问，建议放在 Caddy / nginx 后面加 TLS，不要直接暴露 8780：

```caddyfile
nest.example.com {
    reverse_proxy 127.0.0.1:8780
}
```

## 备份

```bash
# 每天 3 点备份，保留 14 天
0 3 * * * /usr/local/bin/nest backup /backup/nest-$(date +\%F).tar.gz && find /backup -name 'nest-*.tar.gz' -mtime +14 -delete
```

备份用 SQLite 的 backup API 做一致性快照，服务在跑也能备份；包里是 `nest.db`、`blobs/`、`meta.json`。
恢复前先停服务，然后：

```bash
nest restore /backup/nest-2026-11-29.tar.gz --force
nest serve
```

## 监控

```yaml
# prometheus.yml
scrape_configs:
  - job_name: nest
    static_configs:
      - targets: ["127.0.0.1:8780"]
```

关键指标：

| 指标 | 含义 |
| --- | --- |
| `nest_up` | 服务是否活着 |
| `nest_files` / `nest_versions` | 文件与版本数 |
| `nest_blobs` / `nest_blob_bytes_total` | 实际存储占用 |
| `nest_dedupe_saved_bytes` | 去重省下的空间 |
| `nest_jobs{status}` | 各状态任务数（`failed` 涨了要看） |
| `nest_http_requests_total{method,code}` | 请求计数，5xx 比例 |
| `nest_index_documents` | 检索索引文档数 |

没有 Prometheus 也能用 `nest doctor` 手动体检；`nest diag` 会给出库大小、WAL、卡住的任务和最近一次失败原因。

## 升级

```bash
pipx upgrade nest            # 或者 uv tool upgrade nest
nest migrate                 # 幂等，把 schema 升到最新
sudo systemctl restart nest
```

- schema 迁移是只追加的，`migrate` 可以反复跑
- 升级前先 `nest backup`，出问题能整包退回去
- 老版本数据目录直接可用，不需要导出再导入

## 排障

| 现象 | 先看 |
| --- | --- |
| 打不开网页 | `curl /api/v1/health`、`nest doctor` |
| 登录失败 | token 是否过期（`nest login` 重新拿） |
| 搜索没结果 | `nest jobs enqueue index.reindex` 重建索引；`nest diag` 看索引文档数 |
| 磁盘涨得快 | `nest diag` 的 blob 占用；`nest gc` 清孤儿 blob（先 `--dry-run`） |
| 任务一直 running | `nest doctor` 的卡住任务数；重启服务会让 running 的任务留在原地，需要手动取消 |
| 恢复后 401 | token 存在库里，恢复旧包会让旧 token 生效，重新 `nest login` 即可 |
