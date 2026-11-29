"""多租户、RBAC、per-file ACL 与审计。"""

import pytest

from nest import audit, auth, db, tenants

from conftest import call, payload_of


def _user(config, name, role="member"):
    conn = db.open_db(config.home)
    user = auth.create_user(conn, name, "secret123", role=role)
    token, _expires = auth.create_session(conn, user["id"])
    conn.close()
    return {"id": user["id"], "username": name, "token": token}


def test_personal_tenant_is_created(app, config, account):
    response = call(app, "GET", "/api/v1/tenants", account["token"])
    assert response.status == 200
    body = payload_of(response)
    assert body["current"] == "alice"
    assert [item["slug"] for item in body["tenants"]] == ["alice"]
    assert body["tenants"][0]["role"] == "owner"


def test_create_team_and_add_member(app, config, account):
    bob = _user(config, "bob")
    response = call(app, "POST", "/api/v1/tenants", account["token"], {"slug": "lab", "name": "实验室"})
    assert response.status == 201
    assert payload_of(response)["slug"] == "lab"

    response = call(
        app, "POST", "/api/v1/tenants/lab/members", account["token"],
        {"username": "bob", "role": "editor"},
    )
    assert response.status == 201
    members = {item["username"]: item["role"] for item in payload_of(response)["members"]}
    assert members == {"alice": "owner", "bob": "editor"}

    # 普通成员也能看到自己所在的租户
    response = call(app, "GET", "/api/v1/tenants", bob["token"])
    assert {item["slug"] for item in payload_of(response)["tenants"]} == {"bob", "lab"}


def test_shared_tenant_read_and_write(app, config, account):
    bob = _user(config, "bob")
    call(app, "POST", "/api/v1/tenants", account["token"], {"slug": "lab"})
    call(app, "POST", "/api/v1/tenants/lab/members", account["token"], {"username": "bob", "role": "editor"})

    headers = {"x-nest-tenant": "lab"}
    response = call(app, "PUT", "/api/v1/files/docs/a.md", account["token"], b"hello lab", headers)
    assert response.status == 201

    # bob 在 lab 里能看到 alice 上传的文件
    response = call(app, "GET", "/api/v1/files", bob["token"], headers=headers)
    body = payload_of(response)
    assert [item["path"] for item in body["files"]] == ["docs/a.md"]
    assert body["role"] == "editor"

    response = call(app, "GET", "/api/v1/files/docs/a.md", bob["token"], headers=headers)
    assert response.status == 200 and response.body == b"hello lab"

    # bob 的个人租户里看不到
    response = call(app, "GET", "/api/v1/files", bob["token"])
    assert payload_of(response)["files"] == []


def test_viewer_cannot_write_but_acl_can(app, config, account):
    bob = _user(config, "bob")
    call(app, "POST", "/api/v1/tenants", account["token"], {"slug": "lab"})
    call(app, "POST", "/api/v1/tenants/lab/members", account["token"], {"username": "bob", "role": "viewer"})
    headers = {"x-nest-tenant": "lab"}
    call(app, "PUT", "/api/v1/files/docs/a.md", account["token"], b"v1", headers)

    response = call(app, "PUT", "/api/v1/files/docs/a.md", bob["token"], b"v2", headers)
    assert response.status == 403
    assert payload_of(response)["error"]["code"] == "forbidden"

    # 给 bob 在这条路径上提权成 editor
    response = call(
        app, "PUT", "/api/v1/files/docs/a.md/acl", account["token"],
        {"username": "bob", "role": "editor"}, headers,
    )
    assert response.status == 200
    assert payload_of(response)["acl"][0]["username"] == "bob"

    response = call(app, "PUT", "/api/v1/files/docs/a.md", bob["token"], b"v2", headers)
    assert response.status == 201

    # 别的路径仍然只读
    response = call(app, "PUT", "/api/v1/files/docs/b.md", bob["token"], b"nope", headers)
    assert response.status == 403


def test_audit_records_writes_and_member_changes(app, config, account):
    call(app, "POST", "/api/v1/tenants", account["token"], {"slug": "lab"})
    call(app, "PUT", "/api/v1/files/x.txt", account["token"], b"data", {"x-nest-tenant": "lab"})
    call(app, "DELETE", "/api/v1/files/x.txt", account["token"], headers={"x-nest-tenant": "lab"})

    response = call(app, "GET", "/api/v1/audit", account["token"], headers={"x-nest-tenant": "lab"})
    body = payload_of(response)
    actions = [entry["action"] for entry in body["entries"]]
    assert "tenant.create" in actions
    assert actions.count("file.write") == 1
    assert actions.count("file.delete") == 1
    assert body["stats"]["total"] >= 3

    filtered = call(
        app, "GET", "/api/v1/audit?action=file.write", account["token"],
        headers={"x-nest-tenant": "lab"},
    )
    assert [entry["action"] for entry in payload_of(filtered)["entries"]] == ["file.write"]


def test_last_owner_protection(app, config, account):
    conn = db.open_db(config.home)
    tenant = tenants.personal(conn, conn.execute("SELECT * FROM users WHERE username='alice'").fetchone())
    with pytest.raises(tenants.TenantError):
        tenants.remove_member(conn, tenant["id"], account["id"])
    with pytest.raises(tenants.TenantError):
        tenants.set_role(conn, tenant["id"], account["id"], "viewer")
    conn.close()


def test_acl_requires_membership(app, config, account):
    bob = _user(config, "bob")
    response = call(
        app, "PUT", "/api/v1/files/a.txt/acl", account["token"],
        {"username": "bob", "role": "editor"},
    )
    assert response.status == 400
    assert "加进租户" in payload_of(response)["error"]["message"]


def test_outsider_cannot_use_tenant_header(app, config, account):
    _user(config, "bob")
    call(app, "POST", "/api/v1/tenants", account["token"], {"slug": "lab"})
    bob = _user(config, "carol")
    response = call(app, "GET", "/api/v1/files", bob["token"], headers={"x-nest-tenant": "lab"})
    assert response.status == 403
    assert payload_of(response)["error"]["code"] == "tenant_denied"


def test_personal_tenant_survives_concurrent_creation(config, account):
    """并发首连时不能因为 UNIQUE slug 冲突报 500。"""

    import threading
    import sqlite3

    from nest import auth, db, tenants

    errors = []

    def worker():
        conn = db.open_db(config.home)
        try:
            user = auth.find_user(conn, account["username"])
            tenants.personal(conn, user)
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)
        finally:
            conn.close()

    threads = [threading.Thread(target=worker) for _ in range(6)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert errors == []
