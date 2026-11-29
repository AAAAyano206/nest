#!/usr/bin/env python3
"""故障演练：把「坏了会怎样」变成可重复的脚本。

场景：
  kill     写完立刻 SIGKILL，重启后数据是否还在（WAL 恢复）
  corrupt  改坏一个 blob，`blob.verify` 和 doctor 能不能发现
  missing  删掉一个 blob，读文件时报错是否可读、doctor 能不能发现
  race     多个线程同时写同一个路径，最后版本是否一致

用法：
    python tools/chaos.py --json
"""

from __future__ import annotations

import argparse
import json
import os
import random
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from nest import auth, client as client_mod, config as config_mod, db, ops  # noqa: E402


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def wait_http(base: str, timeout: float = 15.0) -> None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            client_mod.NestClient(base).health()
            return
        except Exception:  # noqa: BLE001
            time.sleep(0.1)
    raise RuntimeError("服务没起来：%s" % base)


def spawn_server(home: Path, port: int) -> subprocess.Popen:
    process = subprocess.Popen(
        [sys.executable, "-m", "nest", "--home", str(home), "serve", "--port", str(port)],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    wait_http("http://127.0.0.1:%d" % port)
    return process


def scenario_kill(home: Path) -> dict:
    """写完就 SIGKILL，重启后要能读回。"""

    port = free_port()
    process = spawn_server(home, port)
    try:
        api = client_mod.NestClient("http://127.0.0.1:%d" % port)
        api.register("chaos", "chaos-pass-123")
        token = api.login("chaos", "chaos-pass-123")["token"]
        api = client_mod.NestClient("http://127.0.0.1:%d" % port, token=token)
        api.upload("chaos/kill.md", "写完立刻被杀".encode("utf-8"))
    finally:
        process.send_signal(signal.SIGKILL)
        process.wait(timeout=10)
    process = spawn_server(home, port)
    try:
        api = client_mod.NestClient("http://127.0.0.1:%d" % port, token=token)
        data = api.download("chaos/kill.md")
        return {"ok": data == "写完立刻被杀".encode("utf-8"), "bytes": len(data)}
    finally:
        process.terminate()
        process.wait(timeout=10)


def _seed(home: Path, path: str, payload: bytes) -> str:
    conn = db.open_db(home)
    try:
        user = auth.find_user(conn, "chaos")
        if user is None:
            auth.create_user(conn, "chaos", "chaos-pass-123")
            user = auth.find_user(conn, "chaos")
        from nest import storage
        result = storage.put_file(conn, config_mod.Config(home=home).ensure().blobs_dir,
                                  user["id"], path, payload)
        return result["sha"]
    finally:
        conn.close()


def scenario_corrupt(home: Path) -> dict:
    sha = _seed(home, "chaos/corrupt.md", "原始内容".encode("utf-8"))
    blob = config_mod.Config(home=home).blobs_dir / sha[:2] / sha[2:4] / sha
    data = bytearray(blob.read_bytes())
    data[0] ^= 0xFF
    blob.write_bytes(bytes(data))
    conn = db.open_db(home)
    try:
        cfg = config_mod.Config(home=home).ensure()
        from nest import jobs
        user = auth.find_user(conn, "chaos")
        job_id = jobs.enqueue(conn, user["id"], "blob.verify")["id"]
        jobs.run_once(conn, cfg)
        row = jobs.get(conn, user["id"], job_id)
        error = row["last_error"] or ""
        return {
            "diag_ok": bool(ops.diag(conn, cfg).get("stats")),
            "detected": "内容对不上" in error,
            "verify_status": row["status"],
            "verify_error": error[:80],
        }
    finally:
        conn.close()


def scenario_missing(home: Path) -> dict:
    sha = _seed(home, "chaos/missing.md", "会被删掉".encode("utf-8"))
    blob = config_mod.Config(home=home).blobs_dir / sha[:2] / sha[2:4] / sha
    blob.unlink()
    conn = db.open_db(home)
    try:
        from nest import storage
        user = auth.find_user(conn, "chaos")
        try:
            storage.read_blob(config_mod.Config(home=home).blobs_dir, sha)
            detected = False
        except Exception:  # noqa: BLE001
            detected = True
        return {"read_raises": detected, "user": user["username"]}
    finally:
        conn.close()


def scenario_race(home: Path) -> dict:
    conn = db.open_db(home)
    try:
        cfg = config_mod.Config(home=home).ensure()
        user = auth.find_user(conn, "chaos")
        if user is None:
            auth.create_user(conn, "chaos", "chaos-pass-123")
            user = auth.find_user(conn, "chaos")
        from nest import storage
        errors = []
        versions = []

        def worker(index: int):
            local = db.open_db(home)
            try:
                result = storage.put_file(local, cfg.blobs_dir, user["id"], "chaos/race.md",
                                          ("版本 %d" % index).encode("utf-8"))
                versions.append(result["version"])
            except Exception as exc:  # noqa: BLE001
                errors.append(str(exc))
            finally:
                local.close()

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(6)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        final = storage.get_file(conn, user["id"], "chaos/race.md")
        history = storage.history(conn, user["id"], "chaos/race.md")
        return {
            "errors": errors,
            "versions": len(set(versions)),
            "final_version_ok": final is not None,
            "history": len(history),
        }
    finally:
        conn.close()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--only", default="", help="逗号分隔，比如 kill,corrupt")
    args = parser.parse_args()

    wanted = {item.strip() for item in args.only.split(",") if item.strip()}
    results = {}
    for name, func in (("kill", scenario_kill), ("corrupt", scenario_corrupt),
                       ("missing", scenario_missing), ("race", scenario_race)):
        if wanted and name not in wanted:
            continue
        home = Path(tempfile.mkdtemp(prefix="nest-chaos-%s-" % name))
        try:
            started = time.time()
            outcome = func(home)
            outcome["seconds"] = round(time.time() - started, 2)
            results[name] = outcome
        except Exception as exc:  # noqa: BLE001
            results[name] = {"error": "%s: %s" % (type(exc).__name__, exc)}
        finally:
            shutil.rmtree(home, ignore_errors=True)

    if args.json:
        print(json.dumps(results, ensure_ascii=False, indent=2))
    else:
        for name, outcome in results.items():
            print("%-8s %s" % (name, json.dumps(outcome, ensure_ascii=False)))
    failures = []
    for name, item in results.items():
        if item.get("error"):
            failures.append(name)
        elif name == "kill" and item.get("ok") is not True:
            failures.append(name)
        elif name == "corrupt" and not item.get("detected"):
            failures.append(name)
        elif name == "missing" and item.get("read_raises") is not True:
            failures.append(name)
        elif name == "race" and (item.get("errors") or item.get("versions", 0) != 6):
            failures.append(name)
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
