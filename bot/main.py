import asyncio
from datetime import datetime, timezone
import hashlib
import json
import math
import os
import sys
import signal
import threading
import time
import traceback

print(f"🚀 [STARTUP] bot/main.py loaded. Python {sys.version}")

# python -m bot.main chạy từ repo root → cần thêm bot/ vào sys.path
# để import core.* và cogs.* hoạt động
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
print(f"🚀 [STARTUP] sys.path set. dir={os.path.dirname(os.path.abspath(__file__))}")

# Boot logger phải lên sóng sớm nhất có thể (chỉ cần os + urllib)
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "core"))
from core.boot_logger import boot_log  # noqa: E402

boot_log(f"Process start — Python {sys.version.split()[0]}, pid={os.getpid()}")

try:
    import discord
    from discord import app_commands
    from discord.ext import commands
    boot_log("discord.py imported OK")
except Exception as e:
    boot_log(f"Failed to import discord: {e}", "ERROR")
    traceback.print_exc()
    sys.exit(1)

try:
    from core.config import BOT_SESSION_ID, GUILD_ID, TOKEN
    from core.webserver import keep_alive
    from core.system_logger import SystemLogger
    from core.heartbeat import start as start_heartbeat
    from core.storage import load_json, save_json
    boot_log("core.* imported OK")
except Exception as e:
    boot_log(f"Failed to import core: {e}", "ERROR")
    traceback.print_exc()
    sys.exit(1)

# ==============================================================================
# TNC CHATBOT — AI Chat Only
# ==============================================================================
EXTENSIONS = [
    "cogs.chat_ai",
    "cogs.chat_logger",
    "cogs.learning",
    "cogs.item_albion",
    "cogs.wiki",
    "cogs.member_tracker",
    "cogs.weekly_report",
    "cogs.wow_lab",
]


COMMAND_SYNC_FILE = os.path.join(
    os.path.dirname(os.path.abspath(__file__)),
    "Storage",
    "tnc_chatbot_command_sync_v1.json",
)
STALE_COMPONENT_GRACE_SECONDS = 1.8


