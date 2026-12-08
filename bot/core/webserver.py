import math
import os
import time
import threading
import urllib.request
from threading import Thread

from flask import Flask, jsonify

from .config import BOT_SESSION_ID

# ==============================================================================
# WEB SERVER FLASK (TREO BOT ONLINE TRÊN RENDER + HEALTH CHECK + SELF-PING)
# ==============================================================================
app = Flask("")
bot_instance = None

_STARTED_AT = time.monotonic()
_server_thread = None
_self_ping_thread = None
_self_ping_stop = threading.Event()
_state_lock = threading.Lock()

SELF_PING_INTERVAL = 240  # giây (4 phút)
SELF_PING_TIMEOUT = 10    # giây


def _resolve_self_ping_url() -> str | None:
    explicit = os.getenv("SELF_PING_URL", "").strip()
    if explicit:
        return explicit
    external_url = os.getenv("RENDER_EXTERNAL_URL", "").strip()
    if external_url:
        return f"{external_url.rstrip('/')}/health"
    hostname = os.getenv("RENDER_EXTERNAL_HOSTNAME", "").strip()
    if hostname:
        return f"https://{hostname}/health"
    return None


@app.route("/")
def home():
    try:
        current_dir = os.path.dirname(os.path.abspath(__file__))
        template_path = os.path.join(current_dir, "templates", "index.html")
        if os.path.exists(template_path):
            with open(template_path, "r", encoding="utf-8") as f:
                content = f.read()
            return content.replace("{{ session_id }}", str(BOT_SESSION_ID))
    except Exception as e:
        print(f"❌ Lỗi load web template: {e}")

    bot_name = os.getenv("BOT_NAME", "TNT")
    return f"🛡️ {bot_name} Chatbot v1.0 [AI Chat] Live! ID: {BOT_SESSION_ID}"


def _read_rx_age_s(target_bot) -> float | None:
    ws = getattr(target_bot, "ws", None)
    ka = getattr(ws, "_keep_alive", None) if ws is not None else None
    if ka is None:
        return None
    timestamps = [
        val
        for val in (getattr(ka, "_last_recv", None), getattr(ka, "_last_ack", None))
        if isinstance(val, (int, float)) and math.isfinite(val)
    ]
    if not timestamps:
        return None
    return round(max(0.0, time.perf_counter() - max(timestamps)), 1)


@app.route("/health", methods=["GET", "HEAD"])
def health():
    ready = False
    latency_ms = None
    rx_age_s = None
    loop_lag_s = 0.0
    soft_heals = 0
    disconnected = False

    if bot_instance is not None:
        try:
            ready = bool(bot_instance.is_ready())
        except Exception:
            ready = False
        try:
            lat = bot_instance.latency
            if isinstance(lat, (int, float)) and math.isfinite(lat):
                latency_ms = round(lat * 1000)
        except Exception:
            latency_ms = None

        disconnected = getattr(bot_instance, "_gateway_disconnected_since", None) is not None
        metrics = getattr(bot_instance, "_health_metrics", None)
        if isinstance(metrics, dict):
            if isinstance(metrics.get("loop_lag_s"), (int, float)):
                loop_lag_s = round(float(metrics["loop_lag_s"]), 2)
            soft_heals = int(metrics.get("soft_heals", 0) or 0)
            if isinstance(metrics.get("rx_age_s"), (int, float)):
                rx_age_s = round(float(metrics["rx_age_s"]), 1)

        live_rx = _read_rx_age_s(bot_instance)
        if live_rx is not None:
            rx_age_s = live_rx

    healthy = (
        ready
        and (not disconnected)
        and (latency_ms is not None)
        and (loop_lag_s < 60.0)
        and (rx_age_s is None or rx_age_s < 180.0)
    )

    payload = {
        "status": "ok",
        "healthy": healthy,
        "ready": ready,
        "latency_ms": latency_ms,
        "rx_age_s": rx_age_s,
        "loop_lag_s": loop_lag_s,
        "soft_heals": soft_heals,
        "uptime_s": round(time.monotonic() - _STARTED_AT, 1),
        "session_id": BOT_SESSION_ID,
    }
    resp = jsonify(payload)
    resp.headers["Cache-Control"] = "no-store"
    return resp, 200


def _run():
    port = int(os.getenv("PORT", "5000"))
    app.run(host="0.0.0.0", port=port, threaded=True, use_reloader=False)


@app.route("/api/webhook/reload", methods=["POST"])
def webhook_reload():
    global bot_instance
    if bot_instance:
        try:
            bot_instance.loop.call_soon_threadsafe(bot_instance.dispatch, "config_reload")
            return {"status": "success", "message": "Triggered config_reload event"}, 200
        except Exception as e:
            return {"status": "error", "message": str(e)}, 500
    return {"status": "error", "message": "Bot instance not found"}, 500


# ==============================================================================
# SELF-PING — giữ Render free tier không sleep (mỗi 4 phút)
# ==============================================================================
def _self_ping(stop_event: threading.Event | None = None, interval: float = SELF_PING_INTERVAL):
    """Gửi GET request đến chính nó mỗi 4 phút để Render không sleep."""
    url = _resolve_self_ping_url()
    if not url:
        return  # Chạy local thì không cần ping
    stopper = stop_event or _self_ping_stop
    print(f"🔄 [KeepAlive] Self-ping enabled: {url} mỗi {int(interval)}s")
    while not stopper.wait(interval):
        try:
            req = urllib.request.Request(
                url,
                method="GET",
                headers={"User-Agent": "TNC-Chatbot-SelfPing/1.0"},
            )
            with urllib.request.urlopen(req, timeout=SELF_PING_TIMEOUT):
                pass
        except Exception as e:
            print(f"⚠️ [KeepAlive] Self-ping failed ({url}): {e}")


def keep_alive(bot=None):
    global bot_instance, _server_thread, _self_ping_thread
    bot_instance = bot
    with _state_lock:
        if _server_thread is None or not _server_thread.is_alive():
            _server_thread = Thread(target=_run, name="flask-keepalive", daemon=True)
            _server_thread.start()
        if _self_ping_thread is None or not _self_ping_thread.is_alive():
            _self_ping_stop.clear()
            _self_ping_thread = threading.Thread(target=_self_ping, name="render-self-ping", daemon=True)
            _self_ping_thread.start()
