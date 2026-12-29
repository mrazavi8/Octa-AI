import asyncio
import datetime
import json
import logging
from collections import OrderedDict, defaultdict, deque
from typing import Any

import httpx

from config import ADMIN_USER_ID, GUEST_MODE_ENABLED, MAX_HISTORY, clean_env

logger = logging.getLogger(__name__)

UPSTASH_URL = clean_env("UPSTASH_REDIS_REST_URL").rstrip("/")
UPSTASH_TOKEN = clean_env("UPSTASH_REDIS_REST_TOKEN")

TEHRAN_TZ = datetime.timezone(datetime.timedelta(hours=3, minutes=30))
USERS_KEY = "octa:users"
HISTORY_TTL_SECONDS = 7 * 86400  # نگهداری حافظه چت هر کاربر تا ۷ روز پس از آخرین پیام
MAX_MEM_HISTORIES = 2000
MAX_MEM_USERS = 10000

# کش پرسرعت LRU در RAM و پشتیبان در صورت اختلال لحظه‌ای Redis
_mem_users: OrderedDict[int, None] = OrderedDict()
_synced_users: OrderedDict[int, None] = OrderedDict()
_mem_daily_usage: dict[tuple[int, str, str], int] = defaultdict(int)
_mem_histories: OrderedDict[int, deque] = OrderedDict()
_loaded_histories: set[int] = set()
_user_locks: OrderedDict[int, asyncio.Lock] = OrderedDict()
_redis_last_ok: bool | None = None
_redis_http: httpx.AsyncClient | None = None
_redis_loop_id: int | None = None


def is_redis_configured() -> bool:
    return bool(UPSTASH_URL and UPSTASH_TOKEN)


def _today_tehran() -> str:
    return datetime.datetime.now(TEHRAN_TZ).date().isoformat()


def _get_redis_http() -> httpx.AsyncClient:
    """کلاینت پایدار Keep-Alive برای کاهش زمان ارتباط با Upstash Redis"""
    global _redis_http, _redis_loop_id
    loop_id = id(asyncio.get_running_loop())
    if _redis_http is None or _redis_http.is_closed or _redis_loop_id != loop_id:
        _redis_http = httpx.AsyncClient(
            timeout=httpx.Timeout(8.0, connect=4.0),
            limits=httpx.Limits(max_keepalive_connections=10, max_connections=20),
        )
        _redis_loop_id = loop_id
    return _redis_http


async def close_storage_http() -> None:
    global _redis_http, _redis_loop_id
    if _redis_http and not _redis_http.is_closed:
        try:
            await _redis_http.aclose()
        except Exception:
            pass
    _redis_http = None
    _redis_loop_id = None


def get_user_history_lock(user_id: int) -> asyncio.Lock:
    """قفل سبک به ازای هر کاربر برای جلوگیری از Race Condition در ذخیره تاریخچه"""
    lock = _user_locks.get(user_id)
    if lock is not None:
        _user_locks.move_to_end(user_id)
        return lock
    lock = asyncio.Lock()
    _user_locks[user_id] = lock
    while len(_user_locks) > MAX_MEM_HISTORIES:
        old_uid, old_lock = next(iter(_user_locks.items()))
        if old_lock.locked():
            break
        _user_locks.pop(old_uid, None)
    return lock


async def _redis_cmd_status(*args) -> tuple[bool, Any]:
    """ارسال دستور به Upstash Redis REST API با Retry آنی و تفکیک قطعی نبود کلید از خطای شبکه"""
    global _redis_last_ok
    if not is_redis_configured():
        return False, None
    headers = {
        "Authorization": f"Bearer {UPSTASH_TOKEN}",
        "Content-Type": "application/json",
    }
    cmd_name = args[0] if args else "?"
    for attempt in range(2):
        try:
            resp = await _get_redis_http().post(UPSTASH_URL, headers=headers, json=list(args))
            if resp.status_code >= 500 and attempt == 0:
                await asyncio.sleep(0.15)
                continue
            resp.raise_for_status()
            data = resp.json()
            if isinstance(data, dict) and data.get("error"):
                raise RuntimeError(data["error"])
            _redis_last_ok = True
            return True, (data.get("result") if isinstance(data, dict) else None)
        except (httpx.RemoteProtocolError, httpx.ReadError, httpx.ConnectError, httpx.TimeoutException) as exc:
            if attempt == 0:
                await asyncio.sleep(0.15)
                continue
            _redis_last_ok = False
            logger.warning("Upstash Redis command %s transient failure: %s", cmd_name, exc)
            return False, None
        except Exception as exc:
            _redis_last_ok = False
            logger.warning("Upstash Redis command %s failed: %s", cmd_name, exc)
            return False, None
    _redis_last_ok = False
    return False, None


