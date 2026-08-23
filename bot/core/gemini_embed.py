"""
gemini_embed.py — Tính embedding bằng Gemini (text-embedding-004, 768 chiều).

Dùng cho:
- /teach: nhúng kiến thức user dạy → pgvector semantic search
- chat_ai: nhúng câu hỏi → tìm knowledge liên quan

Hàm sync dùng urllib (không phụ thuộc aiohttp) — caller async bọc to_thread.
"""
from __future__ import annotations

import json
import logging
import urllib.request
from typing import Optional

from .config import GEMINI_API_KEY

logger = logging.getLogger("bot.gemini_embed")

EMBED_MODEL = "text-embedding-004"
EMBED_DIMS = 768


def embed_text_sync(text: str) -> Optional[list[float]]:
    """Trả list 768 float, hoặc None nếu thiếu key / lỗi."""
    if not GEMINI_API_KEY or not (text or "").strip():
        return None
    url = (f"https://generativelanguage.googleapis.com/v1beta/models/"
           f"{EMBED_MODEL}:embedContent")
    payload = {
        "model": f"models/{EMBED_MODEL}",
        "content": {"parts": [{"text": text[:8000]}]},
    }
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "x-goog-api-key": GEMINI_API_KEY,
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:  # noqa: S310 — URL hardcode Google
            data = json.loads(resp.read().decode("utf-8"))
            values = data.get("embedding", {}).get("values")
            if values and len(values) == EMBED_DIMS:
                return values
            logger.warning("Embedding trả sai số chiều: %s",
                           len(values) if values else None)
    except Exception as e:
        logger.warning("embed_text lỗi: %s", e)
    return None
