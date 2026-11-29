"""命令行入口：nest <command>。"""

from __future__ import annotations

import argparse
import getpass
import json
import os
import sys
import urllib.error
import urllib.request
from pathlib import Path

from . import __version__, auth, db, storage
from .api import App, serve
from .client import DEFAULT_URL, ClientError, NestClient
from .config import ConfigError, load_config
from .sync import SyncError, sync as run_sync


class CliError(RuntimeError):
    pass


def human_size(size: int) -> str:
    value = float(size)
    for unit in ("B", "KB", "MB", "GB"):
        if value < 1024 or unit == "GB":
            if unit == "B":
                return "%d B" % int(value)
            return "%.1f %s" % (value, unit)
        value /= 1024
    return "%.1f GB" % value


def _config(args):
    return load_config(getattr(args, "home", "") or "")


def _token(args) -> str:
    if getattr(args, "token", ""):
        return args.token
    env = os.environ.get("NEST_TOKEN")
    if env:
        return env
    path = _config(args).token_path
    if path.exists():
        return path.read_text(encoding="utf-8").strip()
    return ""


def _local_config(args):
    from .config import load_config

    return load_config(getattr(args, "home", "") or "").ensure()


def _tenant(args) -> str:
    return getattr(args, "tenant", "") or ""


def _client(args) -> NestClient:
    token = _token(args)
    if not token:
        raise CliError("还没有 token，先 `nest login 用户名`，或者设 NEST_TOKEN")
    return NestClient(getattr(args, "url", "") or DEFAULT_URL, token=token, tenant=_tenant(args))


def cmd_tenant(args) -> int:
    client = _client(args)
    action = getattr(args, "tenant_command", "") or "list"
    tenant = _tenant(args)
    if action == "list":
        data = client.tenants(tenant=tenant)
        if args.json:
            _print(data, True)
        else:
            for item in data["tenants"]:
                mark = "*" if item["slug"] == data.get("current") else " "
                print("%s %-20s %-8s %s" % (mark, item["slug"], item["role"], item["name"]))
        return 0
    if action == "create":
        data = client.create_tenant(args.slug, args.name)
        print("租户 %s 建好了（你是 owner）" % data["slug"])
        return 0
    if action == "members":
        data = client.members(args.slug)
        if args.json:
            _print(data, True)
        else:
            for item in data["members"]:
                print("%-20s %-8s %s" % (item["username"], item["role"], item["created_at"]))
        return 0
    if action == "add":
        data = client.add_member(args.slug, args.username, args.role)
        print("已把 %s 加进 %s（%s）" % (args.username, args.slug, args.role))
        return 0
    if action == "role":
        client.set_member_role(args.slug, args.username, args.role)
        print("%s 在 %s 里的角色改成 %s" % (args.username, args.slug, args.role))
        return 0
    if action == "remove":
        client.remove_member(args.slug, args.username)
        print("已把 %s 移出 %s" % (args.username, args.slug))
        return 0
    if action == "acl":
        if args.list:
            data = client.acl(args.path, tenant=args.slug or tenant)
            if args.json:
                _print(data, True)
            else:
                for item in data["acl"]:
                    print("%-24s %-8s %s" % (item["path"], item["role"], item["username"]))
            return 0
        if args.clear:
            client.clear_acl(args.path, args.clear, tenant=args.slug or tenant)
            print("已清掉 %s 在 %s 上的 ACL" % (args.clear, args.path))
            return 0
        if not args.username:
            raise CliError("要给 --user 或 --clear")
        client.set_acl(args.path, args.username, args.role, tenant=args.slug or tenant)
        print("已授权 %s 在 %s 上可以 %s" % (args.username, args.path, args.role))
        return 0
    raise CliError("未知的 tenant 子命令")


def cmd_audit(args) -> int:
    client = _client(args)
    data = client.audit(
        tenant=_tenant(args), limit=args.limit, action=args.action, target=args.target
    )
    if args.json:
        _print(data, True)
        return 0
    for entry in data["entries"]:
        print(
            "%s  %-18s %-10s %s %s"
            % (
                entry["created_at"],
                entry["action"],
                entry["username"] or "-",
                entry["target"],
                entry["detail"],
            )
        )
    print("— 共 %d 条（本站合计）" % data["stats"]["total"])
    return 0


