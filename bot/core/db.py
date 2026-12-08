"""
db.py — Supabase client wrapper chuẩn cho backend (bot).

Thiết kế:
- Lazy init: client chỉ tạo khi thực sự dùng (tránh crash lúc import nếu thiếu env).
- Retry với exponential backoff (mặc định 3 lần) cho mọi thao tác mạng.
- Timeout mặc định để không treo vô hạn.
- Structured logging qua module `logging` (không print).
- Fail rõ ràng: hàm helper trả về (data, error) thay vì raise ngầm.

Không bao giờ dùng anon key ở backend.
"""
from __future__ import annotations

import logging
import os
import threading
import time
from typing import Any, Callable, Optional, TypeVar

try:
    from supabase import Client, create_client
    from supabase.lib.client_options import ClientOptions
except ImportError:
    Client = Any  # type: ignore
    create_client = None  # type: ignore
    ClientOptions = None  # type: ignore

from .config import SUPABASE_URL, SUPABASE_KEY

logger = logging.getLogger("bot.db")

DEFAULT_RETRIES = 3
DEFAULT_BACKOFF = 0.5  # giây, nhân đôi mỗi lần
DEFAULT_TIMEOUT = 10.0  # giây — BẮT BUỘC gắn vào client, nếu không request treo vô hạn

T = TypeVar("T")


class DBError(Exception):
    """Lỗi tầng DB (sau khi đã retry hết số lần)."""


_client: Optional[Client] = None
_initialized = False
_thread_local = threading.local()

_TRANSPORT_ERROR_MARKERS = (
    "resource temporarily unavailable",
    "remoteprotocolerror",
    "readerror",
    "connecterror",
    "server disconnected",
    "connectionreseterror",
    "broken pipe",
    "eof occurred",
)


def _is_transport_error(exc: Exception) -> bool:
    text = f"{type(exc).__name__}: {exc}".lower()
    return any(marker in text for marker in _TRANSPORT_ERROR_MARKERS)


def _reset_thread_client() -> None:
    client = getattr(_thread_local, "client", None)
    _thread_local.client = None
    _thread_local.initialized = False
    if client is not None:
        try:
            postgrest = getattr(client, "postgrest", None)
            session = getattr(postgrest, "session", None)
            if session is not None and hasattr(session, "close"):
                session.close()
        except Exception:
            pass


def _create_client_instance() -> Optional[Client]:
    if not SUPABASE_URL or not SUPABASE_KEY:
        logger.warning("SUPABASE_URL/KEY chưa cấu hình — DB bị disable.")
        return None
    if create_client is None:
        logger.error("Thiếu thư viện supabase — pip install supabase.")
        return None
    try:
        options = ClientOptions(
            postgrest_client_timeout=DEFAULT_TIMEOUT,
            storage_client_timeout=DEFAULT_TIMEOUT,
        ) if ClientOptions else None
        return (create_client(SUPABASE_URL, SUPABASE_KEY, options)
                if options else create_client(SUPABASE_URL, SUPABASE_KEY))
    except TypeError:
        logger.warning("supabase cũ không hỗ trợ options — khởi tạo không timeout.")
        return create_client(SUPABASE_URL, SUPABASE_KEY)
    except Exception as exc:  # noqa: BLE001
        logger.exception("Không thể khởi tạo Supabase client: %s", exc)
        return None


def get_client() -> Optional[Client]:
    """Trả về Supabase client riêng theo từng thread (tránh lỗi Errno 11 đa luồng)."""
    if _client is not None:
        return _client
    if getattr(_thread_local, "initialized", False):
        return getattr(_thread_local, "client", None)
    client = _create_client_instance()
    _thread_local.client = client
    _thread_local.initialized = True
    return client


def _with_retry(fn: Callable[[], T], *, retries: int = DEFAULT_RETRIES,
               backoff: float = DEFAULT_BACKOFF) -> T:
    """Chạy fn, tự retry nếu raise. Raise DBError sau khi hết retries.

    Lưu ý: Dùng time.sleep() ngắn (0.3s max) để không block event loop quá lâu.
    Nếu cần retry dài hơn, nên dùng asyncio trong caller.
    """
    last_exc: Optional[Exception] = None
    for attempt in range(1, retries + 1):
        try:
            return fn()
        except Exception as exc:  # noqa: BLE001
            last_exc = exc
            if _is_transport_error(exc):
                _reset_thread_client()
            if attempt < retries:
                wait = min(backoff * (2 ** (attempt - 1)), 0.3)  # cap 0.3s để không block event loop
                logger.warning(
                    "DB call thất bại (lần %d/%d): %s — retry sau %.2fs",
                    attempt, retries, exc, wait,
                )
                time.sleep(wait)
            else:
                logger.warning("DB call thất bại (lần %d/%d): %s", attempt, retries, exc)
    raise DBError(f"DB call failed after {retries} attempts: {last_exc}")


