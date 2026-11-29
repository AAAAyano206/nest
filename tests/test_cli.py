import json

import pytest

from nest import auth, db
from nest.api import serve_in_thread
from nest.cli import main
from nest.config import Config


@pytest.fixture()
def home(tmp_path):
    return tmp_path / "home"


def run(home, *args, capsys=None):
    code = main(["--home", str(home)] + list(args))
    out = capsys.readouterr() if capsys else None
    return code, out


def test_init_and_migrate(home, capsys):
    code, out = run(home, "init", capsys=capsys)
    assert code == 0
    assert "nest 初始化完成" in out.out
    assert (home / "nest.db").exists()

    code, out = run(home, "migrate", capsys=capsys)
    assert code == 0
    assert "schema v%d" % db.SCHEMA_VERSION in out.out


def test_user_add_and_token(home, capsys, monkeypatch):
    monkeypatch.setenv("NEST_PASSWORD", "pw-alice")
    code, out = run(home, "user", "add", "alice", capsys=capsys)
    assert code == 0
    assert "alice" in out.out

    code, out = run(home, "token", "create", "alice", "--json", capsys=capsys)
    assert code == 0
    payload = json.loads(out.out)
    assert payload["token"].startswith("nest_")

    code, out = run(home, "token", "create", "ghost", capsys=capsys)
    assert code == 2
    assert "没有这个用户" in out.err


def test_login_saves_token_and_cli_roundtrip(home, server, capsys):
    conn = db.open_db(home)
    auth.create_user(conn, "alice", "pw-alice")
    conn.close()

    code, out = run(
        home, "--url", server, "login", "alice", "--password", "pw-alice", capsys=capsys
    )
    assert code == 0
    token_file = home / "token"
    assert token_file.exists()
    assert token_file.read_text().startswith("nest_")

    sample = home / "note.txt"
    sample.write_text("喵喵喵", encoding="utf-8")
    code, out = run(
        home, "--url", server, "upload", str(sample), "notes/note.txt", capsys=capsys
    )
    assert code == 0
    assert "上传 notes/note.txt" in out.out

    code, out = run(home, "--url", server, "ls", capsys=capsys)
    assert code == 0
    assert "notes/note.txt" in out.out

    target = home / "out.txt"
    code, out = run(home, "--url", server, "get", "notes/note.txt", "-o", str(target), capsys=capsys)
    assert code == 0
    assert target.read_text(encoding="utf-8") == "喵喵喵"

    code, out = run(home, "--url", server, "versions", "notes/note.txt", capsys=capsys)
    assert code == 0
    assert "notes/note.txt" not in out.out
    assert len(out.out.strip().splitlines()) == 1

    code, out = run(home, "--url", server, "stats", "--json", capsys=capsys)
    assert code == 0
    assert json.loads(out.out)["files"] == 1

    code, out = run(home, "--url", server, "status", capsys=capsys)
    assert code == 0
    assert "当前用户：alice" in out.out

    code, out = run(home, "--url", server, "rm", "notes/note.txt", capsys=capsys)
    assert code == 0
    assert "删掉了" in out.out

    code, out = run(home, "--url", server, "logout", capsys=capsys)
    assert code == 0
    assert not token_file.exists()


def test_gc_command(home, server, capsys):
    conn = db.open_db(home)
    auth.create_user(conn, "alice", "pw")
    conn.close()
    run(home, "--url", server, "login", "alice", "--password", "pw", capsys=capsys)
    sample = home / "a.txt"
    sample.write_text("data", encoding="utf-8")
    run(home, "--url", server, "upload", str(sample), capsys=capsys)
    run(home, "--url", server, "rm", "a.txt", capsys=capsys)

    code, out = run(home, "gc", capsys=capsys)
    assert code == 0
    assert "会删掉 1 个孤儿 blob" in out.out
    code, out = run(home, "gc", "--apply", capsys=capsys)
    assert code == 0
    assert "删掉 1 个孤儿 blob" in out.out


def test_cli_errors_without_token(home, server, capsys):
    code, out = run(home, "--url", server, "ls", capsys=capsys)
    assert code == 2
    assert "还没有 token" in out.err


def test_version_flag(capsys):
    with pytest.raises(SystemExit) as excinfo:
        main(["--version"])
    assert excinfo.value.code == 0
    assert "nest 0.11.0" in capsys.readouterr().out
