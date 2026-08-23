"""
member_store.py — Tầng dữ liệu cho "trí tuệ thành viên".

Bảng:
- member_events: lịch sử join/leave/kick/ban/đổi role (dedupe_key chống trùng khi backfill).
- user_profiles: hồ sơ tự xây mỗi member (sở thích, tính cách, thống kê hoạt động).
- user_chat_history: hội thoại riêng bot <-> từng user (dài hạn).

TẤT CẢ hàm ở đây là ĐỒNG BỘ (sync). Caller async BẮT BUỘC bọc asyncio.to_thread
— gọi trực tiếp trên event loop sẽ block toàn bộ bot (như vụ chat_history cũ).
"""
from __future__ import annotations

import json
import logging
from datetime import datetime, timezone
from typing import Optional

from .db import execute, safe_select

logger = logging.getLogger("bot.member_store")


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


# ─────────────────────────── MEMBER EVENTS ───────────────────────────

def record_event(guild_id: str, user_id: str, username: str,
                 event_type: str, details: Optional[dict] = None,
                 created_at: Optional[str] = None,
                 dedupe_key: Optional[str] = None) -> tuple[Optional[dict], Optional[str]]:
    """Ghi 1 sự kiện thành viên. dedupe_key giúp upsert an toàn khi backfill."""
    row = {
        "guild_id": str(guild_id),
        "user_id": str(user_id),
        "username": username or "",
        "event_type": event_type,
        "details": details or {},
        "created_at": created_at or _now_iso(),
    }
    if dedupe_key:
        row["dedupe_key"] = dedupe_key

    if dedupe_key:
        # upsert theo dedupe_key → backfill chạy lại vẫn không trùng
        _q = lambda client: client.table("member_events").upsert(
            row, on_conflict="dedupe_key")
        data, err = execute(_q)
    else:
        data, err = execute(lambda c: c.table("member_events").insert(row))

    data, err = execute(_q)
    if err:
        logger.warning("record_event(%s/%s) lỗi: %s", event_type, username, err)
    return data, err


def get_events(event_type: Optional[str] = None, user_id: Optional[str] = None,
               since: Optional[str] = None, until: Optional[str] = None,
               limit: int = 100) -> list[dict]:
    """Đọc member_events, mới nhất trước. since/until dạng ISO 8601."""
    rows: list[dict] = []
    try:
        def _q(client):
            q = client.table("member_events").select("*").order(
                "created_at", desc=True).limit(limit)
            if event_type:
                q = q.eq("event_type", event_type)
            if user_id:
                q = q.eq("user_id", str(user_id))
            if since:
                q = q.gte("created_at", since)
            if until:
                q = q.lte("created_at", until)
            return q

        resp, err = execute(_q)
        if not err and resp and resp.data:
            rows = resp.data
    except Exception as e:
        logger.warning("get_events lỗi: %s", e)
    return rows


def count_joins_since(since_iso: str) -> int:
    """Số người join từ mốc thời gian."""
    rows = get_events(event_type="join", since=since_iso, limit=1000)
    return len(rows)


# ─────────────────────────── USER PROFILES ───────────────────────────

def get_profile(user_id: str) -> Optional[dict]:
    d, err = safe_select("user_profiles", filters={"user_id": str(user_id)}, single=True)
    if err or not d:
        return None
    return d if isinstance(d, dict) else (d[0] if isinstance(d, list) and d else None)


def upsert_profile(user_id: str, **fields) -> Optional[str]:
    """Cập nhật/ tạo hồ sơ. Chỉ nhận cột hợp lệ."""
    allowed = {"display_name", "interests", "personality", "notes",
               "first_seen", "last_active", "message_count"}
    payload = {k: v for k, v in fields.items() if k in allowed}
    if not payload:
        return "no_fields"
    payload["user_id"] = str(user_id)
    payload["updated_at"] = _now_iso()

    _, err = execute(lambda c: c.table("user_profiles").upsert(payload))
    if err:
        logger.warning("upsert_profile(%s) lỗi: %s", user_id, err)
    return err


# ─────────────────────── USER CHAT HISTORY (bot <-> user) ───────────────────────

MAX_TURN_CHARS = 2000  # chặn tin nhắn khổng lồ phình DB