def _password(args, prompt: str = "口令：") -> str:
    value = getattr(args, "password", "") or os.environ.get("NEST_PASSWORD", "")
    if value:
        return value
    return getpass.getpass(prompt)


def _print(value, as_json: bool) -> None:
    if as_json:
        print(json.dumps(value, ensure_ascii=False, indent=2))
    else:
        print(value)


# ---------------- 命令 ----------------
def cmd_init(args) -> int:
    config = _config(args).ensure()
    conn = db.open_db(config.home)
    version = db.current_version(conn)
    conn.close()
    print("nest 初始化完成：%s" % config.home)
    print("  数据库：%s（schema v%d）" % (config.db_path, version))
    print("  blobs ：%s" % config.blobs_dir)
    print("下一步：nest serve")
    return 0


def cmd_grpc(args) -> int:
    from . import grpcd

    config = _config(args).ensure()
    conn = db.open_db(config.home)
    conn.close()
    server = grpcd.serve(config, port=args.port)
    print("数据目录：%s" % config.home)
    try:
        server.wait_for_termination()
    except KeyboardInterrupt:
        server.stop(0)
    return 0


def cmd_serve(args) -> int:
    config = _config(args).ensure()
    config.host = args.host
    config.port = args.port
    conn = db.open_db(config.home)
    conn.close()
    app = App(config)
    server = serve(config)
    print("nest 已启动：http://%s:%d  （Ctrl-C 退出）" % (config.host, config.port))
    print("数据目录：%s" % config.home)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n再见喵")
    finally:
        server.server_close()
    return 0


def cmd_user_add(args) -> int:
    config = _config(args).ensure()
    conn = db.open_db(config.home)
    try:
        password = _password(args, "给 %s 设个口令：" % args.username)
        role = "admin" if auth.user_count(conn) == 0 else "member"
        user = auth.create_user(
            conn, args.username, password, display_name=args.display_name, role=role
        )
        print("用户 %s（id=%d，角色 %s）建好了" % (user["username"], user["id"], user["role"]))
    finally:
        conn.close()
    return 0


def cmd_token_create(args) -> int:
    config = _config(args).ensure()
    conn = db.open_db(config.home)
    try:
        user = auth.find_user(conn, args.username)
        if user is None:
            raise CliError("没有这个用户：%s" % args.username)
        token, expires = auth.create_session(conn, user["id"], ttl_days=args.days)
        if args.json:
            print(json.dumps({"token": token, "expires_at": expires}, ensure_ascii=False))
        else:
            print(token)
            print("（%s 过期，只显示这一次，别弄丢）" % expires, file=sys.stderr)
    finally:
        conn.close()
    return 0


def cmd_login(args) -> int:
    config = _config(args).ensure()
    client = NestClient(args.url or DEFAULT_URL)
    password = _password(args, "口令：")
    result = client.login(args.username, password)
    config.token_path.write_text(result["token"], encoding="utf-8")
    os.chmod(config.token_path, 0o600)
    print("已登录为 %s，token 存在 %s" % (args.username, config.token_path))
    return 0


def cmd_logout(args) -> int:
    config = _config(args).ensure()
    token = _token(args)
    if token:
        try:
            NestClient(args.url or DEFAULT_URL, token=token).request("POST", "/api/v1/auth/logout")
        except ClientError:
            pass
    if config.token_path.exists():
        config.token_path.unlink()
    print("已登出")
    return 0


def cmd_upload(args) -> int:
    data = sys.stdin.buffer.read() if args.path == "-" else open(args.path, "rb").read()
    remote = args.remote or os.path.basename(args.path) or "upload.bin"
    result = _client(args).upload(remote, data, note=args.note)
    _print(
        "上传 %s（%s，版本 %s）" % (result["path"], human_size(result["size"]), result["version"][:10])
        if not args.json
        else result,
        args.json,
    )
    return 0


