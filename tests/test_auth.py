import pytest

from nest import auth, db


def test_password_roundtrip():
    encoded = auth.hash_password("s3cret", n=1024)
    assert encoded.split("$")[0] in ("scrypt", "pbkdf2")
    assert auth.verify_password("s3cret", encoded)
    assert not auth.verify_password("wrong", encoded)
    assert not auth.verify_password("s3cret", "garbage")


def test_create_user_validates_username(config):
    conn = db.open_db(config.home)
    with pytest.raises(auth.AuthError):
        auth.create_user(conn, "a", "pw")
    with pytest.raises(auth.AuthError):
        auth.create_user(conn, "空格 不行", "pw")
    user = auth.create_user(conn, "alice", "pw")
    assert user["role"] == "member"
    with pytest.raises(auth.AuthError):
        auth.create_user(conn, "alice", "pw")
    conn.close()


def test_login_and_authenticate(config):
    conn = db.open_db(config.home)
    user = auth.create_user(conn, "alice", "pw")
    with pytest.raises(auth.AuthError):
        auth.login(conn, "alice", "nope")
    with pytest.raises(auth.AuthError):
        auth.login(conn, "ghost", "pw")

    _row, token, expires = auth.login(conn, "alice", "pw")
    assert token.startswith("nest_")
    assert expires > db.now()
    assert auth.authenticate(conn, token)["username"] == "alice"
    assert auth.authenticate(conn, "nest_nope") is None
    assert auth.authenticate(conn, "") is None
    conn.close()


def test_session_expiry_and_revoke(config, monkeypatch):
    conn = db.open_db(config.home)
    user = auth.create_user(conn, "alice", "pw")
    token, _expires = auth.create_session(conn, user["id"], ttl_days=-1)
    assert auth.authenticate(conn, token) is None

    fresh, _ = auth.create_session(conn, user["id"])
    assert auth.authenticate(conn, fresh) is not None
    assert auth.revoke(conn, fresh) is True
    assert auth.authenticate(conn, fresh) is None
    assert auth.revoke(conn, fresh) is False
    conn.close()


def test_revoke_all_and_list_sessions(config):
    conn = db.open_db(config.home)
    user = auth.create_user(conn, "alice", "pw")
    auth.create_session(conn, user["id"])
    auth.create_session(conn, user["id"], kind="web")
    rows = auth.list_sessions(conn, user["id"])
    assert len(rows) == 2
    assert {row["kind"] for row in rows} == {"cli", "web"}
    assert auth.revoke_all(conn, user["id"]) == 2
    assert auth.list_sessions(conn, user["id"]) == []
    conn.close()


def test_change_password(config):
    conn = db.open_db(config.home)
    user = auth.create_user(conn, "alice", "old-pw")
    with pytest.raises(auth.AuthError):
        auth.change_password(conn, user["id"], "bad", "new-pw")
    auth.change_password(conn, user["id"], "old-pw", "new-pw")
    assert auth.login(conn, "alice", "new-pw")[0]["id"] == user["id"]
    with pytest.raises(auth.AuthError):
        auth.login(conn, "alice", "old-pw")
    conn.close()


def test_token_is_hashed_at_rest(config):
    conn = db.open_db(config.home)
    user = auth.create_user(conn, "alice", "pw")
    token, _expires = auth.create_session(conn, user["id"])
    stored = conn.execute("SELECT token_hash FROM sessions").fetchone()["token_hash"]
    assert stored != token
    assert stored == auth.token_hash(token)
    conn.close()
