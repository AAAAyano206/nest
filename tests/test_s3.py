"""S3 blob 后端测试：用 tools/s3_mock.py 起一个本地 S3 兼容服务。"""

from __future__ import annotations

import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest

from nest import blobstore, db, s3sign, storage

TOOLS = Path(__file__).resolve().parents[1] / "tools"
sys.path.insert(0, str(TOOLS))
import s3_mock  # noqa: E402


@pytest.fixture()
def s3(tmp_path, monkeypatch):
    server, thread = s3_mock.start(tmp_path / "s3root", 0, "nest")
    port = server.server_address[1]
    monkeypatch.setenv("NEST_BLOB_BACKEND", "s3")
    monkeypatch.setenv("NEST_S3_ENDPOINT", "http://127.0.0.1:%d" % port)
    monkeypatch.setenv("NEST_S3_BUCKET", "nest")
    monkeypatch.setenv("NEST_S3_ACCESS_KEY", "test-key")
    monkeypatch.setenv("NEST_S3_SECRET_KEY", "test-secret")
    blobstore.reset_cache()
    try:
        yield server
    finally:
        blobstore.reset_cache()
        server.shutdown()


def test_put_get_has_size_delete(s3, tmp_path):
    store = blobstore.open_store(tmp_path / "blobs")
    assert store.kind == "s3"
    data = b"hello s3"
    sha = storage.sha256_bytes(data)
    assert store.has(sha) is False
    store.put(sha, data)
    assert store.has(sha) is True
    assert store.get(sha) == data
    assert store.size(sha) == len(data)
    assert store.delete(sha) is True
    assert store.has(sha) is False


def test_list_and_stats(s3, tmp_path):
    store = blobstore.open_store(tmp_path / "blobs")
    payloads = [b"a" * 10, b"b" * 20, b"c" * 30]
    for data in payloads:
        store.put(storage.sha256_bytes(data), data)
    names = store.list()
    assert len(names) == 3
    stats = store.stats()
    assert stats["backend"] == "s3"
    assert stats["blobs"] == 3
    assert stats["bytes"] == 60


def test_storage_roundtrip_over_s3(s3, tmp_path):
    from nest import auth

    conn = db.open_db(tmp_path / "home")
    auth.create_user(conn, "alice", "pw-123456")
    user_row = auth.find_user(conn, "alice")
    blobs = tmp_path / "blobs"
    result = storage.put_file(conn, blobs, user_row["id"], "docs/a.md", "# 你好\n".encode("utf-8"))
    row = storage.get_file(conn, user_row["id"], "docs/a.md", [user_row["id"]])
    assert row is not None
    assert row["current_version"] == result["version"]
    assert storage.read_blob(blobs, result["sha"]) == "# 你好\n".encode("utf-8")
    again = storage.put_file(conn, blobs, user_row["id"], "docs/b.md", "# 你好\n".encode("utf-8"))
    assert again["sha"] == result["sha"]
    assert len(blobstore.open_store(blobs).list()) == 1


def test_missing_blob_over_s3(s3, tmp_path):
    conn = db.open_db(tmp_path / "home")
    from nest import auth

    auth.create_user(conn, "alice", "pw-123456")
    user_row = auth.find_user(conn, "alice")
    with pytest.raises(storage.StorageError):
        storage.read_blob(tmp_path / "blobs", "0" * 64)


def test_sigv4_structure_and_stability():
    when = datetime(2026, 11, 29, 5, 0, 0, tzinfo=timezone.utc)
    kwargs = dict(
        access_key="AKIDEXAMPLE",
        secret_key="secret",
        region="us-east-1",
        when=when,
        payload=b"body",
    )
    headers = s3sign.sign("PUT", "127.0.0.1:9000", "/nest/" + "a" * 64, **kwargs)
    assert headers["authorization"].startswith("AWS4-HMAC-SHA256 Credential=AKIDEXAMPLE/20261129/us-east-1/s3/aws4_request")
    assert "SignedHeaders=host;x-amz-content-sha256;x-amz-date" in headers["authorization"]
    assert headers["x-amz-date"] == "20261129T050000Z"
    same = s3sign.sign("PUT", "127.0.0.1:9000", "/nest/" + "a" * 64, **kwargs)
    assert same["authorization"] == headers["authorization"]
    other = s3sign.sign("PUT", "127.0.0.1:9000", "/nest/" + "b" * 64, **kwargs)
    assert other["authorization"] != headers["authorization"]