def cmd_ls(args) -> int:
    files = _client(args).list_files()
    if args.json:
        print(json.dumps(files, ensure_ascii=False, indent=2))
        return 0
    if not files:
        print("（空空如也）")
        return 0
    for row in files:
        print(
            "%10s  %s  %s  %s"
            % (human_size(int(row.get("size") or 0)), row["path"], row.get("sha", "")[:8], row["updated_at"])
        )
    print("%d 个文件" % len(files))
    return 0


def cmd_search(args) -> int:
    payload = _client(args).search(
        args.query, args.limit, mode=args.mode, path=args.path, ext=args.ext, since=args.since
    )
    results = payload.get("results") or []
    if args.json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return 0
    if not results:
        print("没有搜到「%s」" % args.query)
        return 0
    for row in results:
        print(row["path"])
        print("    %s" % row["snippet"])
    print("共 %d 个结果" % len(results))
    return 0


def cmd_share(args) -> int:
    payload = _client(args).share(args.path, args.ttl, args.one_time)
    if args.json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return 0
    base = args.url.rstrip("/")
    print("分享链接：%s%s" % (base, payload["url"]))
    print("过期时间：%s%s" % (payload["expires_at"], "（一次性）" if payload["one_time"] else ""))
    return 0


def cmd_shares(args) -> int:
    payload = _client(args).shares()
    rows = payload.get("shares") or []
    if args.json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return 0
    if not rows:
        print("还没有分享链接")
        return 0
    for row in rows:
        print("%s  %s  %s  %d 次" % (
            row["token"][:12], row["path"], row["expires_at"] or "不过期", row["uses"]))
    return 0


def cmd_unshare(args) -> int:
    _client(args).unshare(args.token)
    print("已撤销 %s" % args.token)
    return 0


def cmd_get(args) -> int:
    data = _client(args).download(args.path, version=args.version)
    if args.output == "-":
        sys.stdout.buffer.write(data)
    else:
        target = args.output or os.path.basename(args.path)
        with open(target, "wb") as handle:
            handle.write(data)
        print("已保存 %s（%s）" % (target, human_size(len(data))))
    return 0


def cmd_rm(args) -> int:
    client = _client(args)
    for path in args.paths:
        client.delete(path)
        print("删掉了 %s" % path)
    return 0


def cmd_versions(args) -> int:
    rows = _client(args).versions(args.path)
    if args.json:
        print(json.dumps(rows, ensure_ascii=False, indent=2))
        return 0
    for row in rows:
        print("%s  %10s  %s" % (row["id"][:10], human_size(int(row["size"])), row["created_at"]))
    return 0


def _print_job(job: dict, as_json: bool) -> None:
    if as_json:
        print(json.dumps(job, ensure_ascii=False, indent=2))
        return
    print("任务 %s" % job["id"])
    print("  类型   %s" % job["kind"])
    print("  状态   %s（%.0f%%，第 %d/%d 次）" % (
        job["status"], job["progress"] * 100, job["attempts"], job["max_attempts"]))
    print("  创建   %s" % job["created_at"])
    if job.get("last_error"):
        print("  错误   %s" % job["last_error"])
    if job.get("result"):
        print("  结果   %s" % json.dumps(job["result"], ensure_ascii=False))


def cmd_jobs(args) -> int:
    client = _client(args)
    action = getattr(args, "jobs_action", "list") or "list"
    if action == "enqueue":
        try:
            payload = json.loads(args.payload) if args.payload else {}
        except json.JSONDecodeError:
            print("nest: --payload 要是合法 JSON", file=sys.stderr)
            return 2
        job = client.enqueue_job(args.kind, payload, delay=args.delay)
        if args.json:
            _print_job(job, True)
        else:
            print("已排队：%s %s" % (job["id"][:8], job["kind"]))
        return 0
    if action == "show":
        _print_job(client.job(args.job_id), args.json)
        return 0
    if action == "cancel":
        client.cancel_job(args.job_id)
        print("已取消 %s" % args.job_id[:8])
        return 0
    payload = client.jobs(getattr(args, "status", "") or "", getattr(args, "limit", 20) or 20)
    if action == "kinds":
        for kind in payload.get("kinds") or []:
            print(kind)
        return 0
    if args.json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return 0
    rows = payload.get("jobs") or []
    if not rows:
        print("（还没有任务）")
        return 0
    for job in rows:
        print("%s  %-14s %-9s %3.0f%%  %s" % (
            job["id"][:8], job["kind"], job["status"], job["progress"] * 100,
            job.get("last_error") or ""))
    print("共 %d 个任务" % len(rows))
    return 0


