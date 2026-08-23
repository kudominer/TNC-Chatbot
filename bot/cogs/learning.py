"""
learning.py — Cog giúp bot tự nhớ user + học skill từ người dùng.

Lệnh:
- /remember <nội dung>        : bot lưu 1 fact vào memory (theo user)
- /teach <tiêu đề> <nội dung> : bot lưu kiến thức/skill (embedding Gemini → pgvector)
- /recall <từ khóa>           : tìm lại kiến thức đã học (semantic search, fallback LIKE)
- /forget                     : xoá toàn bộ hội thoại bot đã nhớ với bạn
- /my_memory                  : xem bot nhớ gì về bạn
"""
import asyncio
import discord
from discord import app_commands
from discord.ext import commands

import logging

from core.memory_store import (
    save_memory, get_memories, save_knowledge, search_knowledge, list_knowledge,
)
from core.member_store import forget_conversation
from core.gemini_embed import embed_text_sync

logger = logging.getLogger("bot.cogs.learning")


class LearningCog(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot

    # ----- /remember -----
    @app_commands.command(name="remember", description="Dạy bot 1 fact để nhớ về bạn")
    @app_commands.describe(content="Nội dung bot cần nhớ (vd: 'tôi chơi Axe build tank')")
    async def remember(self, interaction: discord.Interaction, content: str):
        await interaction.response.defer(ephemeral=True)
        uid = str(interaction.user.id)
        data, err = save_memory(uid, content, kind="fact")
        if err:
            await interaction.followup.send(f"❌ {err}", ephemeral=True)
            return
        await interaction.followup.send("✅ Đã ghi nhớ rồi! Từ giờ tao/mình sẽ nhớ điều này về bạn.", ephemeral=True)

    # ----- /teach -----
    @app_commands.command(name="teach", description="Dạy bot 1 skill / kiến thức")
    @app_commands.describe(title="Tiêu đề ngắn", body="Nội dung chi tiết")
    async def teach(self, interaction: discord.Interaction, title: str, body: str):
        await interaction.response.defer(ephemeral=True)
        # Tính embedding (Gemini text-embedding-004, 768 dims) qua thread riêng
        embedding = None
        try:
            embedding = await asyncio.to_thread(
                embed_text_sync, f"{title}\n{body}")
        except Exception as e:
            logger.warning("Tính embedding cho /teach lỗi: %s", e)

        data, err = save_knowledge(
            title, body, embedding=embedding,
            guild_id=str(interaction.guild_id) if interaction.guild else None)
        if err:
            await interaction.followup.send(f"❌ {err}", ephemeral=True)
            return

        if embedding:
            await interaction.followup.send(
                f"✅ Đã học **{title}** (có embedding — tìm kiếm thông minh đã bật)!", ephemeral=True)
        else:
            await interaction.followup.send(
                f"✅ Đã học **{title}** (không có API key embedding — tìm theo từ khoá).", ephemeral=True)

    # ----- /recall -----
    @app_commands.command(name="recall", description="Hỏi bot những gì nó đã được dạy")
    @app_commands.describe(keyword="Ý bạn cần tìm (càng tự nhiên càng tốt)")
    async def recall(self, interaction: discord.Interaction, keyword: str):
        await interaction.response.defer(ephemeral=True)

        # Ưu tiên semantic search nếu có embedding service
        matched: list[dict] = []
        try:
            emb = await asyncio.to_thread(embed_text_sync, keyword)
            if emb:
                matched = await asyncio.to_thread(search_knowledge, emb, None, 5)
                matched = [r for r in matched if r.get("similarity", 0) >= 0.35]
        except Exception as e:
            logger.warning("/recall semantic search lỗi: %s", e)

        # Fallback LIKE theo tiêu đề
        if not matched:
            rows = list_knowledge(limit=100)
            kw = keyword.lower()
            matched = [r for r in rows if kw in (r.get("title") or "").lower()]

        if not matched:
            await interaction.followup.send("🤔 Chưa học gì khớp cả. Dạy nó bằng /teach nhé!", ephemeral=True)
            return
        lines = []
        for r in matched[:5]:
            sim = r.get("similarity")
            score = f" ({sim:.0%} khớp)" if isinstance(sim, (int, float)) else ""
            lines.append(f"**{r.get('title')}**{score}")
        await interaction.followup.send("📚 Bot đã học:\n" + "\n".join(lines), ephemeral=True)

    # ----- /forget -----
    @app_commands.command(name="forget", description="Xoá toàn bộ hội thoại bot đã nhớ giữa bạn và bot")
    async def forget(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True)
        uid = str(interaction.user.id)
        err = await asyncio.to_thread(forget_conversation, uid)
        if err:
            await interaction.followup.send(f"❌ Lỗi xoá: {err}", ephemeral=True)
            return
        await interaction.followup.send("🧹 Đã quên hết hội thoại cũ của bạn với bot.", ephemeral=True)

    # ----- /my_memory -----
    @app_commands.command(name="my_memory", description="Xem bot nhớ gì về bạn")
    async def my_memory(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True)
        uid = str(interaction.user.id)
        rows = get_memories(uid, limit=30)
        if not rows:
            await interaction.followup.send("🤷 Chưa nhớ gì về bạn cả. Dùng /remember để dạy nó!", ephemeral=True)
            return
        lines = [f"• {r['content']}" for r in rows[:20]]
        await interaction.followup.send("🧠 Những gì tôi remember về bạn:\n" + "\n".join(lines), ephemeral=True)


async def setup(bot: commands.Bot):
    await bot.add_cog(LearningCog(bot))
