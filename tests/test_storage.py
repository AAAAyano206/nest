import os

import pytest

from nest import auth, db, storage


@pytest.fixture()
def env(config):
    conn = db.open_db(config.home)
    user = auth.create_user(conn, "alice", "pw")
    yield conn, config, user["id"]
    conn.close()


def test_normalize_path():
    assert storage.normalize_path("notes/a.md") == "notes/a.md"
    assert storage.normalize_path("./notes//a.md") == "notes/a.md"
    for bad in ("", "  ", "/etc/passwd", "../secret", "a/../../b"):
        with pytest.raises(storage.StorageError):
            storage.normalize_path(bad)


def test_put_dedupes_and_versions(env):
    conn, config, user_id = env
    first = storage.put_file(conn, config.blobs_dir, user_id, "a.txt", b"hello")
    second = storage.put_file(conn, config.blobs_dir, user_id, "a.txt", b"hello")
    assert first["sha"] == second["sha"]
    assert first["version"] != second["version"]
    assert len(storage.history(conn, user_id, "a.txt")) == 2

    stats = storage.stats(conn, config.blobs_dir)
    assert stats["files"] == 1
    assert stats["versions"] == 2
    assert stats["blobs"] == 1
    assert stats["logical_bytes"] == 10
    assert stats["blob_bytes"] == 5
    assert stats["saved_bytes"] == 5


def test_version_resolution(env):
    conn, config, user_id = env
    old = storage.put_file(conn, config.blobs_dir, user_id, "a.txt", b"one")
    new = storage.put_file(conn, config.blobs_dir, user_id, "a.txt", b"two")

    _file, current = storage.resolve(conn, user_id, "a.txt")
    assert current["id"] == new["version"]
    assert storage.read_blob(config.blobs_dir, current["sha"]) == b"two"

    _file, pinned = storage.resolve(conn, user_id, "a.txt", old["version"][:8])
    assert pinned["id"] == old["version"]
    assert storage.read_blob(config.blobs_dir, pinned["sha"]) == b"one"

    with pytest.raises(storage.StorageError):
        storage.resolve(conn, user_id, "a.txt", "ffffffff")
    with pytest.raises(storage.StorageError):
        storage.resolve(conn, user_id, "ghost.txt")


def test_list_and_delete(env):
    conn, config, user_id = env
    storage.put_file(conn, config.blobs_dir, user_id, "b.txt", b"b")
    storage.put_file(conn, config.blobs_dir, user_id, "a.txt", b"a")
    assert [row["path"] for row in storage.list_files(conn, user_id)] == ["a.txt", "b.txt"]

    assert storage.delete_file(conn, user_id, "a.txt") is True
    assert storage.delete_file(conn, user_id, "a.txt") is False
    assert [row["path"] for row in storage.list_files(conn, user_id)] == ["b.txt"]


@pytest.mark.skipif(
    os.environ.get("NEST_BLOB_BACKEND") == "packed", reason="packed 下没有单文件孤儿可造"
)
def test_gc_removes_orphans(env):
    conn, config, user_id = env
    keep = storage.put_file(conn, config.blobs_dir, user_id, "keep.txt", b"keep")
    orphan = storage.put_file(conn, config.blobs_dir, user_id, "gone.txt", b"gone")
    storage.delete_file(conn, user_id, "gone.txt")

    dry = storage.gc(conn, config.blobs_dir, dry_run=True)
    assert dry == [orphan["sha"]]
    assert storage.blob_path(config.blobs_dir, orphan["sha"]).exists()

    removed = storage.gc(conn, config.blobs_dir, dry_run=False)
    assert removed == [orphan["sha"]]
    assert not storage.blob_path(config.blobs_dir, orphan["sha"]).exists()
    assert storage.blob_path(config.blobs_dir, keep["sha"]).exists()


@pytest.mark.skipif(
    os.environ.get("NEST_BLOB_BACKEND") == "packed", reason="packed 后端没有单文件可删"
)
def test_missing_blob_reported(env):
    conn, config, user_id = env
    storage.put_file(conn, config.blobs_dir, user_id, "a.txt", b"data")
    _file, version = storage.resolve(conn, user_id, "a.txt")
    storage.blob_path(config.blobs_dir, version["sha"]).unlink()
    with pytest.raises(storage.StorageError, match="不见了"):
        storage.read_blob(config.blobs_dir, version["sha"])


def test_concurrent_blob_put_same_content(config):
    """两个线程同时写同一 blob 不能一个成功一个 FileNotFoundError。"""

    import threading

    from nest import blobstore

    blobstore.reset_cache()
    store = blobstore.open_store(config.blobs_dir)
    data = "并发写入".encode("utf-8")
    sha = __import__("hashlib").sha256(data).hexdigest()
    errors = []

    def worker():
        try:
            store.put(sha, data)
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=worker) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert errors == []
    assert store.get(sha) == data