def cmd_metrics(args) -> int:
    print(_client(args).metrics(), end="")
    return 0


def cmd_diag(args) -> int:
    data = _client(args).diag()
    if args.json:
        print(json.dumps(data, ensure_ascii=False, indent=2))
        return 0
    free = data["disk"]["free"]
    print("版本     %s（schema v%s）" % (data["version"], data["schema"]))
    print("数据目录 %s" % data["home"])
    print("库大小   %s（WAL %s）" % (human_size(data["db_bytes"]), human_size(data["wal_bytes"])))
    print("blob     %d 个 / %s" % (data["stats"]["blobs"], human_size(data["blob_dir_bytes"])))
    print("文件     %d 个，版本 %d 个" % (data["stats"]["files"], data["stats"]["versions"]))
    print("索引     %d 篇（%s）" % (data["search"]["documents"], data["search"]["mode"]))
    print("任务     %s" % (data["jobs"] or "无"))
    print("磁盘剩余 %s" % human_size(free))
    if data["last_error"]:
        print("最近错误 %s %s: %s" % (data["last_error"]["id"][:8], data["last_error"]["kind"], data["last_error"]["last_error"]))
    return 0


def cmd_doctor(args) -> int:
    client = _client(args)
    problems = []
    try:
        health = client.health()
        print("✓ 服务可达：nest %s，schema v%s" % (health["version"], health["schema"]))
    except Exception as exc:  # noqa: BLE001
        print("✗ 服务连不上：%s" % exc)
        return 2
    try:
        data = client.diag()
    except Exception as exc:  # noqa: BLE001
        print("✗ 取不到诊断信息（token 对吗？）：%s" % exc)
        return 2
    free = data["disk"]["free"]
    if free < 200 * 1024 * 1024:
        problems.append("磁盘剩余不足 200MB：%s" % human_size(free))
    else:
        print("✓ 磁盘剩余 %s" % human_size(free))
    if data["stuck_jobs"]:
        problems.append("%d 个任务卡在 running 超过 15 分钟" % data["stuck_jobs"])
    else:
        print("✓ 没有卡住的任务")
    if data["last_error"]:
        print("! 最近失败的任务：%s（%s）" % (data["last_error"]["kind"], data["last_error"]["last_error"]))
    print("✓ 文件 %d，版本 %d，blob %d，索引 %d 篇" % (
        data["stats"]["files"], data["stats"]["versions"],
        data["stats"]["blobs"], data["search"]["documents"]))
    for problem in problems:
        print("✗ %s" % problem)
    return 2 if problems else 0


def cmd_backup(args) -> int:
    from . import ops

    config = _local_config(args)
    result = ops.backup(config, Path(args.target))
    print("备份好了：%s（%s，%d 个 blob）" % (
        result["path"], human_size(result["bytes"]), result["blobs"]))
    return 0


def cmd_restore(args) -> int:
    from . import ops

    config = _local_config(args)
    try:
        result = ops.restore(config, Path(args.source), force=args.force)
    except RuntimeError as exc:
        print("nest: %s" % exc, file=sys.stderr)
        return 2
    print("恢复完成：%s（schema v%s）" % (result["db"], result["schema"]))
    return 0


def cmd_stats(args) -> int:
    payload = _client(args).stats()
    if args.json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return 0
    print("文件 %d（%d 个版本）" % (payload["files"], payload["versions"]))
    print("blob %d（实际占用 %s，逻辑大小 %s，去重省下 %s）"
          % (payload["blobs"], human_size(payload["blob_bytes"]),
             human_size(payload["logical_bytes"]), human_size(payload["saved_bytes"])))
    print("用户 %d" % payload.get("users", 0))
    return 0


