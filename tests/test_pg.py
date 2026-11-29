"""PostgreSQL 后端（需要本地 PG；没有就跳过）。

跑法：
    NEST_TEST_PG_URL="postgresql://nest@/postgres?host=/tmp&port=55432" \
    .venv/bin/python -m pytest tests/test_pg.py -q
"""

import os

import pytest

from nest import pgdb

DSN = os.environ.get("NEST_TEST_PG_URL", "")

pytestmark = pytest.mark.skipif(
    not DSN or not pgdb.available(), reason="没有设置 NEST_TEST_PG_URL 或没装 psycopg"
)


@pytest.fixture()
def store(tmp_path):
    store = pgdb.PgStore(DSN, tmp_path / "blobs")
    store.blobs_dir.mkdir(parents=True, exist_ok=True)
    store.ensure()
    user_id = store.ensure_user("pg-test", role="admin")
    conn = store.connect()
    try:
        yield store, conn, user_id
    finally:
        conn.execute("DELETE FROM changes WHERE user_id = %s", (user_id,))
        conn.execute("DELETE FROM files WHERE user_id = %s", (user_id,))
        conn.execute("DELETE FROM blobs WHERE sha NOT IN (SELECT sha FROM versions)")
        conn.commit()
        conn.close()


def test_roundtrip(store):
    store, conn, user_id = store
    result = store.put_file(conn, user_id, "docs/a.md", b"hello pg")
    assert result["size"] == 8
    assert store.read(conn, user_id, "docs/a.md") == b"hello pg"

    files = store.list_files(conn, user_id)
    assert [item["path"] for item in files] == ["docs/a.md"]
    assert store.stats(conn)["files"] >= 1
    assert store.changes(conn, user_id)[0]["op"] == "put"


def test_same_content_shares_blob(store):
    store, conn, user_id = store
    first = store.put_file(conn, user_id, "a.txt", b"same")
    second = store.put_file(conn, user_id, "b.txt", b"same")
    assert first["sha"] == second["sha"]
    row = conn.execute("SELECT COUNT(*) AS n FROM blobs WHERE sha = %s", (first["sha"],)).fetchone()
    assert row["n"] == 1


def test_overwrite_adds_version(store):
    store, conn, user_id = store
    store.put_file(conn, user_id, "a.txt", b"v1")
    second = store.put_file(conn, user_id, "a.txt", b"v2")
    assert second["version"] > 1
    assert store.read(conn, user_id, "a.txt") == b"v2"
    rows = conn.execute(
        "SELECT COUNT(*) AS n FROM versions v JOIN files f ON f.id = v.file_id "
        "WHERE f.user_id = %s AND f.path = 'a.txt'",
        (user_id,),
    ).fetchone()
    assert rows["n"] == 2


def test_missing_file_raises(store):
    store, conn, user_id = store
    assert store.get_file(conn, user_id, "nope.txt") is None
    with pytest.raises(pgdb.PgError):
        store.read(conn, user_id, "nope.txt")
