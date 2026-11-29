#!/usr/bin/env python3
"""检索基准：造一批文档，量入库与三种检索模式的延迟。

用法：
    python tools/bench_search.py --docs 200 --queries 30
"""

from __future__ import annotations

import argparse
import json
import random
import shutil
import statistics
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from nest import auth, db, search, storage  # noqa: E402

WORDS = (
    "备份 恢复 快照 增量 去重 冲突 同步 设备 索引 向量 词法 检索 搜索 任务 队列 重试 失败 "
    "权限 用户 会话 令牌 存储 版本 文件 目录 上传 下载 分享 链接 过期 指标 日志 监控 压测 部署 "
    "sqlite wal bm25 fts5 cosine vector chunk blob dedupe sync conflict snapshot restore backup "
    "index query search worker queue retry failure token session storage version upload download share"
).split()


def make_text(index: int, rng: random.Random, words: int = 260) -> str:
    lines = []
    for line in range(12):
        line_words = [rng.choice(WORDS) for _ in range(words // 12)]
        lines.append("第 %d 篇 · 第 %d 行：" % (index, line) + " ".join(line_words))
    return "\n".join(lines)


def percentile(values, ratio):
    ordered = sorted(values)
    if not ordered:
        return 0.0
    position = min(len(ordered) - 1, int(round(ratio * (len(ordered) - 1))))
    return ordered[position]


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--docs", type=int, default=200)
    parser.add_argument("--queries", type=int, default=30)
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args()

    rng = random.Random(7)
    home = Path(tempfile.mkdtemp(prefix="nest-bench-"))
    try:
        config = type("Config", (), {"home": home})()
        conn = db.open_db(home)
        user = auth.create_user(conn, "bench", "bench-pass-123")
        blobs = home / "blobs"
        blobs.mkdir(parents=True, exist_ok=True)

        ingest_times = []
        for index in range(args.docs):
            body = make_text(index, rng).encode("utf-8")
            started = time.perf_counter()
            storage.put_file(conn, blobs, user["id"], "bench/doc-%04d.md" % index, body)
            ingest_times.append((time.perf_counter() - started) * 1000)

        queries = []
        for _ in range(args.queries):
            words = [rng.choice(WORDS) for _ in range(rng.randint(1, 3))]
            queries.append(" ".join(words))

        timings = {"hybrid": [], "fts": [], "vector": []}
        hits = {"hybrid": 0, "fts": 0, "vector": 0}
        for mode in timings:
            for query in queries:
                started = time.perf_counter()
                rows = search.search(conn, user["id"], query, limit=10, mode=mode)
                timings[mode].append((time.perf_counter() - started) * 1000)
                hits[mode] += len(rows)

        stats = search.stats(conn, user["id"])
        report = {
            "documents": args.docs,
            "chars": stats["bytes"],
            "index_mode": stats["mode"],
            "vectors": stats["vectors"],
            "queries": args.queries,
            "ingest_ms": {
                "p50": round(statistics.median(ingest_times), 2),
                "p95": round(percentile(ingest_times, 0.95), 2),
                "total_s": round(sum(ingest_times) / 1000.0, 2),
            },
            "search_ms": {
                mode: {
                    "p50": round(statistics.median(values), 2),
                    "p95": round(percentile(values, 0.95), 2),
                    "avg_hits": round(hits[mode] / max(1, len(values)), 1),
                }
                for mode, values in timings.items()
            },
        }
        if args.json:
            print(json.dumps(report, ensure_ascii=False, indent=2))
        else:
            print("文档 %d 篇 · %.1f KB · 索引 %s · 向量 %d"
                  % (report["documents"], report["chars"] / 1024.0,
                     report["index_mode"], report["vectors"]))
            print("入库  p50 %.1f ms  p95 %.1f ms  合计 %.1f s"
                  % (ingest_times and report["ingest_ms"]["p50"],
                     report["ingest_ms"]["p95"], report["ingest_ms"]["total_s"]))
            for mode in ("hybrid", "fts", "vector"):
                row = report["search_ms"][mode]
                print("%-7s p50 %5.1f ms  p95 %5.1f ms  平均命中 %.1f"
                      % (mode, row["p50"], row["p95"], row["avg_hits"]))
        return 0
    finally:
        shutil.rmtree(home, ignore_errors=True)


if __name__ == "__main__":
    raise SystemExit(main())