# ── High-level helpers ──────────────────────────────────────────────────────

def safe_select(table: str, *, columns: str = "*",
                filters: Optional[dict] = None,
                single: bool = False) -> tuple[Optional[Any], Optional[str]]:
    """SELECT an toàn. Trả (data, error_msg). error_msg=None nếu OK."""
    if get_client() is None:
        return (None, "client_unavailable")

    def _run():
        client = get_client()
        if client is None:
            raise DBError("client_unavailable")
        query = client.table(table).select(columns)
        for k, v in (filters or {}).items():
            query = query.eq(k, v)
        if single:
            query = query.maybe_single()
        return query.execute()

    try:
        res = _with_retry(_run)
        if res is None:
            return (None, "query_returned_none")
        if getattr(res, "error", None):
            return (None, str(res.error))
        return (res.data, None)
    except DBError as e:
        return (None, str(e))
    except Exception as e:  # noqa: BLE001
        logger.exception("safe_select lỗi không mong đợi: %s", e)
        return (None, str(e))


def safe_upsert(table: str, row: dict, *,
                on_conflict: Optional[str] = None) -> Optional[str]:
    """UPSERT an toàn. Trả error_msg (None nếu OK)."""
    if get_client() is None:
        return "client_unavailable"

    def _run():
        client = get_client()
        if client is None:
            raise DBError("client_unavailable")
        return client.table(table).upsert(row).execute()

    try:
        res = _with_retry(_run)
        if res is None:
            return "query_returned_none"
        if getattr(res, "error", None):
            return str(res.error)
        return None
    except DBError as e:
        return str(e)
    except Exception as e:  # noqa: BLE001
        logger.exception("safe_upsert lỗi không mong đợi: %s", e)
        return str(e)


def safe_insert(table: str, row: dict) -> Optional[str]:
    if get_client() is None:
        return "client_unavailable"

    def _run():
        client = get_client()
        if client is None:
            raise DBError("client_unavailable")
        return client.table(table).insert(row).execute()

    try:
        res = _with_retry(_run)
        if res is None:
            return "query_returned_none"
        if getattr(res, "error", None):
            return str(res.error)
        return None
    except DBError as e:
        return str(e)
    except Exception as e:  # noqa: BLE001
        logger.exception("safe_insert lỗi không mong đợi: %s", e)
        return str(e)


def safe_update(table: str, row: dict, *,
                filters: dict) -> Optional[str]:
    if get_client() is None:
        return "client_unavailable"

    def _run():
        client = get_client()
        if client is None:
            raise DBError("client_unavailable")
        query = client.table(table).update(row)
        for k, v in filters.items():
            query = query.eq(k, v)
        return query.execute()

    try:
        res = _with_retry(_run)
        if res is None:
            return "query_returned_none"
        if getattr(res, "error", None):
            return str(res.error)
        return None
    except DBError as e:
        return str(e)
    except Exception as e:  # noqa: BLE001
        logger.exception("safe_update lỗi không mong đợi: %s", e)
        return str(e)


def execute(query_builder: Callable[[Client], Any]) -> tuple[Optional[Any], Optional[str]]:
    """Chạy 1 query builder (hàm nhận client → trả query object) với retry."""
    if get_client() is None:
        return (None, "client_unavailable")

    def _run():
        client = get_client()
        if client is None:
            raise DBError("client_unavailable")
        return query_builder(client).execute()

    try:
        res = _with_retry(_run)
        if res is None:
            return (None, "query_returned_none")
        if getattr(res, "error", None):
            return (None, str(res.error))
        return (res, None)
    except DBError as e:
        return (None, str(e))
    except Exception as e:  # noqa: BLE001
        logger.exception("execute lỗi không mong đợi: %s", e)
        return (None, str(e))

