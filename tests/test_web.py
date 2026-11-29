import json

from conftest import call


def test_index_page_served(app):
    response = call(app, "GET", "/")
    assert response.status == 200
    body = response.body.decode("utf-8")
    assert "nest 控制台" in body
    assert "/api/v1/files" in body
    assert "manifest.webmanifest" in body
    assert "serviceWorker" in body


def test_manifest_and_icon(app):
    manifest = call(app, "GET", "/manifest.webmanifest")
    assert manifest.status == 200
    data = json.loads(manifest.body)
    assert data["short_name"] == "nest"
    assert data["display"] == "standalone"
    assert data["icons"][0]["src"] == "/icon.svg"

    icon = call(app, "GET", "/icon.svg")
    assert icon.status == 200
    assert b"<svg" in icon.body


def test_service_worker_served(app):
    response = call(app, "GET", "/sw.js")
    assert response.status == 200
    code = response.body.decode("utf-8")
    assert "nest-shell" in code
    assert "/api/" in code


def test_api_still_requires_token(app):
    response = call(app, "GET", "/api/v1/files")
    assert response.status == 401
