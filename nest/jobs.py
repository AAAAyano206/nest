"""后台任务。

服务端只有一个小 worker：按 `run_at` 取一条 pending 任务，跑完写回结果。
失败会按次数退避重试；同一时刻只有一个 worker，用 SQLite 事务保证不重复领。
"""

from __future__ import annotations

import datetime as dt
import json
import sqlite3
import threading
import uuid
from typing import Callable, Dict, List, Optional

from . import db, search, storage

MAX_ATTEMPTS = 3
RETRY_BACKOFF = 5.0
STAMP = "%Y-%m-%dT%H:%M:%SZ"

HANDLERS: Dict[str, Callable] = {}


class JobError(RuntimeError):
    """任务不存在、类型未知或者跑失败了。"""


def register(kind: str):
    def wrap(handler):
        HANDLERS[kind] = handler
        return handler

    return wrap


def kinds() -> List[str]:
    return sorted(HANDLERS)


def _shift(stamp: str, seconds: float) -> str:
    moment = dt.datetime.strptime(stamp, STAMP).replace(tzinfo=dt.timezone.utc)
    return (moment + dt.timedelta(seconds=seconds)).strftime(STAMP)


def _decode(row: sqlite3.Row) -> dict:
    job = dict(row)
    try:
        job["payload"] = json.loads(job.get("payload") or "{}")
    except (TypeError, ValueError):
        job["payload"] = {}
    if job.get("result"):
        try:
            job["result"] = json.loads(job["result"])
        except (TypeError, ValueError):
            pass
    else:
        job["result"] = None
    job["progress"] = float(job.get("progress") or 0.0)
    return job


def enqueue(
    conn: sqlite3.Connection,
    user_id: int,
    kind: str,
    payload: Optional[dict] = None,
    delay: float = 0.0,
    max_attempts: int = MAX_ATTEMPTS,
) -> dict:
    if kind not in HANDLERS:
        raise JobError("未知任务类型：%s（可选：%s）" % (kind, ", ".join(kinds())))
    job_id = uuid.uuid4().hex
    stamp = db.now()
    with conn:
        conn.execute(
            "INSERT INTO jobs (id, user_id, kind, payload, status, progress, attempts,"
            " max_attempts, run_at, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, 'pending', 0, 0, ?, ?, ?, ?)",
            (
                job_id,
                user_id,
                kind,
                json.dumps(payload or {}, ensure_ascii=False),
                max(1, int(max_attempts)),
                _shift(stamp, max(0.0, float(delay))),
                stamp,
                stamp,
            ),
        )
    return get(conn, user_id, job_id)


def _match(conn, user_id: int, job_id: str) -> Optional[sqlite3.Row]:
    rows = conn.execute(
        "SELECT * FROM jobs WHERE user_id = ? AND id LIKE ?", (user_id, job_id + "%")
    ).fetchall()
    if len(rows) != 1:
        return None
    return rows[0]


def get(conn: sqlite3.Connection, user_id: int, job_id: str) -> Optional[dict]:
    row = _match(conn, user_id, job_id)
    return _decode(row) if row else None


def list_jobs(conn: sqlite3.Connection, user_id: int, status: str = "", limit: int = 50) -> List[dict]:
    limit = max(1, min(200, int(limit)))
    if status:
        rows = conn.execute(
            "SELECT * FROM jobs WHERE user_id = ? AND status = ? "
            "ORDER BY created_at DESC LIMIT ?",
            (user_id, status, limit),
        ).fetchall()
    else:
        rows = conn.execute(
            "SELECT * FROM jobs WHERE user_id = ? ORDER BY created_at DESC LIMIT ?",
            (user_id, limit),
        ).fetchall()
    return [_decode(row) for row in rows]


def cancel(conn: sqlite3.Connection, user_id: int, job_id: str) -> bool:
    row = _match(conn, user_id, job_id)
    if row is None or row["status"] not in ("pending", "running"):
        return False
    stamp = db.now()
    with conn:
        conn.execute(
            "UPDATE jobs SET status = 'cancelled', finished_at = ?, updated_at = ? "
            "WHERE id = ? AND status IN ('pending', 'running')",
            (stamp, stamp, row["id"]),
        )
    return True


def claim(conn: sqlite3.Connection) -> Optional[dict]:
    stamp = db.now()
    row = conn.execute(
        "SELECT * FROM jobs WHERE status = 'pending' AND run_at <= ? "
        "ORDER BY run_at, created_at LIMIT 1",
        (stamp,),
    ).fetchone()
    if row is None:
        return None
    with conn:
        cursor = conn.execute(
            "UPDATE jobs SET status = 'running', started_at = ?, attempts = attempts + 1,"
            " updated_at = ? WHERE id = ? AND status = 'pending'",
            (stamp, stamp, row["id"]),
        )
        if cursor.rowcount != 1:
            return None
    return get_by_id(conn, row["id"])


