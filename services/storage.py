import datetime
import json
import logging
from collections import defaultdict, deque

import httpx

from config import ADMIN_USER_ID, MAX_HISTORY, clean_env

logger = logging.getLogger(__name__)

UPSTASH_URL = clean_env("UPSTASH_REDIS_REST_URL").rstrip("/")
UPSTASH_TOKEN = clean_env("UPSTASH_REDIS_REST_TOKEN")

TEHRAN_TZ = datetime.timezone(datetime.timedelta(hours=3, minutes=30))
USERS_KEY = "octa:users"
HISTORY_TTL_SECONDS = 7 * 86400  # نگهداری حافظه چت هر کاربر تا ۷ روز پس از آخرین پیام

# کش پرسرعت در RAM و پشتیبان در صورت اختلال لحظه‌ای Redis
_mem_users: set[int] = set()
_mem_daily_usage: dict[tuple[int, str, str], int] = defaultdict(int)
_mem_histories: dict[int, deque] = {}
_loaded_histories: set[int] = set()
_redis_last_ok: bool | None = None
_redis_http: httpx.AsyncClient | None = None


def is_redis_configured() -> bool:
    return bool(UPSTASH_URL and UPSTASH_TOKEN)


def _today_tehran() -> str:
    return datetime.datetime.now(TEHRAN_TZ).date().isoformat()


def _get_redis_http() -> httpx.AsyncClient:
    """کلاینت پایدار Keep-Alive برای کاهش زمان ارتباط با Upstash Redis"""
    global _redis_http
    if _redis_http is None or _redis_http.is_closed:
        _redis_http = httpx.AsyncClient(
            timeout=httpx.Timeout(8.0, connect=4.0),
            limits=httpx.Limits(max_keepalive_connections=10, max_connections=20),
        )
    return _redis_http


async def _redis_cmd(*args):
    """ارسال مستقیم دستور به Upstash Redis REST API بدون نیاز به کتابخانه اضافی"""
    global _redis_last_ok
    if not is_redis_configured():
        return None
    headers = {
        "Authorization": f"Bearer {UPSTASH_TOKEN}",
        "Content-Type": "application/json",
    }
    try:
        resp = await _get_redis_http().post(UPSTASH_URL, headers=headers, json=list(args))
        resp.raise_for_status()
        data = resp.json()
        if isinstance(data, dict) and data.get("error"):
            raise RuntimeError(data["error"])
        _redis_last_ok = True
        return data.get("result")
    except Exception as exc:
        _redis_last_ok = False
        logger.warning("Upstash Redis command %s failed: %s", args[0] if args else "?", exc)
        return None


def get_storage_status() -> str:
    if not is_redis_configured():
        return "⚪ حافظه موقت RAM (Upstash تنظیم نشده)"
    if _redis_last_ok is False:
        return "⚠️ Upstash تنظیم شده اما در آخرین تلاش خطا داد (Fallback به RAM)"
    return "✅ متصل به Upstash Redis (دائمی)"


async def register_user(user_id: int) -> None:
    """ثبت دائمی آیدی کاربر برای ارسال همگانی (فقط یک‌بار در هر نشست بدون تأخیر تکراری)"""
    if not user_id or user_id in _mem_users:
        return
    _mem_users.add(user_id)
    await _redis_cmd("SADD", USERS_KEY, str(user_id))


async def remove_user(user_id: int) -> None:
    """حذف کاربری که ربات را بلاک کرده از لیست ارسال همگانی"""
    _mem_users.discard(user_id)
    await _redis_cmd("SREM", USERS_KEY, str(user_id))


async def get_all_users() -> list[int]:
    """دریافت لیست کامل آیدی کاربران ثبت‌شده"""
    users: set[int] = set(_mem_users)
    res = await _redis_cmd("SMEMBERS", USERS_KEY)
    if isinstance(res, list):
        for item in res:
            try:
                users.add(int(item))
            except (TypeError, ValueError):
                pass
    return sorted(users)


async def get_users_count() -> int:
    """شمارش کل کاربران ثبت‌شده"""
    res = await _redis_cmd("SCARD", USERS_KEY)
    if isinstance(res, int):
        return max(res, len(_mem_users))
    return len(_mem_users)