def _compute_command_signature(tree: app_commands.CommandTree, guild: discord.Object) -> tuple[str, int]:
    commands_list = tree.get_commands(guild=guild)
    serialized = []
    for cmd in commands_list:
        try:
            serialized.append(cmd.to_dict(tree))
        except TypeError:
            serialized.append(cmd.to_dict())
    serialized.sort(key=lambda item: (str(item.get("type", "")), str(item.get("name", ""))))
    raw = json.dumps(serialized, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest(), len(commands_list)


async def _sync_commands_if_needed(target_bot: commands.Bot, guild: discord.Object) -> bool:
    force_sync = os.getenv("FORCE_COMMAND_SYNC", "").strip().lower() in ("1", "true", "yes")
    signature, cmd_count = _compute_command_signature(target_bot.tree, guild)

    if not force_sync:
        try:
            cached = await asyncio.to_thread(load_json, COMMAND_SYNC_FILE, dict)
            if (
                isinstance(cached, dict)
                and str(cached.get("guild_id")) == str(guild.id)
                and cached.get("signature") == signature
            ):
                print(f"⚡ Slash commands không đổi ({cmd_count} lệnh) — bỏ qua tree.sync.")
                return False
        except Exception as exc:
            print(f"⚠️ Không đọc được cache chữ ký slash commands ({exc}) — sẽ sync bình thường.")

    synced = await target_bot.tree.sync(guild=guild)
    print(f"✅ Đã sync {len(synced)} slash commands vào guild!")
    try:
        await asyncio.to_thread(
            save_json,
            {
                "guild_id": str(guild.id),
                "signature": signature,
                "count": len(synced),
                "synced_at": datetime.now(timezone.utc).isoformat(),
            },
            COMMAND_SYNC_FILE,
        )
    except Exception as exc:
        print(f"⚠️ Không lưu được cache chữ ký slash commands: {exc}")
    return True


class TNCChatbot(commands.Bot):
    _watchdog_started: bool = False

    def __init__(self):
        intents = discord.Intents.all()
        super().__init__(command_prefix=["!", "."], intents=intents, help_command=None)
        self._gateway_disconnected_since: float | None = None
        self._health_metrics: dict = {
            "loop_lag_s": 0.0,
            "rx_age_s": None,
            "healthy": False,
            "soft_heals": 0,
        }

    async def setup_hook(self):
        boot_log("setup_hook bắt đầu — Discord login THÀNH CÔNG")
        # SystemLogger MUST start trước khi load cogs
        # để bắt được lỗi import/cog load
        SystemLogger.start(self)

        for extension in EXTENSIONS:
            try:
                await self.load_extension(extension)
            except Exception as e:
                print(f"❌ Failed to load {extension}: {e}")
                traceback.print_exc()

        guild = discord.Object(id=GUILD_ID)
        self.tree.copy_global_to(guild=guild)
        try:
            await _sync_commands_if_needed(self, guild)
        except Exception as e:
            # Sync fail (thường do rate-limit khi deploy liên tục) không được
            # giết bot — lệnh cũ trong guild vẫn hoạt động.
            print(f"⚠️ Sync slash commands thất bại (bot vẫn chạy): {e}")

        # Bật heartbeat đập tim lên Supabase
        start_heartbeat(self)


bot = TNCChatbot()


# ==============================================================================
# WATCHDOG 3 TẦNG + PHỤC HỒI 2 NẤC — TỰ ĐỘNG RESTART NẾU GATEWAY CHẾT QUÁ LÂU
# ==============================================================================
GATEWAY_DEAD_THRESHOLD = 180          # giây — Nấc 1: Soft Heal (hoặc restart nếu treo loop)
GATEWAY_HARD_RESTART_THRESHOLD = 300  # giây — Nấc 2: Hard Restart nếu Soft Heal không cứu được

_watchdog_stop = threading.Event()


@bot.tree.error
async def on_app_command_error(interaction: discord.Interaction, error: app_commands.AppCommandError):
    if isinstance(error, app_commands.CommandOnCooldown):
        msg = f"⏳ Lệnh đang hồi chiêu, vui lòng thử lại sau `{error.retry_after:.1f}s`."
    elif isinstance(error, app_commands.MissingPermissions):
        msg = "❌ Bạn không có đủ quyền để dùng lệnh này."
    elif isinstance(error, app_commands.CheckFailure):
        msg = "❌ Bạn không đáp ứng điều kiện sử dụng lệnh này."
    else:
        original = getattr(error, "original", error)
        cmd_name = getattr(getattr(interaction, "command", None), "qualified_name", "unknown")
        print(f"❌ [AppCommandError] /{cmd_name}: {type(original).__name__}: {original}")
        traceback.print_exception(type(original), original, original.__traceback__)
        msg = "⚠️ Đã xảy ra lỗi khi xử lý lệnh. Vui lòng thử lại sau giây lát."
    try:
        if interaction.response.is_done():
            await interaction.followup.send(msg, ephemeral=True)
        else:
            await interaction.response.send_message(msg, ephemeral=True)
    except Exception:
        pass


async def _handle_stale_component(
    interaction: discord.Interaction,
    grace_seconds: float = STALE_COMPONENT_GRACE_SECONDS,
) -> bool:
    await asyncio.sleep(grace_seconds)
    try:
        if interaction.response.is_done():
            return False
        await interaction.response.send_message(
            "⏳ Nút hoặc bảng tương tác này đã cũ/hết hạn sau lần cập nhật bot. "
            "Vui lòng dùng bảng mới nhất hoặc gọi lại lệnh tương ứng.",
            ephemeral=True,
        )
        return True
    except Exception:
        return False


@bot.event
async def on_interaction(interaction: discord.Interaction):
    if interaction.type == discord.InteractionType.component:
        asyncio.create_task(_handle_stale_component(interaction))


@bot.event
async def on_disconnect():
    if getattr(bot, "_gateway_disconnected_since", None) is None:
        bot._gateway_disconnected_since = time.monotonic()
        print("⚠️ [Watchdog] Mất kết nối gateway Discord. Bắt đầu đếm ngược tự phục hồi...")


@bot.event
async def on_connect():
    if getattr(bot, "_gateway_disconnected_since", None) is not None:
        bot._gateway_disconnected_since = None
        print("✅ [Watchdog] Đã kết nối lại gateway (connect). Hủy đếm ngược.")


@bot.event
async def on_resumed():
    bot._gateway_disconnected_since = None
    print("✅ [Watchdog] Đã kết nối lại gateway (resumed). Hủy đếm ngược.")


def _trigger_restart(reason: str) -> None:
    print(f"🔥 [Watchdog] {reason} — TỰ ĐỘNG RESTART!", flush=True)
    def _force_exit():
        time.sleep(10)
        os._exit(1)
    threading.Thread(target=_force_exit, name="watchdog-force-exit", daemon=True).start()
    os.kill(os.getpid(), signal.SIGTERM)


def _get_socket_rx_age(target_bot) -> float | None:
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
    return max(0.0, time.perf_counter() - max(timestamps))


def _attempt_soft_heal(target_bot) -> bool:
    ws = getattr(target_bot, "ws", None)
    loop = getattr(target_bot, "loop", None)
    if ws is None or loop is None or not hasattr(ws, "close"):
        return False
    try:
        print("🩺 [Watchdog] Thử Soft Heal (đóng & nối lại WebSocket Discord)...", flush=True)
        asyncio.run_coroutine_threadsafe(ws.close(code=4000), loop)
        return True
    except Exception as exc:
        print(f"⚠️ [Watchdog] Soft Heal không thực hiện được: {exc}", flush=True)
        return False


def _is_gateway_unhealthy(
    target_bot,
    *,
    rx_age_s: float | None = None,
    dead_threshold: float = GATEWAY_DEAD_THRESHOLD,
) -> bool:
    if getattr(target_bot, "_gateway_disconnected_since", None) is not None:
        return True
    try:
        if not target_bot.is_ready():
            return True
    except Exception:
        return True
    try:
        lat = target_bot.latency
        if not isinstance(lat, (int, float)) or not math.isfinite(lat):
            return True
    except Exception:
        return True
    if rx_age_s is not None and rx_age_s >= dead_threshold:
        return True
    return False


def _gateway_watchdog_thread():
    """Watchdog 3 tầng chạy ở OS thread RIÊNG — tự chữa lành 2 nấc (Soft Heal → Hard Restart)."""
    heartbeat_tick = {"t": time.monotonic()}
    gw_dead_since = None
    soft_heal_attempted = False
    metrics = getattr(bot, "_health_metrics", None)
    if not isinstance(metrics, dict):
        metrics = {"loop_lag_s": 0.0, "rx_age_s": None, "healthy": False, "soft_heals": 0}
        bot._health_metrics = metrics

    def _tick():
        heartbeat_tick["t"] = time.monotonic()

    while not _watchdog_stop.is_set():
        try:
            if bot.is_closed():
                break
            bot.loop.call_soon_threadsafe(_tick)
        except RuntimeError:
            break  # loop đã đóng
        if _watchdog_stop.wait(15):
            break
        now = time.monotonic()
        lag = max(0.0, now - heartbeat_tick["t"])
        rx_age = _get_socket_rx_age(bot)
        unhealthy = _is_gateway_unhealthy(bot, rx_age_s=rx_age, dead_threshold=GATEWAY_DEAD_THRESHOLD)

        metrics["loop_lag_s"] = round(lag, 2)
        metrics["rx_age_s"] = round(rx_age, 1) if rx_age is not None else None
        metrics["healthy"] = (not unhealthy) and (lag < 60.0)

        if lag >= GATEWAY_DEAD_THRESHOLD:
            _trigger_restart(f"Event loop treo {lag:.0f}s")
            return
        if unhealthy:
            if gw_dead_since is None:
                if rx_age is not None and rx_age >= GATEWAY_DEAD_THRESHOLD:
                    gw_dead_since = now - rx_age
                else:
                    gw_dead_since = getattr(bot, "_gateway_disconnected_since", None) or now
            dead_for = now - gw_dead_since
            if dead_for >= GATEWAY_DEAD_THRESHOLD and not soft_heal_attempted:
                soft_heal_attempted = True
                if _attempt_soft_heal(bot):
                    metrics["soft_heals"] = int(metrics.get("soft_heals", 0)) + 1
                    continue
            if dead_for >= GATEWAY_HARD_RESTART_THRESHOLD:
                _trigger_restart(f"Gateway Discord mất kết nối {dead_for:.0f}s")
                return
        else:
            gw_dead_since = None
            soft_heal_attempted = False


@bot.event
async def on_ready():
    bot._gateway_disconnected_since = None
    bot._health_metrics["healthy"] = True
    boot_log(f"on_ready — {bot.user} SẴN SÀNG, gateway hoạt động")
    print(f"✅ Chatbot đã hoạt động: {bot.user} | ID: {bot.user.id}")
    bot_name = os.getenv("BOT_NAME", "NDZ")
    print(f"✅ {bot_name} Chatbot v1.0 [AI Chat + Wiki + Items + Learning] Online! Session: {BOT_SESSION_ID}")
    # Khởi chạy watchdog ở thread riêng (chỉ 1 lần)
    if not getattr(bot, "_watchdog_started", False):
        bot._watchdog_started = True
        threading.Thread(target=_gateway_watchdog_thread,
                         name="gateway-watchdog", daemon=True).start()


if __name__ == "__main__":
    keep_alive(bot)
    boot_log("Đang gọi bot.run() — chờ Discord login...")
    try:
        bot.run(TOKEN)
    except BaseException as e:
        print(f"❌ [FATAL] bot.run() thất bại: {e!r}")
        traceback.print_exc()
        boot_log(f"bot.run() THẤT BẠI: {e!r}", "ERROR")
        # BẮT BUỘC hard-exit: thread Flask non-daemon sẽ giữ process sống
        # thành zombie (/health vẫn 200) → Render thấy healthy và KHÔNG BAO GIỜ
        # restart dù bot đã chết từ lâu. Exit code != 0 buộc Render restart.
        os._exit(1)
    # bot.run() trả về bình thường (shutdown sạch) cũng phải thoát,
    # tránh trở thành zombie như trên.
    boot_log("bot.run() đã kết thúc sạch — thoát process để Render restart.")
    os._exit(0)
