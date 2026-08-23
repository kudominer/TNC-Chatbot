"""
member_tracker.py — Ghi lịch sử ra/vào server realtime vào member_events.

Bắt:
- on_member_join    → join
- on_member_remove  → leave (kiểm audit log để phân biệt kick)
- on_member_update  → roles_changed / nickname_changed
- on_member_ban     → ban
- on_member_unban   → unban

on_ready: backfill audit log (Discord giữ ~90 ngày) — upsert theo dedupe_key
nên chạy lại mỗi phiên vẫn không trùng.
"""
import asyncio
import json
import logging
from datetime import datetime, timedelta, timezone

import discord
from discord.ext import commands

from core.member_store import record_event

logger = logging.getLogger("bot.cogs.member_tracker")

AUDIT_BACKFILL_DAYS = 30       # quét audit log tối đa N ngày mỗi phiên
AUDIT_BACKFILL_LIMIT = 500     # cap số entry mỗi loại (chống guild lớn ngập DB)


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat()


class MemberTracker(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self._backfill_done = False

    # ───────────────────────── helpers ─────────────────────────

    async def _record(self, guild, user, event_type: str,
                      details: dict | None = None, when: datetime | None = None):
        """Ghi event qua to_thread — KHÔNG block event loop."""
        try:
            await asyncio.to_thread(
                record_event,
                str(guild.id), str(user.id),
                getattr(user, "display_name", None) or getattr(user, "name", "?"),
                event_type,
                details or {},
                _iso(when) if when else None,
            )
        except Exception as e:
            logger.warning("member_tracker ghi event %s lỗi: %s", event_type, e)

    async def _find_audit(self, guild: discord.Guild, action, target_id: int):
        """Tìm entry audit log mới nhất khớp target (để lấy lý do kick/ban...)."""
        try:
            async for entry in guild.audit_logs(limit=8, action=action):
                if entry.target and getattr(entry.target, "id", None) == target_id:
                    return entry
        except (discord.errors.Forbidden, Exception) as e:
            logger.debug("audit_logs không đọc được: %s", e)
        return None

    # ───────────────────────── listeners ─────────────────────────

    @commands.Cog.listener()
    async def on_member_join(self, member: discord.Member):
        guild = member.guild
        await self._record(guild, member, "join", {
            "account_created": _iso(member.created_at) if member.created_at else None,
            "bot": member.bot,
        })

    @commands.Cog.listener()
    async def on_member_remove(self, member: discord.Member):
        guild = member.guild
        # Phân biệt kick vs leave: nếu có entry kick cho member này trong ~15s gần đây
        entry = await self._find_audit(guild, discord.AuditLogAction.kick, member.id)
        if entry and entry.created_at and \
                (datetime.now(timezone.utc) - entry.created_at) < timedelta(seconds=60):
            await self._record(guild, member, "kick", {
                "reason": entry.reason,
                "by": str(entry.user) if entry.user else None,
            })
        else:
            await self._record(guild, member, "leave", {})

    @commands.Cog.listener()
    async def on_member_ban(self, guild: discord.Guild, user):
        entry = await self._find_audit(guild, discord.AuditLogAction.ban, user.id)
        await self._record(guild, user, "ban", {
            "reason": entry.reason if entry else None,
            "by": str(entry.user) if entry and entry.user else None,
        })

    @commands.Cog.listener()
    async def on_member_unban(self, guild: discord.Guild, user):
        await self._record(guild, user, "unban", {})

    @commands.Cog.listener()
    async def on_member_update(self, before: discord.Member, after: discord.Member):
        before_roles = {r.id for r in before.roles}
        after_roles = {r.id for r in after.roles}
        if before_roles != after_roles:
            added = [r.name for r in after.roles if r.id not in before_roles]
            removed = [r.name for r in before.roles if r.id not in after_roles]
            await self._record(after.guild, after, "roles_changed", {
                "added": added,
                "removed": removed,
                "roles_now": [r.name for r in after.roles if r.name != "@everyone"],
            })
        if before.display_name != after.display_name:
            await self._record(after.guild, after, "nickname_changed", {
                "old": before.display_name,
                "new": after.display_name,
            })

    # ───────────────────────── backfill ─────────────────────────

    @commands.Cog.listener()
    async def on_ready(self):
        if self._backfill_done:
            return
        self._backfill_done = True
        guild = self.bot.get_guild(int(__import__("os").getenv("DISCORD_GUILD_ID", "0"))) \
            or (self.bot.guilds[0] if self.bot.guilds else None)
        if not guild:
            return
        self.bot.loop.create_task(self._backfill_audit(guild))

    async def _backfill_audit(self, guild: discord.Guild):
        """Quét audit log (join/kick/ban ~90 ngày) → upsert member_events.

        dedupe_key = f"{action}:{user}:{ts}" nên chạy lại mỗi lần boot vẫn sạch.
        """
        since = datetime.now(timezone.utc) - timedelta(days=AUDIT_BACKFILL_DAYS)
        actions = [
            (discord.AuditLogAction.member_join, "join"),
            (discord.AuditLogAction.kick, "kick"),
            (discord.AuditLogAction.ban, "ban"),
            (discord.AuditLogAction.unban, "unban"),
        ]
        total = 0
        for action, etype in actions:
            count = 0
            try:
                async for entry in guild.audit_logs(limit=AUDIT_BACKFILL_LIMIT,
                                                    action=action):
                    if not entry.created_at or entry.created_at < since:
                        continue
                    target = entry.target
                    if target is None:
                        continue
                    details = {}
                    if entry.reason:
                        details["reason"] = entry.reason
                    if entry.user:
                        details["by"] = str(entry.user)
                    key = f"{etype}:{target.id}:{int(entry.created_at.timestamp())}"
                    try:
                        await asyncio.to_thread(
                            record_event,
                            str(guild.id), str(target.id),
                            getattr(target, "display_name", None)
                            or getattr(target, "name", "?"),
                            etype, details,
                            _iso(entry.created_at), key,
                        )
                        count += 1
                    except Exception as e:
                        logger.debug("backfill 1 entry lỗi: %s", e)
                total += count
                logger.info("[member_backfill] %s: %d events", etype, count)
            except discord.errors.Forbidden:
                logger.warning("[member_backfill] Không đủ quyền đọc audit log (%s). "
                               "Chỉ ghi realtime từ giờ.", etype)
                break
            except Exception as e:
                logger.warning("[member_backfill] Lỗi quét %s: %s", etype, e)
        logger.info("[member_backfill] Xong: tổng %d events.", total)


async def setup(bot: commands.Bot):
    await bot.add_cog(MemberTracker(bot))
