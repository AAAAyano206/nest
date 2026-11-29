"""迁移回滚演练。

场景：一个跑在 schema v1 的旧库，升级到最新 schema 之后发现问题，
用升级前的备份回滚，确认「数据不变、版本退回 v1、再升级仍能成功」。

    python tools/migrate_rollback.py            # 人读
    python tools/migrate_rollback.py --json     # CI 用

退出码 0 = 全部检查通过；1 = 有检查失败。
"""

from __future__ import annotations

import argparse
import json
import shutil
import sys
import tempfile
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from nest import auth, db, storage  # noqa: E402


def build_v1(home: Path) -> None:
    """手工建一个只跑到 v1 的库（模拟历史版本留下的数据）。"""

    home.mkdir(parents=True, exist_ok=True)
    conn = db.connect(home / "nest.db")
    try:
        db.current_version(conn)  # 确保 meta 表存在
        with conn:
            for statement in db.MIGRATIONS[0][1]:
                conn.execute(statement)
            conn.execute(
                "INSERT INTO meta (key, value) VALUES ('schema_version', ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                ("1",),
            )
    finally:
        conn.close()


def seed(home: Path) -> dict:
    """用 v1 时代的写入方式造数据（那时还没有 changes 表）。"""

    conn = db.connect(home / "nest.db")
    try:
        auth.create_user(conn, "alice", "pw-123456")
        user = auth.find_user(conn, "alice")
        blob = b"legacy v1"
        sha = storage.sha256_bytes(blob)
        (home / "blobs").mkdir(parents=True, exist_ok=True)
        (home / "blobs" / sha).write_bytes(blob)
        now = db.now()
        with conn:
            conn.execute("INSERT INTO blobs (sha, size, created_at) VALUES (?, ?, ?)", (sha, len(blob), now))
            conn.execute(
                "INSERT INTO files (user_id, path, created_at, updated_at) VALUES (?, ?, ?, ?)",
                (user["id"], "docs/legacy.md", now, now),
            )
            file_id = conn.execute("SELECT id FROM files WHERE user_id = ? AND path = ?", (user["id"], "docs/legacy.md")).fetchone()["id"]
            for note in ("v1 第一版", "v1 第二版"):
                version_id = uuid.uuid4().hex
                conn.execute(
                    "INSERT INTO versions (id, file_id, sha, size, note, created_at) VALUES (?, ?, ?, ?, ?, ?)",
                    (version_id, file_id, sha, len(blob), note, now),
                )
                conn.execute("UPDATE files SET current_version = ?, updated_at = ? WHERE id = ?", (version_id, now, file_id))
        return {"user": user["username"], "path": "docs/legacy.md"}
    finally:
        conn.close()


def read_state(home: Path) -> dict:
    conn = db.connect(home / "nest.db")
    try:
        version = db.current_version(conn)
        user = auth.find_user(conn, "alice")
        files = storage.list_files(conn, user["id"]) if user else []
        versions = storage.history(conn, user["id"], "docs/legacy.md") if user else []
        return {
            "schema": version,
            "users": 1 if user else 0,
            "files": [row["path"] for row in files],
            "versions": len(versions),
        }
    finally:
        conn.close()


def run(json_out: bool = False) -> int:
    checks = []

    def check(name: str, ok: bool, detail="") -> None:
        checks.append({"check": name, "ok": bool(ok), "detail": detail})

    with tempfile.TemporaryDirectory(prefix="nest-migrate-") as tmp:
        home = Path(tmp) / "home"
        build_v1(home)
        seed(home)
        before = read_state(home)

        backup_dir = Path(tmp) / "backup"
        backup_dir.mkdir()
        shutil.copy2(home / "nest.db", backup_dir / "nest.db")
        shutil.copytree(home / "blobs", backup_dir / "blobs")

        # 升级
        conn = db.open_db(home)
        try:
            upgraded = db.current_version(conn)
        finally:
            conn.close()
        after_upgrade = read_state(home)
        check("从 v1 升级到最新", upgraded == db.SCHEMA_VERSION, "schema=%s" % upgraded)
        check("升级后数据还在", after_upgrade["files"] == before["files"] and after_upgrade["versions"] == before["versions"], "%s" % after_upgrade)

        # 回滚：用备份覆盖
        shutil.copy2(backup_dir / "nest.db", home / "nest.db")
        shutil.rmtree(home / "blobs")
        shutil.copytree(backup_dir / "blobs", home / "blobs")
        rolled = read_state(home)
        check("回滚后 schema 回到 v1", rolled["schema"] == 1, "schema=%s" % rolled["schema"])
        check("回滚后数据与备份一致", rolled["files"] == before["files"] and rolled["versions"] == before["versions"], "%s" % rolled)

        # 回滚之后还能再升级（说明迁移是幂等的、可重放的）
        conn = db.open_db(home)
        try:
            again = db.current_version(conn)
        finally:
            conn.close()
        check("回滚后可再次升级", again == db.SCHEMA_VERSION, "schema=%s" % again)

    passed = all(item["ok"] for item in checks)
    if json_out:
        print(json.dumps({"ok": passed, "checks": checks}, ensure_ascii=False, indent=2))
    else:
        for item in checks:
            print(("✓ " if item["ok"] else "✗ ") + item["check"] + ("（%s）" % item["detail"] if item["detail"] else ""))
        print("结果：%s" % ("通过" if passed else "失败"))
    return 0 if passed else 1


def main() -> int:
    parser = argparse.ArgumentParser(description="schema 迁移回滚演练")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args()
    return run(json_out=args.json)


if __name__ == "__main__":
    raise SystemExit(main())