def _prune_mem_histories() -> None:
    """جلوگیری از رشد بی‌رویه حافظه RAM در تعداد کاربران بالا"""
    if len(_mem_histories) > 2000:
        oldest_uid = next(iter(_mem_histories))
        _mem_histories.pop(oldest_uid, None)
        _loaded_histories.discard(oldest_uid)


async def load_user_history(user_id: int) -> deque:
    """بارگذاری حافظه گفت‌وگو تا سقف MAX_HISTORY (فقط اولین بار از Redis و سپس از کش RAM)"""
    if user_id in _loaded_histories and user_id in _mem_histories:
        return _mem_histories[user_id]

    _prune_mem_histories()
    dq: deque = _mem_histories.get(user_id) or deque(maxlen=MAX_HISTORY)
    _mem_histories[user_id] = dq
    _loaded_histories.add(user_id)

    raw = await _redis_cmd("GET", f"octa:hist:{user_id}")
    if isinstance(raw, str) and raw.strip():
        try:
            items = json.loads(raw)
            if isinstance(items, list):
                restored = deque(maxlen=MAX_HISTORY)
                for item in items[-MAX_HISTORY:]:
                    if (
                        isinstance(item, dict)
                        and item.get("role") in ("user", "assistant")
                        and isinstance(item.get("content"), str)
                    ):
                        restored.append({"role": item["role"], "content": item["content"]})
                _mem_histories[user_id] = restored
                return restored
        except Exception as exc:
            logger.warning("Failed to parse Redis history for %s: %s", user_id, exc)
    return dq


async def save_user_history(user_id: int, items: list[dict]) -> None:
    """ذخیره دائمی تاریخچه گفت‌وگو در Upstash Redis در پس‌زمینه"""
    if not user_id or not is_redis_configured():
        return
    compact = []
    for item in items[-MAX_HISTORY:]:
        role = item.get("role")
        content = item.get("content")
        if role in ("user", "assistant") and isinstance(content, str):
            limit = 2500 if role == "user" else 3500
            compact.append({"role": role, "content": content[:limit]})
    payload = json.dumps(compact, ensure_ascii=False)
    await _redis_cmd("SET", f"octa:hist:{user_id}", payload, "EX", HISTORY_TTL_SECONDS)


async def clear_user_history(user_id: int) -> None:
    """پاک کردن کامل حافظه گفت‌وگوی کاربر از RAM و Upstash Redis"""
    if not user_id:
        return
    _mem_histories[user_id] = deque(maxlen=MAX_HISTORY)
    _loaded_histories.add(user_id)
    await _redis_cmd("DEL", f"octa:hist:{user_id}")


async def check_and_increment_quota(user_id: int, feature: str, limit: int) -> tuple[bool, int]:
    """بررسی و کسر دائمی سهمیه روزانه بر اساس ساعت تهران (مدیر ربات معاف است)"""
    if ADMIN_USER_ID and user_id == ADMIN_USER_ID:
        return True, 999

    today = _today_tehran()
    redis_key = f"octa:quota:{feature}:{today}:{user_id}"

    new_val = await _redis_cmd("INCR", redis_key)
    if isinstance(new_val, int):
        if new_val == 1:
            await _redis_cmd("EXPIRE", redis_key, 172800)
        if new_val > limit:
            await _redis_cmd("DECR", redis_key)
            return False, 0
        return True, max(0, limit - new_val)

    if len(_mem_daily_usage) > 4000:
        for k in [k for k in _mem_daily_usage if k[2] != today]:
            _mem_daily_usage.pop(k, None)
    key = (user_id, feature, today)
    if _mem_daily_usage[key] >= limit:
        return False, 0
    _mem_daily_usage[key] += 1
    return True, limit - _mem_daily_usage[key]


async def refund_quota(user_id: int, feature: str) -> None:
    """بازگرداندن سهمیه کاربر در صورت خطای سرور"""
    if ADMIN_USER_ID and user_id == ADMIN_USER_ID:
        return

    today = _today_tehran()
    redis_key = f"octa:quota:{feature}:{today}:{user_id}"

    res = await _redis_cmd("DECR", redis_key)
    if isinstance(res, int):
        if res < 0:
            await _redis_cmd("SET", redis_key, 0, "EX", 172800)
        return

    key = (user_id, feature, today)
    if _mem_daily_usage[key] > 0:
        _mem_daily_usage[key] -= 1

# END_OF_STORAGE_FILE
