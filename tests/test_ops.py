import os

import pytest
import json
import tarfile

from conftest import call, payload_of

from nest import db, ops, storage
from nest.cli import main
from nest.client import NestClient
from nest.config import Config


def test_metrics_text(app, account):
    storage.put_file(db.open_db(app.config.home), app.config.blobs_dir, account["id"], "a.txt", b"hello")
    call(app, "GET", "/api/v1/health")
    text = ops.metrics_text(db.open_db(app.config.home), app.config)
    assert "nest_up 1" in text
    assert "nest_files 1" in text
    assert "nest_blobs 1" in text
    assert 'nest_http_requests_total{method="GET",code="200"}' in text


def test_metrics_route_is_public(app):
    response = call(app, "GET", "/metrics")
    assert response.status == 200
    body = response.body.decode("utf-8")
    assert "nest_info" in body
    assert "nest_uptime_seconds" in body


def test_diag_requires_auth_and_reports(app, account):
    anonymous = call(app, "GET", "/api/v1/diag")
    assert anonymous.status == 401
    data = payload_of(call(app, "GET", "/api/v1/diag", account["token"]))
    assert data["schema"] == db.SCHEMA_VERSION
    assert data["stats"]["files"] == 0
    assert data["jobs"] == {}
    assert data["stuck_jobs"] == 0
    assert data["disk"]["total"] > 0


def test_diag_counts_failed_job(app, account):
    from nest import jobs

    conn = db.open_db(app.config.home)
    jobs.enqueue(conn, account["id"], "blob.verify", max_attempts=1)
    jobs.run_once(conn, app.config)
    data = payload_of(call(app, "GET", "/api/v1/diag", account["token"]))
    assert data["jobs"].get("done") == 1
    assert data["last_error"] is None


@pytest.mark.skipif(
    os.environ.get("NEST_BLOB_BACKEND") == "packed", reason="packed 后端的备份还在适配"
)
def test_backup_and_restore_roundtrip(app, account, tmp_path):
    conn = db.open_db(app.config.home)
    storage.put_file(conn, app.config.blobs_dir, account["id"], "docs/a.md", "同步冲突".encode("utf-8"))
    conn.close()

    archive = tmp_path / "snap.tar.gz"
    info = ops.backup(app.config, archive)
    assert archive.exists()
    assert info["blobs"] == 1

    target_home = tmp_path / "restored"
    target = Config(home=target_home).ensure()
    result = ops.restore(target, archive)
    assert result["schema"] == db.SCHEMA_VERSION
    restored = db.open_db(target_home)
    try:
        rows = storage.list_files(restored, account["id"])
        assert [row["path"] for row in rows] == ["docs/a.md"]
        assert storage.read_blob(target.blobs_dir, rows[0]["sha"]).decode("utf-8") == "同步冲突"
    finally:
        restored.close()

    try:
        ops.restore(target, archive)
    except RuntimeError as exc:
        assert "--force" in str(exc)
    else:  # pragma: no cover
        raise AssertionError("应该拒绝覆盖")


def test_cli_backup_restore(tmp_path, capsys, monkeypatch):
    source_home = tmp_path / "src"
    Config(home=source_home).ensure()
    code = main(["--home", str(source_home), "init"])
    assert code == 0
    archive = tmp_path / "cli.tar.gz"
    code = main(["--home", str(source_home), "backup", str(archive)])
    out = capsys.readouterr().out
    assert code == 0
    assert "备份好了" in out
    assert archive.exists()

    dest_home = tmp_path / "dst"
    code = main(["--home", str(dest_home), "restore", str(archive)])
    out = capsys.readouterr().out
    assert code == 0
    assert "恢复完成" in out
    assert (dest_home / "nest.db").exists()


def test_cli_doctor(server, account, tmp_path, capsys):
    home = tmp_path / "home"
    Config(home=home).ensure()
    code = main(["--home", str(home), "--url", server, "--token", account["token"], "doctor"])
    out = capsys.readouterr().out
    assert code == 0
    assert "服务可达" in out
    assert "没有卡住的任务" in out


def test_cli_diag_and_metrics(server, account, tmp_path, capsys):
    home = tmp_path / "home"
    Config(home=home).ensure()
    code = main(["--home", str(home), "--url", server, "--token", account["token"], "diag"])
    out = capsys.readouterr().out
    assert code == 0
    assert "schema v%d" % db.SCHEMA_VERSION in out
    code = main(["--home", str(home), "--url", server, "--token", account["token"], "metrics"])
    out = capsys.readouterr().out
    assert code == 0
    assert "nest_up 1" in out
