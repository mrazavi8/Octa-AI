import datetime
import logging
from collections import defaultdict

import httpx

from config import ADMIN_USER_ID, clean_env

logger = logging.getLogger(__name__)

UPSTASH_URL = clean_env("UPSTASH_REDIS_REST_URL").rstrip("/")
UPSTASH_TOKEN = clean_env("UPSTASH_REDIS_REST_TOKEN")
ANNOUNCEMENT_ID = clean_env("ANNOUNCEMENT_ID", "music_v1")

TEHRAN_TZ = datetime.timezone(datetime.timedelta(hours=3, minutes=30))
USERS_KEY = "octa:users"

# پشتیبان موقت در RAM در صورت تنظیم‌نشدن یا اختلال لحظه‌ای Redis
_mem_users: set[int] = set()
_mem_daily_usage: dict[tuple[int, str, str], int] = defaultdict(int)
_mem_announced: set[tuple[str, int]] = set()
_redis_last_ok: bool | None = None


def is_redis_configured() -> bool:
    return bool(UPSTASH_URL and UPSTASH_TOKEN)


def _today_tehran() -> str:
    return datetime.datetime.now(TEHRAN_TZ).date().isoformat()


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
        async with httpx.AsyncClient(timeout=8.0) as client:
            resp = await client.post(UPSTASH_URL, headers=headers, json=list(args))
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
    """ثبت دائمی آیدی کاربر برای ارسال همگانی"""
    if not user_id:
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


async def mark_announcement_seen(user_id: int) -> None:
    """ثبت این‌که کاربر اعلان فعلی را دیده است (مثلاً هنگام اجرای /start)"""
    if not ANNOUNCEMENT_ID or not user_id:
        return
    _mem_announced.add((ANNOUNCEMENT_ID, user_id))
    await _redis_cmd("SADD", f"octa:ann:{ANNOUNCEMENT_ID}", str(user_id))


async def claim_announcement(user_id: int) -> bool:
    """اگر کاربر هنوز اعلان نسخه فعلی را ندیده باشد، ثبت می‌کند و True برمی‌گرداند"""
    if not ANNOUNCEMENT_ID or not user_id:
        return False
    mem_key = (ANNOUNCEMENT_ID, user_id)
    if mem_key in _mem_announced:
        return False

    res = await _redis_cmd("SADD", f"octa:ann:{ANNOUNCEMENT_ID}", str(user_id))
    _mem_announced.add(mem_key)
    if res is not None:
        return int(res) == 1
    return True


async def check_and_increment_quota(user_id: int, feature: str, limit: int) -> tuple[bool, int]:
    """بررسی و کسر دائمی سهمیه روزانه بر اساس ساعت تهران (مدیر ربات معاف است)"""
    if ADMIN_USER_ID and user_id == ADMIN_USER_ID:
        return True, 999

    today = _today_tehran()
    redis_key = f"octa:quota:{feature}:{today}:{user_id}"

    new_val = await _redis_cmd("INCR", redis_key)
    if isinstance(new_val, int):
        if new_val == 1:
            await _redis_cmd("EXPIRE", redis_key, 172800)  # حذف خودکار پس از ۴۸ ساعت
        if new_val > limit:
            await _redis_cmd("DECR", redis_key)
            return False, 0
        return True, max(0, limit - new_val)

    # پشتیبان RAM در صورت در دسترس نبودن Redis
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