async def _redis_cmd(*args):
    _, res = await _redis_cmd_status(*args)
    return res


def get_storage_status() -> str:
    if not is_redis_configured():
        return "⚪ حافظه موقت RAM (Upstash تنظیم نشده)"
    if _redis_last_ok is False:
        return "⚠️ Upstash تنظیم شده اما در آخرین تلاش خطا داد (Fallback به RAM)"
    return "✅ متصل به Upstash Redis (دائمی)"


async def register_user(user_id: int) -> None:
    """ثبت دائمی آیدی کاربر برای ارسال همگانی (تلاش مجدد خودکار در صورت خطای لحظه‌ای SADD)"""
    if not user_id:
        return
    if user_id in _synced_users:
        _synced_users.move_to_end(user_id)
        if user_id in _mem_users:
            _mem_users.move_to_end(user_id)
        return

    _mem_users[user_id] = None
    _mem_users.move_to_end(user_id)
    while len(_mem_users) > MAX_MEM_USERS:
        _mem_users.popitem(last=False)

    if not is_redis_configured():
        _synced_users[user_id] = None
        while len(_synced_users) > MAX_MEM_USERS:
            _synced_users.popitem(last=False)
        return

    ok, _ = await _redis_cmd_status("SADD", USERS_KEY, str(user_id))
    if ok:
        _synced_users[user_id] = None
        _synced_users.move_to_end(user_id)
        while len(_synced_users) > MAX_MEM_USERS:
            _synced_users.popitem(last=False)


async def remove_user(user_id: int) -> None:
    """حذف کاربری که ربات را بلاک کرده از لیست ارسال همگانی"""
    _mem_users.pop(user_id, None)
    _synced_users.pop(user_id, None)
    await _redis_cmd_status("SREM", USERS_KEY, str(user_id))


async def get_all_users() -> list[int]:
    """دریافت لیست کامل آیدی کاربران ثبت‌شده"""
    users: set[int] = set(_mem_users.keys())
    ok, res = await _redis_cmd_status("SMEMBERS", USERS_KEY)
    if ok and isinstance(res, list):
        for item in res:
            try:
                users.add(int(item))
            except (TypeError, ValueError):
                pass
    return sorted(users)


async def get_users_count() -> int:
    """شمارش کل کاربران ثبت‌شده"""
    ok, res = await _redis_cmd_status("SCARD", USERS_KEY)
    if ok and isinstance(res, int):
        return max(res, len(_mem_users))
    return len(_mem_users)


def _prune_mem_histories() -> None:
    """حفظ سیاست LRU واقعی و جلوگیری از رشد بی‌رویه حافظه RAM"""
    while len(_mem_histories) > MAX_MEM_HISTORIES:
        oldest_uid, _ = _mem_histories.popitem(last=False)
        _loaded_histories.discard(oldest_uid)


