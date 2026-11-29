import json

import pytest

from nest import auth, db
from nest.api import App, serve_in_thread
from nest.client import NestClient
from nest.config import Config


@pytest.fixture()
def config(tmp_path):
    return Config(home=tmp_path / "home").ensure()


@pytest.fixture()
def app(config):
    db.open_db(config.home).close()
    return App(config)


@pytest.fixture()
def account(config):
    conn = db.open_db(config.home)
    user = auth.create_user(conn, "alice", "secret123", role="admin")
    token, _expires = auth.create_session(conn, user["id"])
    conn.close()
    return {"id": user["id"], "username": "alice", "token": token}


@pytest.fixture()
def server(config):
    config.port = 0
    db.open_db(config.home).close()
    httpd, thread = serve_in_thread(config)
    base = "http://127.0.0.1:%d" % httpd.server_address[1]
    try:
        yield base
    finally:
        httpd.shutdown()
        httpd.server_close()


@pytest.fixture()
def client(server, account):
    return NestClient(server, token=account["token"])


def call(app, method, path, token="", body=None, headers=None):
    """直接戳 App.dispatch，绕过 socket，方便断言错误码。"""

    merged = {"content-type": "application/json"}
    if headers:
        merged.update(headers)
    if token:
        merged["authorization"] = "Bearer " + token
    if isinstance(body, (bytes, bytearray)):
        payload = bytes(body)
    elif body is None:
        payload = b""
    else:
        payload = json.dumps(body, ensure_ascii=False).encode("utf-8")
    return app.dispatch(method, path, merged, payload)


def payload_of(response):
    return json.loads(response.body.decode("utf-8")) if response.body else None
