import json

import pytest

from nest import db, shares
from nest.cli import main
from nest.client import NestClient
from nest.config import Config
from conftest import call, payload_of


def _upload(app, account, path, data):
    return call(app, "PUT", "/api/v1/files/" + path, account["token"], body=data)


def test_create_and_redeem(app, account):
    _upload(app, account, "docs/note.md", b"hello share")
    resp = call(app, "POST", "/api/v1/files/docs/note.md/share", account["token"],
                body={"ttl_hours": 2})
    assert resp.status == 201
    payload = payload_of(resp)
    assert payload["url"].startswith("/s/")
    conn = db.open_db(app.config.home)
    target = shares.redeem(conn, payload["token"])
    assert target["path"] == "docs/note.md"


def test_share_page_and_raw(app, account):
    _upload(app, account, "page.md", b"download me please")
    token = payload_of(call(app, "POST", "/api/v1/files/page.md/share", account["token"],
                            body={}))["token"]
    page = call(app, "GET", "/s/" + token)
    assert page.status == 200
    assert "page.md" in page.body.decode("utf-8")
    raw = call(app, "GET", "/s/%s/raw" % token)
    assert raw.status == 200
    assert raw.body == b"download me please"


def test_share_expiry_and_one_time(app, account):
    _upload(app, account, "once.txt", b"one shot")
    token = payload_of(call(app, "POST", "/api/v1/files/once.txt/share", account["token"],
                            body={"one_time": True}))["token"]
    first = call(app, "GET", "/s/%s/raw" % token)
    assert first.status == 200
    second = call(app, "GET", "/s/%s/raw" % token)
    assert second.status == 410

    conn = db.open_db(app.config.home)
    other = shares.create(conn, account["id"], "once.txt", ttl_hours=1)
    conn.execute("UPDATE shares SET expires_at = '2000-01-01T00:00:00Z' WHERE token = ?",
                 (other["token"],))
    conn.commit()
    expired = call(app, "GET", "/s/%s/raw" % other["token"])
    assert expired.status == 410


def test_unknown_share_and_not_found(app, account):
    assert call(app, "GET", "/s/nope-404").status == 404
    missing = call(app, "POST", "/api/v1/files/ghost.txt/share", account["token"], body={})
    assert missing.status == 404


def test_list_and_revoke(app, account):
    _upload(app, account, "a.txt", b"alpha")
    _upload(app, account, "b.txt", b"beta")
    first = payload_of(call(app, "POST", "/api/v1/files/a.txt/share", account["token"], body={}))
    second = payload_of(call(app, "POST", "/api/v1/files/b.txt/share", account["token"], body={}))
    listed = payload_of(call(app, "GET", "/api/v1/shares", account["token"]))
    assert listed["count"] == 2

    revoked = call(app, "DELETE", "/api/v1/shares/" + first["token"], account["token"])
    assert revoked.status == 204
    assert call(app, "GET", "/s/" + first["token"]).status == 404
    again = call(app, "DELETE", "/api/v1/shares/" + first["token"], account["token"])
    assert again.status == 404
    remaining = payload_of(call(app, "GET", "/api/v1/shares", account["token"]))
    assert remaining["count"] == 1


def test_client_and_cli(tmp_path, capsys, account, server):
    home = tmp_path / "home"
    Config(home=home).ensure()
    client = NestClient(server, token=account["token"])
    client.upload("cli.txt", b"cli share content")
    record = client.share("cli.txt", ttl_hours=3)
    assert record["one_time"] is False
    listing = client.shares()
    assert listing["count"] == 1
    assert client.unshare(record["token"]) is None

    code = main(["--home", str(home), "--url", server, "--token", account["token"],
                 "share", "cli.txt", "--ttl", "1", "--one-time"])
    out = capsys.readouterr().out
    assert code == 0
    assert "/s/" in out and "一次性" in out

    code = main(["--home", str(home), "--url", server, "--token", account["token"], "shares"])
    assert code == 0
    assert "cli.txt" in capsys.readouterr().out