async def load_user_history(user_id: int) -> deque:
    """
    بارگذاری ایمن حافظه گفت‌وگو تا سقف MAX_HISTORY:
    - فقط در صورت پاسخ موفق Redis (ok=True) کاربر وارد _loaded_histories می‌شود؛
      بنابراین خطای لحظه‌ای شبکه هرگز باعث بازنویسی و پاک‌شدن تاریخچه ۷ روزه کاربر نمی‌شود.
    """
    if user_id in _loaded_histories and user_id in _mem_histories:
        _mem_histories.move_to_end(user_id)
        return _mem_histories[user_id]

    async with get_user_history_lock(user_id):
        if user_id in _loaded_histories and user_id in _mem_histories:
            _mem_histories.move_to_end(user_id)
            return _mem_histories[user_id]

        dq: deque = _mem_histories.get(user_id) or deque(maxlen=MAX_HISTORY)
        _mem_histories[user_id] = dq
        _mem_histories.move_to_end(user_id)
        _prune_mem_histories()

        if not is_redis_configured():
            _loaded_histories.add(user_id)
            return dq

        ok, raw = await _redis_cmd_status("GET", f"octa:hist:{user_id}")
        if not ok:
            # خطای موقت Redis: تاریخچه محلی موقت را برگردان ولی _loaded_histories را علامت نزن
            return dq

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
                    _mem_histories.move_to_end(user_id)
                    _loaded_histories.add(user_id)
                    return restored
            except Exception as exc:
                logger.warning("Failed to parse Redis history for %s: %s", user_id, exc)
                # فایل JSON خراب است اما اتصال سالم بود؛ اجازه ذخیره تاریخچه تازه بده
                _loaded_histories.add(user_id)
                return dq

        # کلید تاریخچه واقعاً در Redis وجود نداشت (کاربر جدید یا منقضی‌شده)
        _loaded_histories.add(user_id)
        return dq


async def save_user_history(user_id: int, items: list[dict]) -> None:
    """ذخیره دائمی و ایمن تاریخچه گفت‌وگو در Upstash Redis (فقط پس از بارگذاری معتبر تاریخچه)"""
    if not user_id or not is_redis_configured():
        return
    async with get_user_history_lock(user_id):
        if user_id not in _loaded_histories:
            logger.debug("Skipping Redis history overwrite for %s until initial load succeeds.", user_id)
            return
        snapshot = list(items)[-MAX_HISTORY:]
        compact = []
        for item in snapshot:
            role = item.get("role")
            content = item.get("content")
            if role in ("user", "assistant") and isinstance(content, str):
                limit = 2500 if role == "user" else 3500
                compact.append({"role": role, "content": content[:limit]})
        payload = json.dumps(compact, ensure_ascii=False)
        await _redis_cmd_status("SET", f"octa:hist:{user_id}", payload, "EX", HISTORY_TTL_SECONDS)


async def clear_user_history(user_id: int) -> None:
    """پاک کردن کامل حافظه گفت‌وگوی کاربر از RAM و Upstash Redis"""
    if not user_id:
        return
    async with get_user_history_lock(user_id):
        _mem_histories[user_id] = deque(maxlen=MAX_HISTORY)
        _mem_histories.move_to_end(user_id)
        _loaded_histories.add(user_id)
        _prune_mem_histories()
        await _redis_cmd_status("DEL", f"octa:hist:{user_id}")


async def check_and_increment_quota(user_id: int, feature: str, limit: int) -> tuple[bool, int]:
    """بررسی و کسر دائمی سهمیه روزانه بر اساس ساعت تهران (مدیر ربات معاف است)"""
    if ADMIN_USER_ID and user_id == ADMIN_USER_ID:
        return True, 999

    today = _today_tehran()
    redis_key = f"octa:quota:{feature}:{today}:{user_id}"

    ok, new_val = await _redis_cmd_status("INCR", redis_key)
    if ok and isinstance(new_val, int):
        if new_val == 1:
            await _redis_cmd_status("EXPIRE", redis_key, 172800)
        if new_val > limit:
            await _redis_cmd_status("DECR", redis_key)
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

    ok, res = await _redis_cmd_status("DECR", redis_key)
    if ok and isinstance(res, int):
        if res < 0:
            await _redis_cmd_status("SET", redis_key, 0, "EX", 172800)
        return

    key = (user_id, feature, today)
    if _mem_daily_usage[key] > 0:
        _mem_daily_usage[key] -= 1


# ==============================================================================
# کش محتوامحور ویس‌های تکراری (RAM + Redis) + محدودیت روزانه پیام راهنما + تنظیم Latency
# ==============================================================================
TTS_CACHE_TTL_SECONDS = 30 * 86400  # نگهداری ۳۰ روزه کش ویس‌های تکراری در Redis
MAX_MEM_TTS_CACHE = 2000
MAX_MEM_TIP_USERS = 5000