def _progress(conn: sqlite3.Connection, job_id: str, fraction: float) -> None:
    value = max(0.0, min(1.0, float(fraction)))
    with conn:
        conn.execute(
            "UPDATE jobs SET progress = ?, updated_at = ? WHERE id = ?",
            (value, db.now(), job_id),
        )


def _finish(conn: sqlite3.Connection, job: dict, result: dict) -> None:
    stamp = db.now()
    with conn:
        conn.execute(
            "UPDATE jobs SET status = 'done', progress = 1.0, result = ?, finished_at = ?,"
            " updated_at = ? WHERE id = ?",
            (json.dumps(result or {}, ensure_ascii=False), stamp, stamp, job["id"]),
        )


def _fail(conn: sqlite3.Connection, job: dict, message: str) -> None:
    stamp = db.now()
    attempts = int(job.get("attempts") or 0)
    if attempts >= int(job.get("max_attempts") or MAX_ATTEMPTS):
        with conn:
            conn.execute(
                "UPDATE jobs SET status = 'failed', last_error = ?, finished_at = ?,"
                " updated_at = ? WHERE id = ?",
                (message, stamp, stamp, job["id"]),
            )
        return
    with conn:
        conn.execute(
            "UPDATE jobs SET status = 'pending', last_error = ?, run_at = ?, updated_at = ?"
            " WHERE id = ?",
            (message, _shift(stamp, RETRY_BACKOFF * attempts), stamp, job["id"]),
        )


def run_job(conn: sqlite3.Connection, config, job: dict) -> dict:
    handler = HANDLERS.get(job["kind"])
    if handler is None:
        _fail(conn, job, "任务类型不存在：%s" % job["kind"])
        return get_by_id(conn, job["id"]) or job
    try:
        result = handler(conn, config, job, lambda fraction: _progress(conn, job["id"], fraction))
    except Exception as exc:  # noqa: BLE001 - 任务失败要写回，不往外抛
        _fail(conn, job, "%s: %s" % (type(exc).__name__, exc))
    else:
        _finish(conn, job, result or {})
    return get_by_id(conn, job["id"]) or job


def get_by_id(conn: sqlite3.Connection, job_id: str) -> Optional[dict]:
    row = conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
    return _decode(row) if row else None


def run_once(conn: sqlite3.Connection, config) -> Optional[dict]:
    job = claim(conn)
    if job is None:
        return None
    return run_job(conn, config, job)


def start_worker(config, interval: float = 1.0):
    """起一个后台线程；返回 (thread, stop_event)。"""

    stop = threading.Event()

    def loop():
        conn = db.open_db(config.home)
        try:
            while not stop.is_set():
                worked = False
                try:
                    worked = run_once(conn, config) is not None
                except sqlite3.Error:
                    worked = False
                if not worked:
                    stop.wait(interval)
        finally:
            conn.close()

    thread = threading.Thread(target=loop, name="nest-worker", daemon=True)
    thread.start()
    return thread, stop


# ---- 内置任务 ----


@register("index.reindex")
def job_reindex(conn, config, job, progress) -> dict:
    user_id = job["user_id"]
    prefix = str((job.get("payload") or {}).get("path") or "")
    files = storage.list_files(conn, user_id)
    if prefix:
        files = [row for row in files if row["path"].startswith(prefix)]
    total = max(1, len(files))
    indexed = skipped = 0
    for index, row in enumerate(files, 1):
        sha = row.get("sha")
        if not sha:
            skipped += 1
        else:
            data = storage.read_blob(config.blobs_dir, sha)
            if search.index_file(conn, user_id, row["path"], data):
                indexed += 1
            else:
                skipped += 1
        progress(index / total)
    return {"indexed": indexed, "skipped": skipped, "total": len(files)}


@register("blob.verify")
def job_verify(conn, config, job, progress) -> dict:
    files = sorted(path for path in config.blobs_dir.rglob("*") if path.is_file())
    total = max(1, len(files))
    bad = []
    for index, path in enumerate(files, 1):
        if storage.sha256_bytes(path.read_bytes()) != path.name:
            bad.append(path.name[:12])
        progress(index / total)
    if bad:
        raise JobError("%d 个 blob 内容对不上：%s" % (len(bad), ", ".join(bad[:5])))
    return {"checked": len(files)}


@register("storage.gc")
def job_gc(conn, config, job, progress) -> dict:
    removed = storage.gc(conn, config.blobs_dir, dry_run=False)
    progress(1.0)
    return {"removed": len(removed)}