def save_turn(user_id: str, channel_id: Optional[str], role: str, content: str) -> None:
    """Lưu 1 lượt nói (role='user'|'assistant'). Fail âm thầm — không quan trọng bằng chat chính."""
    content = (content or "")[:MAX_TURN_CHARS]
    if not content.strip():
        return
    row = {
        "user_id": str(user_id),
        "channel_id": str(channel_id) if channel_id else None,
        "role": role,
        "content": content,
        "created_at": _now_iso(),
    }
    try:
        _, err = execute(lambda c: c.table("user_chat_history").insert(row))
        if err:
            logger.debug("save_turn lỗi: %s", err)
    except Exception as e:
        logger.debug("save_turn exception: %s", e)


def save_exchange(user_id: str, channel_id: Optional[str],
                  user_msg: str, bot_reply: str) -> None:
    """Lưu trọn 1 cặp hỏi-đáp (2 dòng)."""
    save_turn(user_id, channel_id, "user", user_msg)
    save_turn(user_id, channel_id, "assistant", bot_reply)


def get_conversation(user_id: str, limit: int = 10) -> str:
    """Nạp hội thoại gần nhất của user với bot, format sẵn để nhét vào prompt."""
    rows: list[dict] = []
    try:
        resp, err = execute(lambda c: c.table("user_chat_history")
                            .select("role,content,created_at")
                            .eq("user_id", str(user_id))
                            .order("created_at", desc=True)
                            .limit(limit))
        if not err and resp and resp.data:
            rows = list(reversed(resp.data))  # cũ -> mới
    except Exception as e:
        logger.warning("get_conversation lỗi: %s", e)

    if not rows:
        return ""
    lines = [f"{'Người dùng' if r['role'] == 'user' else 'Bot'}: {r['content']}"
             for r in rows]
    return "\n".join(lines)


def forget_conversation(user_id: str) -> Optional[str]:
    """Xoá toàn bộ hội thoại bot<->user (cho lệnh /forget)."""
    _, err = execute(lambda c: c.table("user_chat_history").delete().eq(
        "user_id", str(user_id)))
    return err


# ─────────────────────────── LAST SEEN / HOẠT ĐỘNG ───────────────────────────

def get_last_seen(user_id: str) -> Optional[str]:
    """Thời điểm user nhắn tin gần nhất (từ chat_history toàn server). None nếu không có."""
    try:
        resp, err = execute(lambda c: c.table("chat_history")
                            .select("created_at")
                            .eq("user_id", str(user_id))
                            .order("created_at", desc=True)
                            .limit(1))
        if not err and resp and resp.data:
            return resp.data[0].get("created_at")
    except Exception as e:
        logger.warning("get_last_seen lỗi: %s", e)
    return None


def count_user_messages(user_id: str, since: Optional[str] = None) -> int:
    """Tổng tin nhắn của user (tuỳ chọn trong khoảng since)."""
    try:
        def _q(client):
            q = client.table("chat_history").select("id", count="exact").eq(
                "user_id", str(user_id))
            if since:
                q = q.gte("created_at", since)
            return q

        resp, err = execute(_q)
        if not err and resp is not None:
            return getattr(resp, "count", 0) or 0
    except Exception as e:
        logger.warning("count_user_messages lỗi: %s", e)
    return 0


def top_chatters(since_iso: str, limit: int = 10) -> list[tuple[str, int]]:
    """Top người nói nhiều nhất từ mốc thời gian. Trả [(author_name, count)]."""
    out: list[tuple[str, int]] = []
    try:
        resp, err = execute(lambda c: c.rpc(
            "top_chatters", {"since": since_iso, "max_rows": limit}))
        if not err and resp and resp.data:
            for r in resp.data:
                out.append((r.get("author_name", "?"), r.get("cnt", 0)))
            return out
    except Exception:
        pass
    # Fallback: không có RPC → lấy tin mới nhất rồi đếm thủ công (giới hạn 1000 tin)
    try:
        resp, err = execute(lambda c: c.table("chat_history")
                            .select("author_name").gte("created_at", since_iso).limit(1000))
        if not err and resp and resp.data:
            counts: dict[str, int] = {}
            for r in resp.data:
                name = r.get("author_name") or "?"
                counts[name] = counts.get(name, 0) + 1
            out = sorted(counts.items(), key=lambda x: x[1], reverse=True)[:limit]
    except Exception as e:
        logger.warning("top_chatters fallback lỗi: %s", e)
    return out
