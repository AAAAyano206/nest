"""目录 <-> nest 的增量同步。

同步状态存在本地 `.nest/sync.json`：上次看到的最新的变更序号，以及每个
路径最后同步到的版本。冲突的策略是「不覆盖」：本地改过、远端也改过时，
把本地文件改名成 `<名字>.conflict-<主机>-<时间>` 留一份，然后拉远端版本。
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
import socket
from pathlib import Path

from . import circuit
from .client import ClientError, NestClient

BREAKERS = {}


def breaker_for(client) -> circuit.CircuitBreaker:
    """同一个远端（base_url）共用一个熔断器。"""

    key = getattr(client, "base_url", "remote")
    if key not in BREAKERS:
        BREAKERS[key] = circuit.CircuitBreaker("remote:" + str(key), threshold=5, reset_timeout=15.0)
    return BREAKERS[key]

STATE_NAME = "sync.json"
SKIP_DIRS = {".git", ".nest", "node_modules", "__pycache__", ".venv", ".pytest_cache"}


class SyncError(RuntimeError):
    pass


def hash_file(path: Path, chunk: int = 1 << 20) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        while True:
            block = handle.read(chunk)
            if not block:
                break
            digest.update(block)
    return digest.hexdigest()


def scan(root: Path) -> dict:
    root = Path(root).resolve()
    if not root.is_dir():
        raise SyncError("不是目录：%s" % root)
    found = {}
    for current, dirs, files in os.walk(str(root)):
        dirs[:] = sorted(d for d in dirs if d not in SKIP_DIRS and not d.startswith("."))
        for name in sorted(files):
            if name.startswith("."):
                continue
            path = Path(current) / name
            if path.is_symlink() or not path.is_file():
                continue
            rel = str(path.relative_to(root)).replace(os.sep, "/")
            stat = path.stat()
            found[rel] = {"sha": hash_file(path), "size": stat.st_size, "mtime": int(stat.st_mtime)}
    return found


def load_state(path: Path) -> dict:
    path = Path(path)
    if not path.exists():
        return {"version": 1, "seq": 0, "files": {}}
    try:
        state = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise SyncError("同步状态读不出来：%s" % exc)
    state.setdefault("seq", 0)
    state.setdefault("files", {})
    return state


def save_state(path: Path, state: dict) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=1, sort_keys=True), encoding="utf-8")
    os.replace(str(tmp), str(path))


def conflict_name(relative: str, host: str = "") -> str:
    base, ext = os.path.splitext(relative)
    stamp = dt.datetime.now().strftime("%Y%m%d-%H%M%S")
    host = host or socket.gethostname().split(".")[0]
    return "%s.conflict-%s-%s%s" % (base, host, stamp, ext)


def _fetch_remote_changes(client: NestClient, since: int) -> tuple:
    changes, latest, cursor = [], since, since
    while True:
        payload = breaker_for(client).call(client.changes, since=cursor, limit=1000)
        batch = payload.get("changes") or []
        changes.extend(batch)
        latest = max(latest, int(payload.get("latest") or 0))
        if len(batch) < 1000:
            break
        cursor = int(batch[-1]["seq"])
    return changes, latest


def plan(local: dict, changes: list, state: dict) -> dict:
    """算出这次要做什么，不碰磁盘（dry-run 也走这里）。"""

    remote = {}
    for change in changes:
        remote[change["path"]] = change
    tracked = state.get("files") or {}

    plan = {"upload": [], "download": [], "delete_local": [], "delete_remote": [], "conflicts": []}

    for path, change in remote.items():
        if change["op"] == "delete":
            if path in local:
                if local[path]["sha"] == (tracked.get(path) or {}).get("sha"):
                    plan["delete_local"].append(path)
                else:
                    plan["conflicts"].append({"path": path, "reason": "remote-deleted"})
            continue
        if path not in local:
            plan["download"].append({"path": path, "change": change})
            continue
        if local[path]["sha"] == change["sha"]:
            continue
        previous = (tracked.get(path) or {}).get("sha")
        if previous == local[path]["sha"]:
            plan["download"].append({"path": path, "change": change})
        else:
            plan["download"].append({"path": path, "change": change})
            plan["conflicts"].append({"path": path, "reason": "both-changed"})

    for path, entry in local.items():
        if path in remote:
            continue
        if entry["sha"] != (tracked.get(path) or {}).get("sha"):
            plan["upload"].append({"path": path, "sha": entry["sha"], "size": entry["size"]})

    return plan


def sync(
    client: NestClient,
    root,
    state_path,
    dry_run: bool = False,
    delete: bool = False,
    host: str = "",
) -> dict:
    root = Path(root).resolve()
    state_path = Path(state_path)
    state = load_state(state_path)
    local = scan(root)
    changes, latest = _fetch_remote_changes(client, int(state.get("seq") or 0))
    plan_ = plan(local, changes, state)

    if delete:
        for path in (state.get("files") or {}):
            if path not in local and path not in {c["path"] for c in changes}:
                plan_["delete_remote"].append(path)

    stats = {
        "uploaded": 0,
        "downloaded": 0,
        "conflicts": len(plan_["conflicts"]),
        "deleted": 0,
        "deleted_remote": 0,
        "dry_run": bool(dry_run),
        "seq": latest,
    }
    if dry_run:
        stats["plan"] = plan_
        return stats

    tracked = state.setdefault("files", {})

    # 1) 冲突：先给本地文件改名留底
    for conflict in plan_["conflicts"]:
        path = conflict["path"]
        target = root / path
        if target.exists():
            backup = root / conflict_name(path, host)
            backup.parent.mkdir(parents=True, exist_ok=True)
            os.replace(str(target), str(backup))
            conflict["backup"] = str(backup.relative_to(root))

    # 2) 拉远端：blob -> 文件 -> 状态
    for item in plan_["download"]:
        path, change = item["path"], item["change"]
        if change["op"] == "delete":
            continue
        try:
            data = breaker_for(client).call(client.get_blob, change["sha"])
        except ClientError as exc:
            raise SyncError("取 %s 的内容失败：%s" % (path, exc))
        target = root / path
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = target.with_name(target.name + ".nest-tmp")
        tmp.write_bytes(data)
        os.replace(str(tmp), str(target))
        tracked[path] = {"version": change.get("version_id"), "sha": change["sha"], "size": change["size"]}
        stats["downloaded"] += 1

    # 3) 推本地：只传缺的 blob，再建版本
    if plan_["upload"]:
        shas = [item["sha"] for item in plan_["upload"]]
        missing = set(breaker_for(client).call(client.check_blobs, shas))
        for item in plan_["upload"]:
            target = root / item["path"]
            if item["sha"] in missing:
                breaker_for(client).call(client.put_blob, target.read_bytes())
            result = breaker_for(client).call(client.commit, item["path"], item["sha"], note="nest sync")
            tracked[item["path"]] = {
                "version": result.get("version"),
                "sha": result.get("sha", item["sha"]),
                "size": result.get("size", item["size"]),
            }
            stats["uploaded"] += 1

    # 4) 远端删除（本地也删）
    for path in plan_["delete_local"]:
        target = root / path
        if target.exists():
            target.unlink()
            stats["deleted"] += 1
        tracked.pop(path, None)

    # 5) 本地删除（远端也删，--delete 才做）
    for path in plan_["delete_remote"]:
        try:
            breaker_for(client).call(client.delete, path)
            stats["deleted_remote"] += 1
            tracked.pop(path, None)
        except ClientError:
            pass

    # 自己刚写的变更也要跨过，不然下次同步会把它们当成远端更新再拉一遍
    final = breaker_for(client).call(client.changes, since=latest, limit=1)
    latest = max(latest, int(final.get("latest") or 0))
    state["seq"] = latest
    save_state(state_path, state)
    stats["seq"] = latest
    return stats
