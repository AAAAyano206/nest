"""命令行入口：nest <command>。"""

from __future__ import annotations

import argparse
import getpass
import json
import os
import sys

from . import __version__, auth, db, storage
from .api import App, serve
from .client import DEFAULT_URL, ClientError, NestClient
from .config import ConfigError, load_config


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


def _client(args) -> NestClient:
    token = _token(args)
    if not token:
        raise CliError("还没有 token，先 `nest login 用户名`，或者设 NEST_TOKEN")
    return NestClient(getattr(args, "url", "") or DEFAULT_URL, token=token)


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
    sub.add_parser("init", parents=[output], help="初始化数据目录").set_defaults(func=cmd_init)

    serve_parser = sub.add_parser("serve", parents=[output], help="启动 HTTP 服务")
    serve_parser.add_argument("--host", default="127.0.0.1")
    serve_parser.add_argument("--port", type=int, default=8780)
    serve_parser.set_defaults(func=cmd_serve)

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

    upload = sub.add_parser("upload", parents=[output], help="上传文件")
    upload.add_argument("path", help="本地文件，- 表示 stdin")
    upload.add_argument("remote", nargs="?", default="", help="服务端路径（默认文件名）")
    upload.add_argument("--note", default="", help="版本备注")
    upload.set_defaults(func=cmd_upload)

    sub.add_parser("ls", parents=[output], help="列出文件").set_defaults(func=cmd_ls)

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
    except (CliError, ClientError, ConfigError, auth.AuthError, storage.StorageError) as exc:
        print("nest: %s" % exc, file=sys.stderr)
        return 2
    except FileNotFoundError as exc:
        print("nest: 找不到文件：%s" % exc, file=sys.stderr)
        return 2


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