TTS_LATENCY_REDIS_KEY = "octa:tts_latency"
VALID_TTS_LATENCIES = ("normal", "balanced", "low")

_mem_tts_cache: OrderedDict[str, str] = OrderedDict()
_mem_voice_tip_date: OrderedDict[int, str] = OrderedDict()

_env_tts_lat = clean_env("FISH_AUDIO_LATENCY", "normal").lower()
_tts_latency_mode: str = _env_tts_lat if _env_tts_lat in VALID_TTS_LATENCIES else "normal"
_tts_latency_loaded: bool = False
_tts_latency_lock: asyncio.Lock | None = None
_tts_latency_lock_loop_id: int | None = None


def _get_tts_latency_lock() -> asyncio.Lock:
    global _tts_latency_lock, _tts_latency_lock_loop_id
    loop_id = id(asyncio.get_running_loop())
    if _tts_latency_lock is None or _tts_latency_lock_loop_id != loop_id:
        _tts_latency_lock = asyncio.Lock()
        _tts_latency_lock_loop_id = loop_id
    return _tts_latency_lock


async def get_tts_cache_file_id(cache_key: str) -> str | None:
    """جستجوی سریع file_id ویس تکراری (ابتدا RAM با تأخیر 0ms و سپس Upstash Redis)"""
    if not cache_key:
        return None
    if cache_key in _mem_tts_cache:
        _mem_tts_cache.move_to_end(cache_key)
        return _mem_tts_cache[cache_key]

    ok, raw = await _redis_cmd_status("GET", f"octa:tts_cache:{cache_key}")
    if ok and isinstance(raw, str) and raw.strip():
        fid = raw.strip()
        _mem_tts_cache[cache_key] = fid
        _mem_tts_cache.move_to_end(cache_key)
        while len(_mem_tts_cache) > MAX_MEM_TTS_CACHE:
            _mem_tts_cache.popitem(last=False)
        return fid
    return None


async def save_tts_cache_file_id(cache_key: str, file_id: str) -> None:
    """ذخیره file_id ویس در RAM و Redis برای ارسال آنی پیام‌های تکراری"""
    if not cache_key or not file_id:
        return
    _mem_tts_cache[cache_key] = file_id
    _mem_tts_cache.move_to_end(cache_key)
    while len(_mem_tts_cache) > MAX_MEM_TTS_CACHE:
        _mem_tts_cache.popitem(last=False)
    await _redis_cmd_status("SET", f"octa:tts_cache:{cache_key}", file_id, "EX", TTS_CACHE_TTL_SECONDS)


async def delete_tts_cache_file_id(cache_key: str) -> None:
    """حذف خودکار کش در صورت منقضی شدن file_id سمت تلگرام"""
    if not cache_key:
        return
    _mem_tts_cache.pop(cache_key, None)
    await _redis_cmd_status("DEL", f"octa:tts_cache:{cache_key}")


async def should_show_voice_tip_today(user_id: int) -> bool:
    """بررسی و ثبت اتمیک نمایش راهنمای تغییر صدا (حداکثر روزی ۱ بار به وقت تهران)"""
    if not user_id:
        return False
    today = _today_tehran()
    if _mem_voice_tip_date.get(user_id) == today:
        _mem_voice_tip_date.move_to_end(user_id)
        return False

    # ثبت اتمیک در Redis (در صورت وجود قبلی، None برمی‌گرداند و راهنما تکرار نمی‌شود)
    if is_redis_configured():
        ok, res = await _redis_cmd_status(
            "SET", f"octa:tts_tip:{today}:{user_id}", "1", "NX", "EX", 90000
        )
        if ok:
            _mem_voice_tip_date[user_id] = today
            _mem_voice_tip_date.move_to_end(user_id)
            while len(_mem_voice_tip_date) > MAX_MEM_TIP_USERS:
                _mem_voice_tip_date.popitem(last=False)
            return res == "OK"

    # پشتیبان RAM در صورت اختلال لحظه‌ای Redis
    _mem_voice_tip_date[user_id] = today
    _mem_voice_tip_date.move_to_end(user_id)
    while len(_mem_voice_tip_date) > MAX_MEM_TIP_USERS:
        _mem_voice_tip_date.popitem(last=False)
    return True