def cmd_sync(args) -> int:
    config = _config(args).ensure()
    client = _client(args)
    root = Path(args.directory).expanduser()
    state_path = Path(args.state).expanduser() if args.state else config.home / "sync.json"
    stats = run_sync(
        client,
        root,
        state_path,
        dry_run=args.dry_run,
        delete=args.delete,
        host=args.host,
    )
    if args.json:
        print(json.dumps(stats, ensure_ascii=False, indent=2))
        return 0
    if args.dry_run:
        plan = stats.get("plan", {})
        print("预演：%s" % root)
        for item in plan.get("upload", []):
            print("  ↑ %s（%s）" % (item["path"], human_size(item["size"])))
        for item in plan.get("download", []):
            print("  ↓ %s" % item["path"])
        for item in plan.get("delete_local", []):
            print("  ✗ %s（远端已删）" % item["path"])
        for item in plan.get("delete_remote", []):
            print("  ✗ %s（本地已删）" % item["path"])
        for item in plan.get("conflicts", []):
            print("  ! %s（%s）" % (item["path"], item["reason"]))
        print("seq: %d" % stats.get("seq", 0))
        return 0
    print("同步完成：上传 %d、下载 %d、冲突 %d、删除 %d/%d（seq %d）"
          % (stats["uploaded"], stats["downloaded"], stats["conflicts"],
             stats["deleted"], stats["deleted_remote"], stats["seq"]))
    return 0


def cmd_changes(args) -> int:
    payload = _client(args).changes(since=args.since, limit=args.limit)
    if args.json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return 0
    for row in payload["changes"]:
        mark = "↑" if row["op"] == "put" else "✗"
        print("%6d %s %s  %s  %s" % (row["seq"], mark, row["path"], row["created_at"], (row["sha"] or "")[:8]))
    print("最新 seq：%d" % payload["latest"])
    return 0


def cmd_watch(args) -> int:
    token = _token(args)
    if not token:
        raise CliError("还没有 token，先 `nest login 用户名`，或者设 NEST_TOKEN")
    url = "%s/api/v1/events?since=%d" % (args.url or DEFAULT_URL, args.since)
    request = urllib.request.Request(url, headers={"Authorization": "Bearer " + token})
    try:
        with urllib.request.urlopen(request, timeout=args.timeout) as response:
            for raw in response:
                line = raw.decode("utf-8", "replace").rstrip("\n")
                if line.startswith("data: "):
                    row = json.loads(line[6:])
                    mark = "↑" if row["op"] == "put" else "✗"
                    print("%6d %s %s  %s" % (row["seq"], mark, row["path"], row["created_at"]), flush=True)
                elif line.startswith(":") and args.verbose:
                    print("…", flush=True)
    except KeyboardInterrupt:
        return 0
    except urllib.error.HTTPError as exc:
        raise CliError("服务端拒绝了事件流（HTTP %d）" % exc.code)
    except urllib.error.URLError as exc:
        raise CliError("连不上事件流：%s" % exc.reason)
    return 0


def cmd_status(args) -> int:
    client = NestClient(args.url or DEFAULT_URL)
    health = client.health()
    print("服务端：%s（nest %s，schema v%s）" % (args.url or DEFAULT_URL, health["version"], health["schema"]))
    token = _token(args)
    if token:
        me = NestClient(args.url or DEFAULT_URL, token=token).me()
        print("当前用户：%s（%s）" % (me["username"], me["role"]))
    else:
        print("当前未登录")
    return 0


def cmd_migrate(args) -> int:
    config = _config(args).ensure()
    conn = db.open_db(config.home)
    version = db.current_version(conn)
    conn.close()
    print("数据库已在 schema v%d" % version)
    return 0


def cmd_gc(args) -> int:
    config = _config(args).ensure()
    conn = db.open_db(config.home)
    removed = storage.gc(conn, config.blobs_dir, dry_run=not args.apply)
    conn.close()
    print(("删掉 %d 个孤儿 blob" if args.apply else "会删掉 %d 个孤儿 blob（加 --apply 真删）") % len(removed))
    for sha in removed[:10]:
        print("  %s" % sha[:12])
    return 0


