#!/usr/bin/env python3
"""对比 SQLite 与 PostgreSQL 后端的写入 / 读取 / 列举耗时。

用法：
    NEST_PG_DSN="postgresql://nest@/postgres?host=/tmp&port=55432" \
    .venv/bin/python tools/bench_backends.py --files 200 --size 2048

两个后端都把 blob 放在同一个临时目录里，所以比较的是元数据层。
"""

from __future__ import annotations

import argparse
import os
import random
import statistics
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from nest import auth, db, pgdb, storage  # noqa: E402


def percentile(values, pct):
    if not values:
        return 0.0
    ordered = sorted(values)
    index = min(len(ordered) - 1, int(round((pct / 100.0) * (len(ordered) - 1))))
    return ordered[index]


def report(name, samples, total):
    print(
        "%-10s 次数 %4d | 平均 %7.2f ms | p50 %7.2f ms | p95 %7.2f ms | 合计 %6.2f s"
        % (name, len(samples), statistics.mean(samples), percentile(samples, 50),
           percentile(samples, 95), total)
    )


def run_sqlite(root: Path, files: int, size: int, keep: list):
    home = root / "sqlite-home"
    blobs = root / "sqlite-blobs"
    home.mkdir(parents=True, exist_ok=True)
    blobs.mkdir(parents=True, exist_ok=True)
    conn = db.open_db(home)
    user = auth.create_user(conn, "bench", "bench-pass", role="admin")
    payloads = [os.urandom(size) for _ in range(max(1, files // 4))]
    write, read, list_samples = [], [], []
    started = time.perf_counter()
    for index in range(files):
        data = payloads[index % len(payloads)] if index % 10 == 0 else os.urandom(size)
        started_at = time.perf_counter()
        storage.put_file(conn, blobs, user["id"], "docs/file-%04d.md" % index, data)
        write.append((time.perf_counter() - started_at) * 1000)
    write_total = time.perf_counter() - started
    started = time.perf_counter()
    for index in range(files):
        started_at = time.perf_counter()
        storage.resolve(conn, user["id"], "docs/file-%04d.md" % index)
        read.append((time.perf_counter() - started_at) * 1000)
    read_total = time.perf_counter() - started
    started = time.perf_counter()
    for _ in range(max(1, files // 10)):
        started_at = time.perf_counter()
        storage.list_files(conn, user["id"])
        list_samples.append((time.perf_counter() - started_at) * 1000)
    list_total = time.perf_counter() - started
    keep.extend(
        [
            ("sqlite 写", write, write_total),
            ("sqlite 读", read, read_total),
            ("sqlite 列表", list_samples, list_total),
        ]
    )
    conn.close()


def run_postgres(root: Path, files: int, size: int, keep: list, dsn: str):
    blobs = root / "pg-blobs"
    blobs.mkdir(parents=True, exist_ok=True)
    store = pgdb.PgStore(dsn, blobs)
    store.ensure()
    conn = store.connect()
    user_id = store.ensure_user("pg-bench-%d" % random.randint(1000, 9999))
    payloads = [os.urandom(size) for _ in range(max(1, files // 4))]
    write, read, list_samples = [], [], []
    started = time.perf_counter()
    for index in range(files):
        data = payloads[index % len(payloads)] if index % 10 == 0 else os.urandom(size)
        started_at = time.perf_counter()
        store.put_file(conn, user_id, "bench/file-%04d.md" % index, data)
        write.append((time.perf_counter() - started_at) * 1000)
    write_total = time.perf_counter() - started
    started = time.perf_counter()
    for index in range(files):
        started_at = time.perf_counter()
        store.get_file(conn, user_id, "bench/file-%04d.md" % index)
        read.append((time.perf_counter() - started_at) * 1000)
    read_total = time.perf_counter() - started
    started = time.perf_counter()
    for _ in range(max(1, files // 10)):
        started_at = time.perf_counter()
        store.list_files(conn, user_id)
        list_samples.append((time.perf_counter() - started_at) * 1000)
    list_total = time.perf_counter() - started
    keep.extend(
        [
            ("pg 写", write, write_total),
            ("pg 读", read, read_total),
            ("pg 列表", list_samples, list_total),
        ]
    )
    conn.close()


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--files", type=int, default=200)
    parser.add_argument("--size", type=int, default=2048)
    parser.add_argument("--dsn", default=os.environ.get("NEST_PG_DSN", pgdb.DEFAULT_DSN))
    args = parser.parse_args()

    root = Path(tempfile.mkdtemp(prefix="nest-bench-"))
    print("工作目录：%s" % root)
    print("每个后端 %d 个文件，每个 %d 字节\n" % (args.files, args.size))
    results: list = []
    run_sqlite(root, args.files, args.size, results)
    if pgdb.available():
        try:
            run_postgres(root, args.files, args.size, results, args.dsn)
        except Exception as exc:  # pragma: no cover - 没有 PG 时只跑 SQLite
            print("Postgres 跳过：%s" % exc)
    else:
        print("Postgres 跳过：没有安装 psycopg")
    for name, samples, total in results:
        report(name, samples, total)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
