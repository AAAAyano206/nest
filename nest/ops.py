"""运维：指标、体检、备份与恢复。

M6 的目标是「能放心长期跑」：Prometheus 能抓、出问题能自检、数据能整包搬走。
"""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
import tarfile
import tempfile
import threading
import time
from pathlib import Path

from . import __version__, db, storage

STARTED_AT = time.time()
LOCK = threading.Lock()
REQUESTS = {}

STUCK_SECONDS = 900


def record_request(method: str, status: int) -> None:
    with LOCK:
        key = (method, int(status))
        REQUESTS[key] = REQUESTS.get(key, 0) + 1


def request_counts() -> dict:
    with LOCK:
        return dict(REQUESTS)


def _dir_size(path: Path) -> int:
    total = 0
    for root, _dirs, files in os.walk(path):
        for name in files:
            try:
                total += os.path.getsize(os.path.join(root, name))
            except OSError:
                continue
    return total


def _documents(conn) -> int:
    try:
        return int(conn.execute("SELECT COUNT(*) AS n FROM documents").fetchone()["n"])
    except sqlite3.OperationalError:
        return 0


def _search_mode(conn) -> str:
    try:
        row = conn.execute("SELECT value FROM meta WHERE key = 'search_mode'").fetchone()
        return row["value"] if row else "fts"
    except sqlite3.OperationalError:
        return "fts"


def _job_counts(conn) -> dict:
    rows = conn.execute("SELECT status, COUNT(*) AS n FROM jobs GROUP BY status").fetchall()
    return {row["status"]: int(row["n"]) for row in rows}


def metrics_text(conn, config) -> str:
    stats = storage.stats(conn, config.blobs_dir)
    users = conn.execute("SELECT COUNT(*) AS n FROM users").fetchone()["n"]
    documents = _documents(conn)
    db_bytes = config.db_path.stat().st_size if config.db_path.exists() else 0
    lines = [
        "# HELP nest_up 服务是否在跑",
        "# TYPE nest_up gauge",
        "nest_up 1",
        "# HELP nest_uptime_seconds 进程运行秒数",
        "# TYPE nest_uptime_seconds gauge",
        "nest_uptime_seconds %.1f" % (time.time() - STARTED_AT),
        "nest_info{version=\"%s\",schema=\"%s\"} 1" % (__version__, db.SCHEMA_VERSION),
        "nest_users %d" % int(users),
        "nest_files %d" % int(stats["files"]),
        "nest_versions %d" % int(stats["versions"]),
        "nest_blobs %d" % int(stats["blobs"]),
        "nest_blob_bytes_total %d" % int(stats["blob_bytes"]),
        "nest_logical_bytes_total %d" % int(stats["logical_bytes"]),
        "nest_dedupe_saved_bytes %d" % int(stats["saved_bytes"]),
        "nest_index_documents %d" % int(documents),
        "nest_db_bytes %d" % int(db_bytes),
        "nest_blob_dir_bytes %d" % int(_dir_size(config.blobs_dir)),
    ]
    for status, count in sorted(_job_counts(conn).items()):
        lines.append('nest_jobs{status="%s"} %d' % (status, count))
    for (method, status), count in sorted(request_counts().items()):
        lines.append('nest_http_requests_total{method="%s",code="%s"} %d' % (method, status, count))
    return "\n".join(lines) + "\n"


def diag(conn, config) -> dict:
    stats = storage.stats(conn, config.blobs_dir)
    stamp = db.now()
    stuck = conn.execute(
        "SELECT COUNT(*) AS n FROM jobs WHERE status = 'running' AND updated_at < ?",
        (stamp,),
    ).fetchone()["n"]
    last_error = conn.execute(
        "SELECT id, kind, last_error FROM jobs WHERE last_error IS NOT NULL "
        "ORDER BY updated_at DESC LIMIT 1"
    ).fetchone()
    used = shutil.disk_usage(str(config.home))
    total_requests = sum(request_counts().values())
    return {
        "version": __version__,
        "schema": db.current_version(conn),
        "home": str(config.home),
        "uptime_seconds": round(time.time() - STARTED_AT, 1),
        "db_bytes": config.db_path.stat().st_size if config.db_path.exists() else 0,
        "wal_bytes": (config.db_path.with_name(config.db_path.name + "-wal").stat().st_size
                      if config.db_path.with_name(config.db_path.name + "-wal").exists() else 0),
        "blob_dir_bytes": _dir_size(config.blobs_dir),
        "disk": {"total": used.total, "used": used.used, "free": used.free},
        "stats": stats,
        "search": {"documents": _documents(conn), "mode": _search_mode(conn)},
        "jobs": _job_counts(conn),
        "stuck_jobs": int(stuck),
        "last_error": dict(last_error) if last_error else None,
        "requests": total_requests,
    }


def backup(config, target: Path) -> dict:
    """打一个 tar.gz：db 快照 + blobs + 一份 meta。"""

    target = Path(target)
    target.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)
        snapshot = tmp_path / "nest.db"
        source = sqlite3.connect(str(config.db_path))
        try:
            destination = sqlite3.connect(str(snapshot))
            try:
                source.backup(destination)
            finally:
                destination.close()
        finally:
            source.close()
        meta = {
            "version": __version__,
            "schema": db.SCHEMA_VERSION,
            "created_at": db.now(),
            "blobs": sum(1 for _ in config.blobs_dir.rglob("*") if _.is_file())
            if config.blobs_dir.exists() else 0,
        }
        (tmp_path / "meta.json").write_text(json.dumps(meta, ensure_ascii=False), encoding="utf-8")
        with tarfile.open(target, "w:gz") as archive:
            archive.add(snapshot, arcname="nest.db")
            archive.add(tmp_path / "meta.json", arcname="meta.json")
            if config.blobs_dir.exists():
                archive.add(config.blobs_dir, arcname="blobs")
    return {
        "path": str(target),
        "bytes": target.stat().st_size,
        "blobs": meta["blobs"],
        "created_at": meta["created_at"],
    }


def restore(config, source: Path, force: bool = False) -> dict:
    source = Path(source)
    if not source.exists():
        raise FileNotFoundError(str(source))
    exists = config.db_path.exists()
    if exists and not force:
        raise RuntimeError("目标里已经有 nest.db 了，确认要覆盖请加 --force")
    config.ensure()
    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)
        with tarfile.open(source, "r:gz") as archive:
            archive.extractall(tmp_path)
        restored_db = tmp_path / "nest.db"
        if not restored_db.exists():
            raise RuntimeError("这个包里没有 nest.db")
        shutil.copy2(restored_db, config.db_path)
        restored_blobs = tmp_path / "blobs"
        if restored_blobs.exists():
            if config.blobs_dir.exists():
                shutil.rmtree(config.blobs_dir)
            shutil.copytree(restored_blobs, config.blobs_dir)
    conn = db.open_db(config.home)
    try:
        version = db.current_version(conn)
    finally:
        conn.close()
    return {"db": str(config.db_path), "schema": version, "blobs": str(config.blobs_dir)}