def cmd_passwd(args) -> int:
    config = _config(args).ensure()
    conn = db.open_db(config.home)
    try:
        old = _password(args, "原口令：")
        new = os.environ.get("NEST_NEW_PASSWORD") or getpass.getpass("新口令：")
        user = auth.login(conn, args.username, old)[0]
        auth.change_password(conn, user["id"], old, new)
        print("口令已更新")
    finally:
        conn.close()
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="nest", description="nest：个人数据中枢")
    parser.add_argument("--version", action="version", version="nest %s" % __version__)
    parser.add_argument("--home", default="", help="数据目录（默认 $NEST_HOME 或 ~/.nest）")
    parser.add_argument("--url", default="", help="服务端地址（默认 http://127.0.0.1:8780）")
    parser.add_argument("--token", default="", help="token（默认 $NEST_TOKEN 或 home/token）")
    parser.add_argument("--json", action="store_true", help="输出 JSON")

    output = argparse.ArgumentParser(add_help=False)
    output.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="输出 JSON")

    sub = parser.add_subparsers(dest="command")
    parser.add_argument("--tenant", default="", help="租户 slug（默认个人租户）")
    sub.add_parser("init", parents=[output], help="初始化数据目录").set_defaults(func=cmd_init)

    serve_parser = sub.add_parser("serve", parents=[output], help="启动 HTTP 服务")
    serve_parser.add_argument("--host", default="127.0.0.1")
    serve_parser.add_argument("--port", type=int, default=8780)
    serve_parser.set_defaults(func=cmd_serve)

    grpc_parser = sub.add_parser("grpc", parents=[output], help="启动 gRPC 服务")
    grpc_parser.add_argument("--port", type=int, default=8791)
    grpc_parser.set_defaults(func=cmd_grpc)

    user = sub.add_parser("user", parents=[output], help="用户管理")
    user_sub = user.add_subparsers(dest="user_command")
    user_add = user_sub.add_parser("add", parents=[output], help="新建用户")
    user_add.add_argument("username")
    user_add.add_argument("--password", default="")
    user_add.add_argument("--display-name", default="")
    user_add.set_defaults(func=cmd_user_add)

    token = sub.add_parser("token", parents=[output], help="token 管理")
    token_sub = token.add_subparsers(dest="token_command")
    token_create = token_sub.add_parser("create", parents=[output], help="给用户签一个 token")
    token_create.add_argument("username")
    token_create.add_argument("--days", type=int, default=auth.DEFAULT_TTL_DAYS)
    token_create.set_defaults(func=cmd_token_create)

    login = sub.add_parser("login", parents=[output], help="登录并把 token 存到本地")
    login.add_argument("username")
    login.add_argument("--password", default="")
    login.set_defaults(func=cmd_login)

    sub.add_parser("logout", parents=[output], help="登出并删除本地 token").set_defaults(func=cmd_logout)

    tenant = sub.add_parser("tenant", parents=[output], help="租户、成员与文件 ACL")
    tenant_sub = tenant.add_subparsers(dest="tenant_command")
    tenant_sub.add_parser("list", parents=[output], help="列出我所在的租户").set_defaults(func=cmd_tenant)
    tenant_create = tenant_sub.add_parser("create", parents=[output], help="新建租户")
    tenant_create.add_argument("slug")
    tenant_create.add_argument("--name", default="")
    tenant_create.set_defaults(func=cmd_tenant)
    tenant_members = tenant_sub.add_parser("members", parents=[output], help="看成员")
    tenant_members.add_argument("slug")
    tenant_members.set_defaults(func=cmd_tenant)
    tenant_add = tenant_sub.add_parser("add", parents=[output], help="把用户加进租户")
    tenant_add.add_argument("slug")
    tenant_add.add_argument("username")
    tenant_add.add_argument("--role", default="viewer", choices=["admin", "editor", "viewer"])
    tenant_add.set_defaults(func=cmd_tenant)
    tenant_role = tenant_sub.add_parser("role", parents=[output], help="改成员角色")
    tenant_role.add_argument("slug")
    tenant_role.add_argument("username")
    tenant_role.add_argument("role", choices=["owner", "admin", "editor", "viewer"])
    tenant_role.set_defaults(func=cmd_tenant)
    tenant_remove = tenant_sub.add_parser("remove", parents=[output], help="把成员移出租户")
    tenant_remove.add_argument("slug")
    tenant_remove.add_argument("username")
    tenant_remove.set_defaults(func=cmd_tenant)
    tenant_acl = tenant_sub.add_parser("acl", parents=[output], help="单条路径的 ACL")
    tenant_acl.add_argument("path")
    tenant_acl.add_argument("--user", dest="username", default="")
    tenant_acl.add_argument("--role", default="editor")
    tenant_acl.add_argument("--list", action="store_true")
    tenant_acl.add_argument("--clear", default="")
    tenant_acl.add_argument("--slug", default="")
    tenant_acl.set_defaults(func=cmd_tenant)

    audit_parser = sub.add_parser("audit", parents=[output], help="审计日志")
    audit_parser.add_argument("-n", "--limit", type=int, default=30)
    audit_parser.add_argument("--action", default="")
    audit_parser.add_argument("--target", default="")
    audit_parser.set_defaults(func=cmd_audit)

    upload = sub.add_parser("upload", parents=[output], help="上传文件")
    upload.add_argument("path", help="本地文件，- 表示 stdin")
    upload.add_argument("remote", nargs="?", default="", help="服务端路径（默认文件名）")
    upload.add_argument("--note", default="", help="版本备注")
    upload.set_defaults(func=cmd_upload)

    sub.add_parser("ls", parents=[output], help="列出文件").set_defaults(func=cmd_ls)

    search_parser = sub.add_parser("search", parents=[output], help="按内容搜文件")
    search_parser.add_argument("query", help="搜索词")
    search_parser.add_argument("-n", "--limit", type=int, default=20, help="最多返回多少条")
    search_parser.add_argument("--mode", choices=("hybrid", "fts", "vector"), default="hybrid",
                               help="hybrid（默认）/ fts 只走词法 / vector 只走向量")
    search_parser.add_argument("--path", default="", help="只看某个路径前缀")
    search_parser.add_argument("--ext", default="", help="只看某种扩展名")
    search_parser.add_argument("--since", default="", help="只看这个时间之后更新的（YYYY-MM-DD）")
    search_parser.set_defaults(func=cmd_search)

    share_parser = sub.add_parser("share", parents=[output], help="生成限时分享链接")
    share_parser.add_argument("path")
    share_parser.add_argument("--ttl", type=int, default=168, help="有效小时数（默认 168 = 7 天）")
    share_parser.add_argument("--one-time", action="store_true", help="下载一次后失效")
    share_parser.set_defaults(func=cmd_share)

    shares_parser = sub.add_parser("shares", parents=[output], help="列出分享链接")
    shares_parser.set_defaults(func=cmd_shares)

    unshare_parser = sub.add_parser("unshare", parents=[output], help="撤销分享链接")
    unshare_parser.add_argument("token")
    unshare_parser.set_defaults(func=cmd_unshare)

    get = sub.add_parser("get", parents=[output], help="下载文件")
    get.add_argument("path")
    get.add_argument("-o", "--output", default="")
    get.add_argument("--version", default="")
    get.set_defaults(func=cmd_get)

    rm = sub.add_parser("rm", parents=[output], help="删除文件")
    rm.add_argument("paths", nargs="+")
    rm.set_defaults(func=cmd_rm)

    versions = sub.add_parser("versions", parents=[output], help="看某个文件的版本")
    versions.add_argument("path")
    versions.set_defaults(func=cmd_versions)

    sync_parser = sub.add_parser("sync", parents=[output], help="把目录和服务器同步")
    sync_parser.add_argument("directory")
    sync_parser.add_argument("--state", default="", help="同步状态文件（默认 home/sync.json）")
    sync_parser.add_argument("--dry-run", action="store_true", help="只预演，不动文件")
    sync_parser.add_argument("--delete", action="store_true", help="本地删掉的文件也在远端删")
    sync_parser.add_argument("--host", default="", help="冲突文件名里的主机名")
    sync_parser.set_defaults(func=cmd_sync)

    changes_parser = sub.add_parser("changes", parents=[output], help="看变更日志")
    changes_parser.add_argument("--since", type=int, default=0)
    changes_parser.add_argument("--limit", type=int, default=200)
    changes_parser.set_defaults(func=cmd_changes)

    watch_parser = sub.add_parser("watch", parents=[output], help="盯着变更事件流（SSE）")
    watch_parser.add_argument("--since", type=int, default=0)
    watch_parser.add_argument("--timeout", type=int, default=3600)
    watch_parser.add_argument("-v", "--verbose", action="store_true", help="也打印心跳")
    watch_parser.set_defaults(func=cmd_watch)

    jobs_parser = sub.add_parser("jobs", parents=[output], help="后台任务")
    jobs_parser.add_argument("--status", default="", help="只看某个状态")
    jobs_parser.add_argument("-n", "--limit", type=int, default=20)
    jobs_parser.set_defaults(func=cmd_jobs, jobs_action="list")
    jobs_sub = jobs_parser.add_subparsers(dest="jobs_action")
    jobs_enqueue = jobs_sub.add_parser("enqueue", parents=[output], help="排一个任务")
    jobs_enqueue.add_argument("kind", help="任务类型（nest jobs kinds 可看）")
    jobs_enqueue.add_argument("--payload", default="", help="JSON 参数，比如 '{\"path\": \"docs\"}'")
    jobs_enqueue.add_argument("--delay", type=float, default=0.0, help="延迟多少秒再跑")
    jobs_enqueue.set_defaults(func=cmd_jobs)
    jobs_show = jobs_sub.add_parser("show", parents=[output], help="看任务详情")
    jobs_show.add_argument("job_id")
    jobs_show.set_defaults(func=cmd_jobs)
    jobs_cancel = jobs_sub.add_parser("cancel", parents=[output], help="取消任务")
    jobs_cancel.add_argument("job_id")
    jobs_cancel.set_defaults(func=cmd_jobs)
    jobs_sub.add_parser("kinds", parents=[output], help="有哪些任务类型").set_defaults(func=cmd_jobs)

    sub.add_parser("metrics", parents=[output], help="Prometheus 指标").set_defaults(func=cmd_metrics)
    sub.add_parser("diag", parents=[output], help="服务端诊断信息").set_defaults(func=cmd_diag)
    sub.add_parser("doctor", parents=[output], help="一键体检").set_defaults(func=cmd_doctor)

    backup_parser = sub.add_parser("backup", parents=[output], help="本地打包备份（db + blobs）")
    backup_parser.add_argument("target", help="输出 .tar.gz 路径")
    backup_parser.set_defaults(func=cmd_backup)

    restore_parser = sub.add_parser("restore", parents=[output], help="从备份包恢复")
    restore_parser.add_argument("source", help="备份 .tar.gz")
    restore_parser.add_argument("--force", action="store_true", help="覆盖已有数据")
    restore_parser.set_defaults(func=cmd_restore)

    sub.add_parser("stats", parents=[output], help="服务端统计").set_defaults(func=cmd_stats)
    sub.add_parser("status", parents=[output], help="看看服务和登录状态").set_defaults(func=cmd_status)
    sub.add_parser("migrate", parents=[output], help="跑 schema 迁移").set_defaults(func=cmd_migrate)

    gc = sub.add_parser("gc", parents=[output], help="清理没有引用的 blob")
    gc.add_argument("--apply", action="store_true")
    gc.set_defaults(func=cmd_gc)

    passwd = sub.add_parser("passwd", parents=[output], help="改口令")
    passwd.add_argument("username")
    passwd.add_argument("--password", default="")
    passwd.set_defaults(func=cmd_passwd)
    return parser


def main(argv=None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if not getattr(args, "func", None):
        parser.print_help()
        return 0
    try:
        return args.func(args)
    except (CliError, ClientError, ConfigError, auth.AuthError, storage.StorageError, SyncError) as exc:
        print("nest: %s" % exc, file=sys.stderr)
        return 2
    except FileNotFoundError as exc:
        print("nest: 找不到文件：%s" % exc, file=sys.stderr)
        return 2


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
