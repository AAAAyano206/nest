"""限流、熔断与 SLO。"""

import time

import pytest

from nest import circuit, ratelimit, slo

from conftest import call, payload_of


def test_token_bucket_limits_per_key():
    limiter = ratelimit.Limiter(2, 1)
    assert limiter.allow("a")[0] is True
    assert limiter.allow("a")[0] is True
    allowed, wait = limiter.allow("a")
    assert allowed is False and wait > 0
    assert limiter.allow("b")[0] is True


def test_rate_limited_request_gets_429(app, account):
    app.limiter = ratelimit.Limiter(3, 60)
    token = account["token"]
    for _ in range(3):
        assert call(app, "GET", "/api/v1/me", token=token).status == 200
    response = call(app, "GET", "/api/v1/me", token=token)
    assert response.status == 429
    assert payload_of(response)["error"]["code"] == "rate_limited"
    assert "Retry-After" in response.headers


def test_breaker_opens_and_recovers():
    breaker = circuit.CircuitBreaker("db", threshold=3, reset_timeout=0.2)

    def boom():
        raise RuntimeError("down")

    for _ in range(3):
        with pytest.raises(RuntimeError):
            breaker.call(boom)
    assert breaker.snapshot()["state"] == circuit.OPEN
    with pytest.raises(circuit.CircuitOpen):
        breaker.call(lambda: "ok")

    time.sleep(0.25)
    assert breaker.call(lambda: "ok") == "ok"
    assert breaker.snapshot()["state"] == circuit.CLOSED


def test_breaker_half_open_failure_reopens():
    breaker = circuit.CircuitBreaker("net", threshold=1, reset_timeout=0.1)
    with pytest.raises(RuntimeError):
        breaker.call(lambda: (_ for _ in ()).throw(RuntimeError("x")))
    time.sleep(0.15)
    with pytest.raises(RuntimeError):
        breaker.call(lambda: (_ for _ in ()).throw(RuntimeError("still down")))
    assert breaker.snapshot()["state"] == circuit.OPEN
    assert breaker.snapshot()["trips"] >= 2


def test_histogram_percentiles():
    hist = slo.Histogram()
    for value in (3, 4, 8, 20, 60, 120, 400):
        hist.record(value)
    hist.record(900, ok=False)
    snap = hist.snapshot()
    assert snap["requests"] == 8
    assert snap["errors"] == 1
    assert snap["availability"] == 0.875
    assert 10 <= snap["p50_ms"] <= 50
    assert snap["p95_ms"] >= 500


def test_slo_endpoint_reports(app, account):
    slo.reset()
    for _ in range(4):
        assert call(app, "GET", "/api/v1/health").status == 200
    body = payload_of(call(app, "GET", "/api/v1/slo", token=account["token"]))
    assert body["requests"] >= 1
    assert body["availability"] == 1.0
    assert "rate_limit" in body and "circuits" in body
    assert body["p50_ms"] >= 0


def test_parse_rate_rejects_junk():
    with pytest.raises(ValueError):
        ratelimit.parse_rate("abc")
    assert ratelimit.parse_rate("100/60") == (100.0, 60.0)
    assert ratelimit.parse_rate("50") == (50.0, 1.0)


def test_sync_uses_breaker_for_remote(tmp_path):
    from nest import sync

    class Broken:
        base_url = "http://broken"

        def __init__(self):
            self.calls = 0

        def changes(self, **kwargs):
            self.calls += 1
            raise RuntimeError("network down")

    client = Broken()
    sync.BREAKERS.pop("http://broken", None)
    root = tmp_path / "dir"
    root.mkdir()
    (root / "a.txt").write_text("hi", encoding="utf-8")
    state = tmp_path / "state.json"

    for _ in range(5):
        with pytest.raises(RuntimeError):
            sync.sync(client, root, state, host="test")
    with pytest.raises(circuit.CircuitOpen):
        sync.sync(client, root, state, host="test")
    assert client.calls == 5
    sync.BREAKERS.pop("http://broken", None)
