"""
weekly_report.py â€” BÃ¡o cÃ¡o hoáº¡t Ä‘á»™ng guild tá»± Ä‘á»™ng, gá»­i 20h Chá»§ Nháº­t (giá» VN).

Ná»™i dung: top chatter, member join/leave/kick/ban, Ä‘Æ¡n apply.
KÃªnh Ä‘est: ai_config.report_channel_id (set qua /aichat set_report_channel),
fallback: kÃªnh chá»©a "log"/"bot"/"general" trong guild.
"""
import asyncio
import logging
from datetime import datetime, timedelta, timezone

import discord
from discord.ext import commands, tasks

from core.database import execute
from core.member_store import top_chatters, get_events
from core.storage import load_json, save_json

logger = logging.getLogger("bot.cogs.weekly_report")

VN_TZ = timezone(timedelta(hours=7))
REPORT_DAY = 6      # Chá»§ Nháº­t (weekday 6)
REPORT_HOUR = 20    # 20h VN


class WeeklyReport(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self.weekly_tick.start()

    def cog_unload(self):
        self.weekly_tick.cancel()

    @tasks.loop(minutes=30)
    async def weekly_tick(self):
        now = datetime.now(VN_TZ)
        if now.weekday() != REPORT_DAY or now.hour != REPORT_HOUR:
            return
        week_key = now.strftime("%G-W%V")
        data = load_json("tnc_weekly_report_v1", dict)
        if not isinstance(data, dict):
            data = {}
        if data.get("last") == week_key:
            return  # Ä‘Ã£ gá»­i tuáº§n nÃ y
        data["last"] = week_key
        save_json(data, "tnc_weekly_report_v1")
        await self._send_report()

    @weekly_tick.before_loop
    async def before_tick(self):
        await self.bot.wait_until_ready()

    async def _resolve_channel(self, guild: discord.Guild) -> discord.TextChannel | None:
        # Æ¯u tiÃªn ai_config.report_channel_id (Supabase)
        try:
            resp, err = await asyncio.to_thread(
                execute,
                lambda c: c.table("ai_config").select("report_channel_id").eq(
                    "guild_id", "default").limit(1))
            rid = None
            if not err and resp and resp.data:
                rid = resp.data[0].get("report_channel_id")
            if rid:
                ch = guild.get_channel(int(rid))
                if isinstance(ch, discord.TextChannel):
                    return ch
        except Exception as e:
            logger.debug("resolve report channel tá»« ai_config lá»—i: %s", e)

        for name_kw in ("chatbot-log", "bot-log", "botlog", "general"):
            ch = discord.utils.find(
                lambda c: name_kw in c.name.lower(), guild.text_channels)
            if ch and ch.permissions_for(guild.me).send_messages:
                return ch
        return None

    async def _send_report(self):
        guild = self.bot.guilds[0] if self.bot.guilds else None
        if not guild:
            return
        channel = await self._resolve_channel(guild)
        if not channel:
            logger.warning("[weekly_report] KhÃ´ng tÃ¬m tháº¥y kÃªnh Ä‘dest.")
            return

        since = (datetime.now(timezone.utc) - timedelta(days=7)).isoformat()
        top = await asyncio.to_thread(top_chatters, since, 10)
        joins = await asyncio.to_thread(get_events, "join", None, since, None, 200)
        leaves = await asyncio.to_thread(get_events, "leave", None, since, None, 200)
        kicks = await asyncio.to_thread(get_events, "kick", None, since, None, 100)
        bans = await asyncio.to_thread(get_events, "ban", None, since, None, 100)

        embed = discord.Embed(
            title="ðŸ“Š **BÃ¡o cÃ¡o Guild TNC â€” 7 ngÃ y qua**",
            color=discord.Color.gold(),
            description=f"Tuáº§n report: {datetime.now(VN_TZ).strftime('%d/%m/%Y')}",
        )
        if top:
            medals = ["ðŸ¥‡", "ðŸ¥ˆ", "ðŸ¥‰"]
            lines = []
            for i, (name, cnt) in enumerate(top[:5]):
                prefix = medals[i] if i < 3 else f"**{i+1}.**"
                lines.append(f"{prefix} {name} â€” {cnt} tin")
            embed.add_field(name="ðŸ—£ï¸ Top chatter", value="\n".join(lines), inline=False)

        join_names = [e.get("username", "?") for e in joins]
        embed.add_field(
            name=f"ðŸ“¥ Member má»›i ({len(joins)})",
            value=", ".join(join_names[:15]) + ("..." if len(join_names) > 15 else "") or "â€”",
            inline=True)
        embed.add_field(name="ðŸ“¤ Rá»i server", value=str(len(leaves)), inline=True)
        embed.add_field(name="ðŸ”¨ Kick/Ban", value=f"{len(kicks)}/{len(bans)}", inline=True)

        if joins:
            days_list = []
            for e in joins[:8]:
                ts = (e.get("created_at") or "")[:16].replace("T", " ")
                days_list.append(f"â€¢ {e.get('username','?')} ({ts})")
            embed.add_field(name="ðŸ†• Chi tiáº¿t member má»›i",
                            value="\n".join(days_list), inline=False)

        embed.set_footer(text="TNC Chatbot â€” auto report má»—i Chá»§ Nháº­t 20h")
        try:
            await channel.send(embed=embed)
            logger.info("[weekly_report] ÄÃ£ gá»­i bÃ¡o cÃ¡o tuáº§n vÃ o #%s", channel.name)
        except Exception as e:
            logger.warning("[weekly_report] Gá»­i bÃ¡o cÃ¡o lá»—i: %s", e)


async def setup(bot: commands.Bot):
    await bot.add_cog(WeeklyReport(bot))
