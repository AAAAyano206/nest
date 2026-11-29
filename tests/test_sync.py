import shutil

import pytest

from nest import storage
from nest.client import NestClient
from nest.sync import SyncError, conflict_name, hash_file, load_state, save_state, scan, sync


@pytest.fixture()
def remote(tmp_path):
    root = tmp_path / "remote"
    root.mkdir()
    (root / "notes").mkdir()
    (root / "notes" / "a.txt").write_text("hello", encoding="utf-8")
    (root / "b.txt").write_text("bee", encoding="utf-8")
    return root


@pytest.fixture()
def state(tmp_path):
    return tmp_path / "sync.json"


def test_scan_skips_hidden_and_returns_hashes(remote):
    (remote / ".git").mkdir()
    (remote / ".git" / "config").write_text("x", encoding="utf-8")
    (remote / ".hidden").write_text("x", encoding="utf-8")
    files = scan(remote)
    assert set(files) == {"notes/a.txt", "b.txt"}
    assert files["notes/a.txt"]["sha"] == hash_file(remote / "notes" / "a.txt")
    assert files["notes/a.txt"]["size"] == 5


def test_first_sync_uploads_everything(client, remote, state):
    stats = sync(client, remote, state)
    assert stats["uploaded"] == 2
    assert stats["downloaded"] == 0
    assert stats["seq"] >= 2

    paths = {row["path"] for row in client.list_files()}
    assert paths == {"notes/a.txt", "b.txt"}
    assert client.download("notes/a.txt") == b"hello"

    again = sync(client, remote, state)
    assert again["uploaded"] == 0
    assert again["downloaded"] == 0
    assert again["seq"] >= stats["seq"]


def test_remote_only_files_download(client, remote, state):
    client.upload("from-server.txt", b"server side")
    stats = sync(client, remote, state)
    assert stats["downloaded"] == 1
    assert (remote / "from-server.txt").read_bytes() == b"server side"


def test_changed_local_is_uploaded_again(client, remote, state):
    sync(client, remote, state)
    (remote / "b.txt").write_text("bee two", encoding="utf-8")
    stats = sync(client, remote, state)
    assert stats["uploaded"] == 1
    assert client.download("b.txt") == b"bee two"
    assert len(client.versions("b.txt")) == 2


def test_remote_change_overwrites_clean_local(client, remote, state):
    sync(client, remote, state)
    client.upload("b.txt", b"remote newer")
    stats = sync(client, remote, state)
    assert stats["downloaded"] == 1
    assert (remote / "b.txt").read_bytes() == b"remote newer"


def test_both_changed_makes_conflict_copy(client, remote, state):
    sync(client, remote, state)
    (remote / "b.txt").write_text("local edit", encoding="utf-8")
    client.upload("b.txt", b"remote edit")

    stats = sync(client, remote, state, host="testhost")
    assert stats["conflicts"] == 1
    assert (remote / "b.txt").read_bytes() == b"remote edit"
    backups = [p.name for p in remote.iterdir() if p.name.startswith("b.conflict-testhost-")]
    assert len(backups) == 1
    assert (remote / backups[0]).read_text(encoding="utf-8") == "local edit"


def test_remote_delete_removes_clean_local(client, remote, state):
    sync(client, remote, state)
    client.delete("b.txt")
    stats = sync(client, remote, state)
    assert stats["deleted"] == 1
    assert not (remote / "b.txt").exists()


def test_local_delete_propagates_only_with_flag(client, remote, state):
    sync(client, remote, state)
    (remote / "b.txt").unlink()

    stats = sync(client, remote, state)
    assert stats["deleted_remote"] == 0
    assert "b.txt" in {row["path"] for row in client.list_files()}

    stats = sync(client, remote, state, delete=True)
    assert stats["deleted_remote"] == 1
    assert "b.txt" not in {row["path"] for row in client.list_files()}


def test_dry_run_changes_nothing(client, remote, state):
    stats = sync(client, remote, state, dry_run=True)
    assert stats["dry_run"] is True
    assert stats["uploaded"] == 0
    assert sorted(item["path"] for item in stats["plan"]["upload"]) == ["b.txt", "notes/a.txt"]
    assert client.list_files() == []
    assert not state.exists()


def test_state_roundtrip(state):
    save_state(state, {"version": 1, "seq": 7, "files": {"a.txt": {"sha": "x"}}})
    loaded = load_state(state)
    assert loaded["seq"] == 7
    assert loaded["files"]["a.txt"]["sha"] == "x"


def test_conflict_name_shape():
    name = conflict_name("notes/a.txt", "hh")
    assert name.startswith("notes/a.conflict-hh-")
    assert name.endswith(".txt")


def test_sync_rejects_missing_dir(client, tmp_path, state):
    with pytest.raises(SyncError):
        sync(client, tmp_path / "nope", state)


def test_sync_uses_blob_endpoints_only_once(client, remote, state):
    """同一份内容第二次上传不该再传 blob（服务端已有）。"""

    sync(client, remote, state)
    (remote / "copy.txt").write_bytes((remote / "b.txt").read_bytes())
    before = client.stats()["blobs"]
    sync(client, remote, state)
    assert client.stats()["blobs"] == before
    assert client.download("copy.txt") == b"bee"
