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


@app.route("/health", methods=["GET", "HEAD"])
def health():
    ready = False
    latency_ms = None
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

    payload = {
        "status": "ok",
        "ready": ready,
        "latency_ms": latency_ms,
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
