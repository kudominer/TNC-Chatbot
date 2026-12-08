"""Regression tests for TNC-Chatbot anti-sleep keepalive, watchdog, and DB thread-safety."""
from concurrent.futures import ThreadPoolExecutor
import os
import sys
from types import SimpleNamespace

BOT_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "bot")
if BOT_DIR not in sys.path:
    sys.path.insert(0, BOT_DIR)

import main as bot_main  # noqa: E402
from core import db, webserver  # noqa: E402


def test_chatbot_health_reports_readiness_and_nan(monkeypatch):
    client = webserver.app.test_client()
    monkeypatch.setattr(
        webserver,
        "bot_instance",
        SimpleNamespace(is_ready=lambda: True, latency=0.088),
    )
    resp = client.get("/health")
    assert resp.status_code == 200
    assert resp.headers.get("Cache-Control") == "no-store"
    data = resp.get_json()
    assert data["status"] == "ok"
    assert data["ready"] is True
    assert data["latency_ms"] == 88

    monkeypatch.setattr(
        webserver,
        "bot_instance",
        SimpleNamespace(is_ready=lambda: False, latency=float("nan")),
    )
    data_nan = client.get("/health").get_json()
    assert data_nan["ready"] is False
    assert data_nan["latency_ms"] is None


def test_chatbot_watchdog_detects_nan_and_disconnect():
    healthy = SimpleNamespace(is_ready=lambda: True, latency=0.1, _gateway_disconnected_since=None)
    assert bot_main._is_gateway_unhealthy(healthy) is False

    nan_bot = SimpleNamespace(is_ready=lambda: True, latency=float("nan"), _gateway_disconnected_since=None)
    assert bot_main._is_gateway_unhealthy(nan_bot) is True

    disc_bot = SimpleNamespace(is_ready=lambda: True, latency=0.1, _gateway_disconnected_since=123.0)
    assert bot_main._is_gateway_unhealthy(disc_bot) is True


def test_chatbot_db_isolates_clients_per_thread(monkeypatch):
    monkeypatch.setattr(db, "_client", None)
    created = []

    def fake_create():
        obj = object()
        created.append(obj)
        return obj

    monkeypatch.setattr(db, "_create_client_instance", fake_create)

    def worker():
        db._reset_thread_client()
        c1 = db.get_client()
        c2 = db.get_client()
        assert c1 is c2
        return c1

    with ThreadPoolExecutor(max_workers=2) as pool:
        f1 = pool.submit(worker)
        f2 = pool.submit(worker)
        assert f1.result(timeout=2) is not f2.result(timeout=2)
    assert len(created) == 2


def test_chatbot_health_and_watchdog_detect_half_open_zombie(monkeypatch):
    import time

    now_pc = time.perf_counter()
    zombie_bot = SimpleNamespace(
        is_ready=lambda: True,
        latency=0.1,
        _gateway_disconnected_since=None,
        _health_metrics={"loop_lag_s": 0.01, "soft_heals": 0},
        ws=SimpleNamespace(_keep_alive=SimpleNamespace(_last_recv=now_pc - 220.0, _last_ack=now_pc - 220.0)),
    )
    rx_age = bot_main._get_socket_rx_age(zombie_bot)
    assert rx_age is not None and rx_age >= 219.0
    assert bot_main._is_gateway_unhealthy(zombie_bot, rx_age_s=rx_age) is True

    monkeypatch.setattr(webserver, "bot_instance", zombie_bot)
    data = webserver.app.test_client().get("/health").get_json()
    assert data["ready"] is True
    assert data["healthy"] is False
    assert data["rx_age_s"] >= 219.0
