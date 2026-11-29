import pytest

from nest.client import ClientError, NestClient


def test_health_over_http(client):
    body = client.health()
    assert body["ok"] is True
    assert body["version"] == "0.10.0"


def test_register_and_login_over_http(server):
    anonymous = NestClient(server)
    result = anonymous.register("bob", "pw-bob", display_name="Bob")
    assert result["user"]["role"] == "admin"
    assert anonymous.register("carol", "pw-carol")["user"]["role"] == "member"
    assert result["token"]

    again = anonymous.login("bob", "pw-bob")
    assert again["user"]["username"] == "bob"

    with pytest.raises(ClientError) as bad:
        anonymous.login("bob", "wrong")
    assert bad.value.status == 400


def test_upload_download_versions(client):
    first = client.upload("docs/hello.txt", b"hello", note="first")
    assert first["path"] == "docs/hello.txt"
    assert first["version"]

    second = client.upload("docs/hello.txt", b"hello again", note="second")
    assert second["sha"] != first["sha"]
    assert client.download("docs/hello.txt") == b"hello again"
    assert client.download("docs/hello.txt", version=first["version"]) == b"hello"

    versions = client.versions("docs/hello.txt")
    assert len(versions) == 2
    assert versions[0]["note"] == "second"

    rows = client.list_files()
    assert rows[0]["path"] == "docs/hello.txt"
    assert rows[0]["versions"] == 2

    stats = client.stats()
    assert stats["files"] == 1
    assert stats["versions"] == 2

    client.delete("docs/hello.txt")
    with pytest.raises(ClientError) as missing:
        client.download("docs/hello.txt")
    assert missing.value.status == 404


def test_unicode_paths(client):
    client.upload("笔记/今天.md", "喵喵".encode("utf-8"))
    assert client.download("笔记/今天.md").decode("utf-8") == "喵喵"
    assert [row["path"] for row in client.list_files()] == ["笔记/今天.md"]


def test_bad_token_is_401(server):
    stranger = NestClient(server, token="nest_nope")
    with pytest.raises(ClientError) as excinfo:
        stranger.list_files()
    assert excinfo.value.status == 401
    assert excinfo.value.code == "unauthorized"


def test_connection_error_reported():
    with pytest.raises(ClientError):
        NestClient("http://127.0.0.1:9").health()
