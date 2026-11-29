#!/usr/bin/env python3
"""压测：起一个真服务，跑并发上传 / 下载 / 检索，统计吞吐与延迟。

用法：
    python tools/load_test.py --clients 8 --ops 40
"""

from __future__ import annotations

import argparse
import concurrent.futures as futures
import json
import os
import shutil
import statistics
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from nest import auth, client as client_mod, config as config_mod, db  # noqa: E402
from nest.api import serve_in_thread  # noqa: E402


def percentile(values, ratio):
    ordered = sorted(values)
    if not ordered:
        return 0.0
    return ordered[min(len(ordered) - 1, int(round(ratio * (len(ordered) - 1))))]


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--clients", type=int, default=8)
    parser.add_argument("--ops", type=int, default=40, help="每个客户端做多少次操作")
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--max-p95", type=float, default=0.0,
                        help="任一类操作的 p95 超过这个毫秒数就退出 1（CI 门槛）")
    parser.add_argument("--max-errors", type=int, default=0)
    args = parser.parse_args()

    home = Path(tempfile.mkdtemp(prefix="nest-load-"))
    try:
        cfg = config_mod.Config(home=home).ensure()
        cfg.port = 0
        conn = db.open_db(home)
        auth.create_user(conn, "bench", "bench-pass-123")
        conn.close()

        httpd, thread = serve_in_thread(cfg)
        base = "http://127.0.0.1:%d" % httpd.server_address[1]
        try:
            token = client_mod.NestClient(base).login("bench", "bench-pass-123")["token"]
            payload = ("备份 恢复 同步 检索 分享 " * 60).encode("utf-8")

            latencies = {"upload": [], "download": [], "search": []}
            errors = [0]

            def worker(index: int):
                api = client_mod.NestClient(base, token=token)
                for step in range(args.ops):
                    remote = "load/client-%02d/%03d.md" % (index, step)
                    for kind, action in (
                        ("upload", lambda: api.upload(remote, payload)),
                        ("download", lambda: api.download(remote)),
                        ("search", lambda: api.search("备份 检索", limit=5)),
                    ):
                        started = time.perf_counter()
                        try:
                            action()
                        except Exception:  # noqa: BLE001 - 压测只关心失败计数
                            errors[0] += 1
                        latencies[kind].append((time.perf_counter() - started) * 1000)

            started = time.perf_counter()
            with futures.ThreadPoolExecutor(max_workers=args.clients) as pool:
                list(pool.map(worker, range(args.clients)))
            elapsed = time.perf_counter() - started
        finally:
            httpd.shutdown()
            httpd.server_close()

        total_ops = sum(len(values) for values in latencies.values())
        report = {
            "clients": args.clients,
            "ops": total_ops,
            "elapsed_s": round(elapsed, 2),
            "rps": round(total_ops / elapsed, 1),
            "errors": errors[0],
            "latency_ms": {
                kind: {
                    "p50": round(statistics.median(values), 1),
                    "p95": round(percentile(values, 0.95), 1),
                }
                for kind, values in latencies.items()
            },
        }
        failed = False
        if report["errors"] > args.max_errors:
            print("失败 %d 次 > 允许 %d" % (report["errors"], args.max_errors), file=sys.stderr)
            failed = True
        if args.max_p95:
            for kind, row in report["latency_ms"].items():
                if row["p95"] > args.max_p95:
                    print("%s p95 %.1f ms > 门槛 %.1f ms" % (kind, row["p95"], args.max_p95),
                          file=sys.stderr)
                    failed = True
        if args.json:
            print(json.dumps(report, ensure_ascii=False, indent=2))
        else:
            print("并发 %d · 操作 %d · 用时 %.2fs · %.1f req/s · 失败 %d"
                  % (report["clients"], report["ops"], report["elapsed_s"],
                     report["rps"], report["errors"]))
            for kind in ("upload", "download", "search"):
                row = report["latency_ms"][kind]
                print("%-9s p50 %6.1f ms   p95 %6.1f ms" % (kind, row["p50"], row["p95"]))
        return 1 if failed else 0
    finally:
        shutil.rmtree(home, ignore_errors=True)


if __name__ == "__main__":
    raise SystemExit(main())
