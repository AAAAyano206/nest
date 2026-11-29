import json

import pytest

from nest import search
from nest.api import App
from nest.cli import main
from nest.client import NestClient
from nest.config import Config
from conftest import call, payload_of


def _upload(app, account, path, data):
    return call(app, "PUT", "/api/v1/files/" + path, account["token"], body=data)


def test_english_word(app, account):
    resp = _upload(app, account, "notes/hello.txt", b"hello world, this is a small note")
    assert resp.status == 201
    found = search.search(_conn(app), account["id"], "world")
    assert [row["path"] for row in found] == ["notes/hello.txt"]
    assert "world" in found[0]["snippet"]


def test_chinese_bigrams(app, account):
    _upload(app, account, "notes/db.md", "数据库同步的冲突处理".encode("utf-8"))
    conn = _conn(app)
    assert [row["path"] for row in search.search(conn, account["id"], "同步")] == ["notes/db.md"]
    assert [row["path"] for row in search.search(conn, account["id"], "数据")] == ["notes/db.md"]
    assert search.search(conn, account["id"], "编译") == []


def test_binary_is_skipped(app, account):
    _upload(app, account, "blob.bin", b"\x89PNG\r\n\x1a\n\x00\x00\x00binary")
    conn = _conn(app)
    assert search.search(conn, account["id"], "PNG") == []
    assert search.stats(conn, account["id"])["documents"] == 0


def test_delete_removes_index(app, account):
    _upload(app, account, "tmp.txt", b"ephemeral content here")
    conn = _conn(app)
    assert search.search(conn, account["id"], "ephemeral")
    resp = call(app, "DELETE", "/api/v1/files/tmp.txt", account["token"])
    assert resp.status == 204
    conn = _conn(app)
    assert search.search(conn, account["id"], "ephemeral") == []


def test_update_reindexes(app, account):
    _upload(app, account, "note.txt", b"first version alpha")
    _upload(app, account, "note.txt", b"second version beta")
    conn = _conn(app)
    assert search.search(conn, account["id"], "alpha") == []
    assert [row["path"] for row in search.search(conn, account["id"], "beta")] == ["note.txt"]


def test_api_search_and_errors(app, account):
    _upload(app, account, "api.md", b"searchable text about sqlite wal mode")
    ok = call(app, "GET", "/api/v1/search?q=sqlite", account["token"])
    payload = payload_of(ok)
    assert ok.status == 200
    assert payload["count"] == 1
    assert payload["results"][0]["path"] == "api.md"

    missing = call(app, "GET", "/api/v1/search", account["token"])
    assert missing.status == 400
    bad = call(app, "GET", "/api/v1/search?q=sqlite&limit=x", account["token"])
    assert bad.status == 400
    anonymous = call(app, "GET", "/api/v1/search?q=sqlite")
    assert anonymous.status == 401


def test_stats_include_search(app, account):
    _upload(app, account, "s.txt", b"some indexable words")
    payload = payload_of(call(app, "GET", "/api/v1/stats", account["token"]))
    assert payload["search"]["documents"] == 1
    assert payload["search"]["mode"] in ("fts", "like")


def test_client_search(client):
    client.upload("docs/readme.txt", b"hello client search")
    payload = client.search("client")
    assert payload["count"] == 1
    assert payload["results"][0]["path"] == "docs/readme.txt"


def test_cli_search(tmp_path, capsys, account, server):
    home = tmp_path / "home"
    Config(home=home).ensure()
    client = NestClient(server, token=account["token"])
    client.upload("cli.txt", b"cli searchable body")
    code = main(["--home", str(home), "--url", server, "--token", account["token"], "search", "searchable"])
    out = capsys.readouterr().out
    assert code == 0
    assert "cli.txt" in out
    assert "cli searchable body" in out


def _conn(app):
    from nest import db

    return db.open_db(app.config.home)
