from conftest import call, payload_of

from nest import db


def test_health(app):
    response = call(app, "GET", "/api/v1/health")
    assert response.status == 200
    body = payload_of(response)
    assert body["name"] == "nest"
    assert body["schema"] == db.SCHEMA_VERSION


def test_first_user_becomes_admin_then_member(app):
    first = call(app, "POST", "/api/v1/auth/register", body={"username": "alice", "password": "pw1"})
    assert first.status == 201
    assert payload_of(first)["user"]["role"] == "admin"
    assert payload_of(first)["token"].startswith("nest_")

    second = call(app, "POST", "/api/v1/auth/register", body={"username": "bob", "password": "pw2"})
    assert payload_of(second)["user"]["role"] == "member"


def test_login_logout(app):
    call(app, "POST", "/api/v1/auth/register", body={"username": "alice", "password": "pw1"})
    wrong = call(app, "POST", "/api/v1/auth/login", body={"username": "alice", "password": "bad"})
    assert wrong.status == 400
    assert payload_of(wrong)["error"]["code"] == "auth_error"

    ok = call(app, "POST", "/api/v1/auth/login", body={"username": "alice", "password": "pw1"})
    token = payload_of(ok)["token"]
    me = call(app, "GET", "/api/v1/me", token=token)
    assert payload_of(me)["username"] == "alice"
    assert payload_of(me)["sessions"] >= 1

    assert call(app, "POST", "/api/v1/auth/logout", token=token).status == 204
    assert call(app, "GET", "/api/v1/me", token=token).status == 401


def test_protected_routes_need_token(app):
    response = call(app, "GET", "/api/v1/files")
    assert response.status == 401
    assert payload_of(response)["error"]["code"] == "unauthorized"


def test_bad_json_and_unknown_route(app):
    assert call(app, "POST", "/api/v1/auth/register", body=b"not json").status == 400
    assert call(app, "GET", "/api/v1/nope").status == 404


def test_file_roundtrip(app, account):
    token = account["token"]
    put = call(app, "PUT", "/api/v1/files/notes/a.txt", token=token, body=b"hello nest")
    assert put.status == 201
    info = payload_of(put)
    assert info["path"] == "notes/a.txt"
    assert info["size"] == 10

    got = call(app, "GET", "/api/v1/files/notes/a.txt", token=token)
    assert got.status == 200
    assert got.body == b"hello nest"
    assert got.headers["X-Nest-Sha"] == info["sha"]
    assert got.headers["X-Nest-Version"] == info["version"]

    listing = payload_of(call(app, "GET", "/api/v1/files", token=token))["files"]
    assert [row["path"] for row in listing] == ["notes/a.txt"]

    versions = payload_of(call(app, "GET", "/api/v1/files/notes/a.txt/versions", token=token))
    assert len(versions["versions"]) == 1

    call(app, "PUT", "/api/v1/files/notes/a.txt", token=token, body=b"hello again")
    versions = payload_of(call(app, "GET", "/api/v1/files/notes/a.txt/versions", token=token))
    assert len(versions["versions"]) == 2

    pinned = call(
        app, "GET", "/api/v1/files/notes/a.txt?v=" + info["version"], token=token
    )
    assert pinned.body == b"hello nest"

    assert call(app, "DELETE", "/api/v1/files/notes/a.txt", token=token).status == 204
    assert call(app, "GET", "/api/v1/files/notes/a.txt", token=token).status == 404


def test_path_traversal_is_rejected(app, account):
    response = call(app, "PUT", "/api/v1/files/..%2Fetc%2Fpasswd", token=account["token"], body=b"x")
    assert response.status == 404
    assert payload_of(response)["error"]["code"] == "storage_error"


def test_stats(app, account):
    token = account["token"]
    call(app, "PUT", "/api/v1/files/a.txt", token=token, body=b"aaaa")
    call(app, "PUT", "/api/v1/files/b.txt", token=token, body=b"aaaa")
    body = payload_of(call(app, "GET", "/api/v1/stats", token=token))
    assert body["files"] == 2
    assert body["blobs"] == 1
    assert body["saved_bytes"] == 4
    assert body["users"] == 1
    assert body["schema"] == db.SCHEMA_VERSION
