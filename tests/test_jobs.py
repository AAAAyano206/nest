import json

import pytest

from conftest import call, payload_of

from nest import db, jobs, search, storage
from nest.api import App
from nest.cli import main
from nest.client import NestClient
from nest.config import Config


@pytest.fixture()
def conn(app):
    handle = db.open_db(app.config.home)
    try:
        yield handle
    finally:
        handle.close()


def _upload(conn, config, user_id, path, data, note=""):
    return storage.put_file(conn, config.blobs_dir, user_id, path, data, note)


def test_enqueue_and_run_reindex(app, account, conn):
    _upload(conn, app.config, account["id"], "docs/a.md", "同步冲突处理".encode("utf-8"))
    conn.execute("DELETE FROM documents")
    conn.execute("DELETE FROM doc_fts")
    conn.commit()
    assert search.search(conn, account["id"], "冲突") == []

    job = jobs.enqueue(conn, account["id"], "index.reindex", {"path": "docs"})
    assert job["status"] == "pending"
    jobs.run_once(conn, app.config)

    refreshed = jobs.get(conn, account["id"], job["id"])
    assert refreshed["status"] == "done"
    assert refreshed["result"]["indexed"] == 1
    assert [row["path"] for row in search.search(conn, account["id"], "冲突")] == ["docs/a.md"]


def test_gc_job(app, account, conn):
    storage.ensure_blob(app.config.blobs_dir, b"orphan bytes")
    job = jobs.enqueue(conn, account["id"], "storage.gc")
    jobs.run_once(conn, app.config)
    done = jobs.get(conn, account["id"], job["id"])
    assert done["status"] == "done"
    assert done["result"]["removed"] == 1


def test_verify_detects_corruption(app, account, conn):
    _upload(conn, app.config, account["id"], "x.txt", b"payload")
    blob = sorted(p for p in app.config.blobs_dir.rglob("*") if p.is_file())[0]
    blob.write_bytes(b"tampered")

    job = jobs.enqueue(conn, account["id"], "blob.verify", max_attempts=1)
    jobs.run_once(conn, app.config)
    failed = jobs.get(conn, account["id"], job["id"])
    assert failed["status"] == "failed"
    assert "内容对不上" in failed["last_error"]


def test_retry_then_fail(app, account, conn):
    @jobs.register("test.explode")
    def explode(context, config, job, progress):
        raise RuntimeError("boom")

    job = jobs.enqueue(conn, account["id"], "test.explode", max_attempts=2)
    jobs.run_once(conn, app.config)
    after_first = jobs.get(conn, account["id"], job["id"])
    assert after_first["status"] == "pending"
    assert after_first["attempts"] == 1
    assert "boom" in after_first["last_error"]

    conn.execute("UPDATE jobs SET run_at = '2000-01-01T00:00:00Z' WHERE id = ?", (job["id"],))
    conn.commit()
    jobs.run_once(conn, app.config)
    after_second = jobs.get(conn, account["id"], job["id"])
    assert after_second["status"] == "failed"
    assert after_second["attempts"] == 2


def test_cancel_pending_job(app, account, conn):
    job = jobs.enqueue(conn, account["id"], "index.reindex", delay=600)
    assert jobs.cancel(conn, account["id"], job["id"]) is True
    assert jobs.get(conn, account["id"], job["id"])["status"] == "cancelled"
    assert jobs.cancel(conn, account["id"], job["id"]) is False


def test_unknown_kind(conn, account):
    with pytest.raises(jobs.JobError):
        jobs.enqueue(conn, account["id"], "nope.nope")


def test_worker_thread_runs_job(app, conn, account):
    jobs.enqueue(conn, account["id"], "index.reindex")
    thread, stop = jobs.start_worker(app.config, interval=0.05)
    try:
        import time

        deadline = time.time() + 5
        while time.time() < deadline:
            rows = jobs.list_jobs(conn, account["id"])
            if rows and rows[0]["status"] == "done":
                break
            time.sleep(0.05)
    finally:
        stop.set()
        thread.join(timeout=2)
    assert jobs.list_jobs(conn, account["id"])[0]["status"] == "done"


def test_api_jobs(app, account):
    created = call(app, "POST", "/api/v1/jobs", account["token"], {"kind": "index.reindex"})
    assert created.status == 201
    job = payload_of(created)
    assert job["status"] == "pending"
    assert len(job["id"]) == 32

    listed = payload_of(call(app, "GET", "/api/v1/jobs", account["token"]))
    assert listed["count"] == 1
    assert "index.reindex" in listed["kinds"]

    shown = payload_of(call(app, "GET", "/api/v1/jobs/" + job["id"][:8], account["token"]))
    assert shown["id"] == job["id"]

    cancelled = call(app, "POST", "/api/v1/jobs/%s/cancel" % job["id"], account["token"])
    assert cancelled.status == 204
    again = call(app, "POST", "/api/v1/jobs/%s/cancel" % job["id"], account["token"])
    assert again.status == 404

    bad_kind = call(app, "POST", "/api/v1/jobs", account["token"], {"kind": "nope"})
    assert bad_kind.status == 400
    missing = call(app, "GET", "/api/v1/jobs/deadbeef", account["token"])
    assert missing.status == 404
    anonymous = call(app, "POST", "/api/v1/jobs", body={"kind": "index.reindex"})
    assert anonymous.status == 401


def test_client_and_cli_jobs(server, account, client, tmp_path, capsys):
    job = client.enqueue_job("index.reindex", {"path": "docs"}, delay=600)
    assert job["status"] == "pending"
    assert client.jobs()["count"] == 1
    assert client.job(job["id"][:8])["id"] == job["id"]

    home = tmp_path / "home"
    Config(home=home).ensure()
    code = main(
        ["--home", str(home), "--url", server, "--token", account["token"], "jobs", "kinds"]
    )
    out = capsys.readouterr().out
    assert code == 0
    assert "index.reindex" in out

    code = main(
        ["--home", str(home), "--url", server, "--token", account["token"],
         "jobs", "enqueue", "index.reindex", "--payload", json.dumps({"path": "x"})]
    )
    out = capsys.readouterr().out
    assert code == 0
    assert "已排队" in out

    code = main(
        ["--home", str(home), "--url", server, "--token", account["token"], "jobs", "cancel", job["id"][:8]]
    )
    assert code == 0
    assert client.job(job["id"])["status"] == "cancelled"