async def ensure_tts_latency_loaded() -> str:
    """بارگذاری یک‌باره تنظیم latency از Redis پس از استارت ربات"""
    global _tts_latency_loaded, _tts_latency_mode
    if _tts_latency_loaded:
        return _tts_latency_mode
    if not is_redis_configured():
        _tts_latency_loaded = True
        return _tts_latency_mode

    async with _get_tts_latency_lock():
        if _tts_latency_loaded:
            return _tts_latency_mode
        ok, raw = await _redis_cmd_status("GET", TTS_LATENCY_REDIS_KEY)
        if not ok:
            return _tts_latency_mode
        if isinstance(raw, str) and raw.strip().lower() in VALID_TTS_LATENCIES:
            _tts_latency_mode = raw.strip().lower()
        _tts_latency_loaded = True
        return _tts_latency_mode


def get_tts_latency() -> str:
    return _tts_latency_mode


def tts_latency_label(mode: str | None = None) -> str:
    m = (mode or _tts_latency_mode).lower()
    labels = {
        "normal": "کیفیت حداکثر (normal)",
        "balanced": "متعادل و سریع (balanced)",
        "low": "حداکثر سرعت (low)",
    }
    return labels.get(m, m)


async def cycle_tts_latency() -> tuple[str, bool]:
    """جابه‌جایی چرخشی بین normal -> balanced -> low و ذخیره دائمی در Redis"""
    global _tts_latency_mode, _tts_latency_loaded
    await ensure_tts_latency_loaded()
    idx = VALID_TTS_LATENCIES.index(_tts_latency_mode) if _tts_latency_mode in VALID_TTS_LATENCIES else 0
    _tts_latency_mode = VALID_TTS_LATENCIES[(idx + 1) % len(VALID_TTS_LATENCIES)]
    _tts_latency_loaded = True
    ok, _ = await _redis_cmd_status("SET", TTS_LATENCY_REDIS_KEY, _tts_latency_mode)
    return _tts_latency_mode, ok


# ==============================================================================
# تنظیم زنده روشن/خاموش Guest Mode (ذخیره دائمی در Redis)
# ==============================================================================
GUEST_MODE_REDIS_KEY = "octa:guest_mode"
_guest_mode_enabled: bool = GUEST_MODE_ENABLED
_guest_mode_loaded: bool = False
_guest_mode_lock: asyncio.Lock | None = None
_guest_mode_lock_loop_id: int | None = None


def _get_guest_mode_lock() -> asyncio.Lock:
    global _guest_mode_lock, _guest_mode_lock_loop_id
    loop_id = id(asyncio.get_running_loop())
    if _guest_mode_lock is None or _guest_mode_lock_loop_id != loop_id:
        _guest_mode_lock = asyncio.Lock()
        _guest_mode_lock_loop_id = loop_id
    return _guest_mode_lock


async def ensure_guest_mode_loaded() -> bool:
    global _guest_mode_loaded, _guest_mode_enabled
    if _guest_mode_loaded:
        return _guest_mode_enabled
    if not is_redis_configured():
        _guest_mode_loaded = True
        return _guest_mode_enabled

    async with _get_guest_mode_lock():
        if _guest_mode_loaded:
            return _guest_mode_enabled
        ok, raw = await _redis_cmd_status("GET", GUEST_MODE_REDIS_KEY)
        if not ok:
            return _guest_mode_enabled
        if isinstance(raw, str) and raw.strip() in ("0", "1"):
            _guest_mode_enabled = raw.strip() == "1"
        _guest_mode_loaded = True
        return _guest_mode_enabled


def is_guest_mode_enabled() -> bool:
    return _guest_mode_enabled


async def toggle_guest_mode() -> tuple[bool, bool]:
    global _guest_mode_enabled, _guest_mode_loaded
    await ensure_guest_mode_loaded()
    _guest_mode_enabled = not _guest_mode_enabled
    _guest_mode_loaded = True
    ok, _ = await _redis_cmd_status("SET", GUEST_MODE_REDIS_KEY, "1" if _guest_mode_enabled else "0")
    return _guest_mode_enabled, ok

# END_OF_STORAGE_FILE
