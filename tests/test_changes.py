import hashlib
import json

from conftest import call, payload_of


def test_changes_journal_records_put_and_delete(app, account):
    token = account["token"]
    call(app, "PUT", "/api/v1/files/a.txt", token=token, body=b"one")
    call(app, "PUT", "/api/v1/files/a.txt", token=token, body=b"two")
    call(app, "DELETE", "/api/v1/files/a.txt", token=token)

    payload = payload_of(call(app, "GET", "/api/v1/changes", token=token))
    ops = [(row["path"], row["op"]) for row in payload["changes"]]
    assert ops == [("a.txt", "put"), ("a.txt", "put"), ("a.txt", "delete")]
    assert payload["latest"] == payload["changes"][-1]["seq"]

    since = payload["changes"][1]["seq"]
    tail = payload_of(call(app, "GET", "/api/v1/changes?since=%d" % since, token=token))
    assert [row["op"] for row in tail["changes"]] == ["delete"]


def test_changes_are_per_user(app, account):
    call(app, "PUT", "/api/v1/files/mine.txt", token=account["token"], body=b"x")
    other = payload_of(
        call(app, "POST", "/api/v1/auth/register", body={"username": "bob", "password": "pw"})
    )
    payload = payload_of(call(app, "GET", "/api/v1/changes", token=other["token"]))
    assert payload["changes"] == []


def test_blob_check_put_get(app, account):
    token = account["token"]
    data = b"blob content"
    sha = hashlib.sha256(data).hexdigest()

    missing = payload_of(call(app, "POST", "/api/v1/blobs/check", token=token, body={"shas": [sha]}))
    assert missing["missing"] == [sha]

    put = call(app, "PUT", "/api/v1/blobs/" + sha, token=token, body=data)
    assert put.status == 201

    present = payload_of(call(app, "POST", "/api/v1/blobs/check", token=token, body={"shas": [sha]}))
    assert present["missing"] == []

    got = call(app, "GET", "/api/v1/blobs/" + sha, token=token)
    assert got.status == 200
    assert got.body == data


def test_blob_sha_mismatch_rejected(app, account):
    sha = "0" * 64
    response = call(app, "PUT", "/api/v1/blobs/" + sha, token=account["token"], body=b"other")
    assert response.status == 400
    assert payload_of(response)["error"]["code"] == "sha_mismatch"


def test_commit_creates_version_from_existing_blob(app, account):
    token = account["token"]
    data = b"commit me"
    sha = hashlib.sha256(data).hexdigest()
    call(app, "PUT", "/api/v1/blobs/" + sha, token=token, body=data)

    response = call(
        app,
        "POST",
        "/api/v1/files/docs/x.txt/commit",
        token=token,
        body={"sha": sha, "note": "来自同步"},
    )
    assert response.status == 201
    body = payload_of(response)
    assert body["path"] == "docs/x.txt"
    assert body["sha"] == sha
    assert body["size"] == len(data)

    versions = payload_of(call(app, "GET", "/api/v1/files/docs/x.txt/versions", token=token))
    assert versions["versions"][0]["note"] == "来自同步"

    missing = call(
        app,
        "POST",
        "/api/v1/files/docs/y.txt/commit",
        token=token,
        body={"sha": "1" * 64},
    )
    assert missing.status == 404
