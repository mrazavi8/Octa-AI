"""
ماژول کلاینت اتصال @AIOctabot به میکروسرویس Octa-Downloader (Worker API).

نسخه کامل و بهینه‌شده برای معماری Serverless:
- پاسخ آنی و ایمن (_safe_answer) به تمام دکمه‌های شیشه‌ای پیش از هر فراخوانی شبکه (رفع کرش Query is too old)
- کش LRU محلی (url_hash -> canonical_url) در RAM برای جلوگیری از بیدار کردن بی‌دلیل کانتینر Serverless در ریپلای‌ها
- تحویل یکپارچه mp3_ready هم در مسیر مستقیم و هم در Fallback پس از شکست کش file_id
- بیدار کردن خودکار Serverless (/health) در خطاهای اتصال، 502/503/504 و ReadTimeout اندپوینت‌های سبک
- حذف نوشتن یتیم کش سوشال/موزیک روی Core Redis (حفظ سهمیه ۵۰۰ هزار دستوری نود اصلی)
- اجرای ایمن تمام تسک‌های پس‌زمینه با _fire_bg بدون هشدار Task exception was never retrieved
- دکمه هوشمند ۳ مرحله‌ای «❌ موزیک اشتباه بود؟» متصل به POST /api/music_retry و استخراج تنبل کپشن (Lazy Caption)
"""

from __future__ import annotations

import asyncio
import html
import json
import logging
import os
import re
import time
import uuid
from collections import OrderedDict
from typing import Any, Dict, List, Optional, Set, Tuple
from urllib.parse import urlparse

import httpx
from telegram import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InputMediaPhoto,
    InputMediaVideo,
    Message,
    Update,
)
from telegram.constants import ChatAction, ParseMode
from telegram.error import BadRequest, TelegramError
from telegram.ext import ContextTypes

log = logging.getLogger("aioctabot.social_worker")

try:
    import h2  # noqa: F401

    _HTTP2_AVAILABLE = True
except ImportError:
    _HTTP2_AVAILABLE = False


# =========================================================
# ۱. تنظیمات اتصال، ادمین‌ها، آستانه هوشمند موزیک و الگوهای تشخیص
# =========================================================

BOT_TAG = "main"
SMART_MUSIC_MAX_DURATION_SEC = 90
MAX_MUSIC_RETRIES = 3
MAX_URL_HASH_CACHE = 500

MUSIC_EXHAUSTED_MESSAGE = (
    "نتونستم موزیک دقیق این ویدیو رو پیدا کنم 🎧\n"
    "لطفاً یک تیکه ۵ تا ۱۰ ثانیه‌ای واضح از خود آهنگ بفرست یا چند کلمه از شعرش رو بنویس تا دقیق‌تر برات پیداش کنم."
)

DEFAULT_CREDIT_SETTINGS: Dict[str, Any] = {
    "daily_credits": 4,
    "cost_720": 1,
    "cost_1080": 2,
    "cost_long_mp3": 1,
    "mp3_free_max_min": 20,
    "max_mp3_min": 90,
    "max_720_min": 25,
    "max_720_mb": 180,
    "max_1080_min": 15,
    "max_1080_mb": 250,
}

SOCIAL_URL_RE = re.compile(
    r"(https?://(?:www\.|m\.|mobile\.|vt\.|vm\.|d\.)?"
    r"(?:instagram\.com|instagr\.am|ddinstagram\.com|kkinstagram\.com|vxinstagram\.com|"
    r"eeinstagram\.com|zzinstagram\.com|"
    r"tiktok\.com|youtube\.com|youtu\.be|x\.com|twitter\.com|fxtwitter\.com|vxtwitter\.com|"
    r"pin\.it|pinterest\.com|aparat\.com|reddit\.com|redd\.it|facebook\.com|fb\.watch|"
    r"threads\.net|threads\.com|soundcloud\.com|vimeo\.com|dailymotion\.com|twitch\.tv)"
    r"[^\s<>\"'\)\]]+)",
    re.IGNORECASE,
)

MUSIC_INTENT_RE = re.compile(
    r"(آهنگ|اهنگ|موزیک|موزیك|موسيقى|موسیقی|ترانه|اسمش\s*چیه|اسم\s*آهنگ|اسم\s*اهنگ|"
    r"آهنگشو|اهنگشو|آهنگش|اهنگش|شزم|شازم|shazam|song|music|track)",
    re.IGNORECASE,
)

_http_client: Optional[httpx.AsyncClient] = None
_http_loop_id: Optional[int] = None
_cancelled_jobs: Dict[str, float] = {}
_active_callback_users: Set[int] = set()
_url_hash_cache: OrderedDict[str, str] = OrderedDict()


def _clean_env_val(name: str, default: str = "") -> str:
    val = os.getenv(name, default).strip()
    if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
        val = val[1:-1].strip()
    return val


def _fire_bg(coro: Any) -> None:
    """اجرای ایمن تسک پس‌زمینه بدون هشدار Task exception was never retrieved."""
    task = asyncio.create_task(coro)
    task.add_done_callback(lambda t: t.exception() if not t.cancelled() and t.exception() else None)


def _cache_url_hash(url_hash: str, url: str) -> None:
    h = (url_hash or "").strip()
    u = (url or "").strip()
    if not h or not u:
        return
    _url_hash_cache[h] = u
    _url_hash_cache.move_to_end(h)
    while len(_url_hash_cache) > MAX_URL_HASH_CACHE:
        _url_hash_cache.popitem(last=False)


def _get_cached_url_hash(url_hash: str) -> Optional[str]:
    h = (url_hash or "").strip()
    if not h or h not in _url_hash_cache:
        return None
    _url_hash_cache.move_to_end(h)
    return _url_hash_cache[h]


def _parse_admin_ids() -> Set[int]:
    admins: Set[int] = set()
    for var_name in ("ADMIN_USER_ID", "ADMIN_ID", "OWNER_ID", "ADMIN_USER_IDS", "ADMIN_IDS"):
        raw = _clean_env_val(var_name)
        if not raw:
            continue
        for part in re.split(r"[,\s]+", raw):
            try:
                val = int(part.strip())
                if val:
                    admins.add(val)
            except ValueError:
                continue
    return admins


_ADMIN_IDS: Set[int] = _parse_admin_ids()


def _is_admin_user(user_id: int) -> bool:
    return bool(user_id and user_id in _ADMIN_IDS)


def _worker_url() -> str:
    return _clean_env_val("DOWNLOADER_WORKER_URL").rstrip("/")


def _worker_secret() -> str:
    return _clean_env_val("DOWNLOADER_WORKER_SECRET")


def _brand_tag() -> str:
    tag = _clean_env_val("DOWNLOADER_BRAND_TAG", "@AIOctabot") or "@AIOctabot"
    return tag if tag.startswith("@") else f"@{tag}"


def _normalize_quality(quality: str) -> str:
    q = (quality or "standard").strip().lower()
    if q in ("480", "std", "default", ""):
        return "standard"
    if q in ("720", "720p"):
        return "720"
    if q in ("1080", "1080p"):
        return "1080"
    if q in ("mp3", "audio"):
        return "mp3"
    if q == "hd":
        return "hd"
    return "standard"


def _is_youtube_url(url: str) -> bool:
    host = (urlparse(url or "").hostname or "").lower()
    return any(k in host for k in ("youtube.com", "youtu.be"))


def _should_show_caption_btn(source: Optional[Dict[str, Any]]) -> bool:
    if not isinstance(source, dict):
        return False
    if str(source.get("caption") or "").strip():
        return True
    if bool(source.get("has_caption_btn")):
        return True
    plat = str(source.get("platform") or "").lower()
    return plat in ("instagram", "x", "threads")


def _brand_footer(
    quality: str = "standard",
    quality_height: int = 0,
    credits_info: Optional[Dict[str, Any]] = None,
) -> str:
    q = _normalize_quality(quality)
    lines: List[str] = []

    if q == "1080":
        lines.append("💎 نسخه باکیفیت (1080p)")
    elif q == "720":
        lines.append("🎬 نسخه باکیفیت (720p)")
    elif q == "hd":
        q_txt = f" ({quality_height}p)" if quality_height > 0 else ""
        lines.append(f"✨ نسخه باکیفیت{q_txt}")
    elif q == "mp3":
        lines.append("🎧 فایل صوتی MP3")

    lines.append(f"📥 دانلود شده توسط {_brand_tag()}")

    cinfo = credits_info or {}
    if cinfo and int(cinfo.get("cost") or 0) > 0 and not bool(cinfo.get("is_admin")):
        rem_total = int(cinfo.get("remaining_daily") or 0) + int(cinfo.get("remaining_bonus") or 0)
        daily_lim = int(cinfo.get("daily_limit") or 4)
        lines.append(f"🔋 کردیت باقی‌مانده امروز: {rem_total} از {daily_lim}")

    return "\n".join(lines)


def is_worker_configured() -> bool:
    return bool(_worker_url() and _worker_secret())


def extract_social_url(text: str) -> Optional[str]:
    if not text:
        return None
    m = SOCIAL_URL_RE.search(text)
    if not m:
        return None
    return m.group(1).rstrip(".,;:!?\"'»)]}")


def has_music_intent(text: str) -> bool:
    return bool(text and MUSIC_INTENT_RE.search(text))


def _mark_job_cancelled(job_id: str) -> None:
    if not job_id:
        return
    now = time.time()
    _cancelled_jobs[job_id] = now
    for k in list(_cancelled_jobs.keys()):
        if now - _cancelled_jobs[k] > 600:
            _cancelled_jobs.pop(k, None)


def _is_job_cancelled(job_id: str) -> bool:
    return bool(job_id and job_id in _cancelled_jobs)


def _is_original_audio_label(title: str) -> bool:
    low = (title or "").strip().lower()
    if not low:
        return True
    return any(
        marker in low
        for marker in ("original audio", "original sound", "صدای اصلی", "صوت اصلی")
    )


def _resolve_music_button_mode(source: Optional[Dict[str, Any]]) -> str:
    if not isinstance(source, dict):
        return "none"
    if str(source.get("platform") or "").lower() == "youtube":
        return "none"

    saved_mode = str(source.get("music_button_mode") or "").strip().lower()
    if saved_mode in ("official", "detect", "none"):
        return saved_mode

    music_title = str(source.get("music_title") or "").strip()
    if music_title and not _is_original_audio_label(music_title):
        return "official"

    if not bool(source.get("has_video")):
        return "none"

    max_dur = int(source.get("max_video_duration") or 0)
    if max_dur > SMART_MUSIC_MAX_DURATION_SEC:
        return "none"

    return "detect"


def _build_music_retry_keyboard(
    retry_token: str, step: int = 0, max_retries: int = MAX_MUSIC_RETRIES
) -> Optional[InlineKeyboardMarkup]:
    """ساخت دکمه شیشه‌ای ۳ مرحله‌ای «❌ موزیک اشتباه بود؟» زیر موزیک ارسالی در @AIOctabot."""
    if not retry_token or step > max_retries:
        return None
    if step < max_retries:
        label = f"❌ موزیک اشتباه بود؟ (تلاش مجدد {step + 1} از {max_retries})"
    else:
        label = "❌ این هم اشتباه بود"
    return InlineKeyboardMarkup(
        [[InlineKeyboardButton(label, callback_data=f"soc_mretry:{retry_token}")]]
    )


def _get_http() -> httpx.AsyncClient:
    global _http_client, _http_loop_id
    loop_id = id(asyncio.get_running_loop())
    if _http_client is None or _http_client.is_closed or _http_loop_id != loop_id:
        _http_client = httpx.AsyncClient(
            http2=_HTTP2_AVAILABLE,
            timeout=httpx.Timeout(340.0, connect=15.0),
            limits=httpx.Limits(max_connections=30, max_keepalive_connections=10),
        )
        _http_loop_id = loop_id
    return _http_client


async def close_social_worker_http() -> None:
    global _http_client, _http_loop_id
    if _http_client and not _http_client.is_closed:
        try:
            await _http_client.aclose()
        except Exception:
            pass
    _http_client = None
    _http_loop_id = None


# =========================================================
# ۲. ارتباط با کش چنداکانتی از طریق Worker API (بدون آلوده کردن Core Redis)
# =========================================================

def _redis_creds() -> Tuple[str, str]:
    url = _clean_env_val("UPSTASH_REDIS_REST_URL").rstrip("/")
    token = _clean_env_val("UPSTASH_REDIS_REST_TOKEN")
    return url, token


async def _redis_get_json(key: str) -> Optional[Dict[str, Any]]:
    """خوانش پشتیبان فقط در صورت قطع کامل ارتباط با Worker."""
    url, token = _redis_creds()
    if not url or not token:
        return None
    try:
        resp = await _get_http().post(
            url,
            headers={
                "Authorization": f"Bearer {token}",
                "Content-Type": "application/json",
            },
            json=["GET", key],
            timeout=8.0,
        )
        if resp.status_code == 200:
            data = resp.json()
            if isinstance(data, dict) and not data.get("error") and data.get("result"):
                parsed = json.loads(str(data["result"]))
                return parsed if isinstance(parsed, dict) else None
    except Exception as exc:
        log.debug("Upstash read fallback error: %s", exc)
    return None


async def _save_main_social_cache(cache_hash: str, payload: Dict[str, Any]) -> None:
    """ثبت کش در استخر ۱۲ نودی از طریق Worker API (بدون نوشتن یتیم روی Core Redis)."""
    if not cache_hash or not payload:
        return
    await _call_worker(
        "POST",
        "/api/cache/social",
        payload={"cache_hash": cache_hash, "bot_tag": BOT_TAG, "payload": payload},
        timeout=15.0,
        retry_on_read_timeout=True,
    )


async def _save_main_music_cache(track_hash: str, payload: Dict[str, Any]) -> None:
    """ثبت کش موزیک در استخر ۱۲ نودی از طریق Worker API (بدون نوشتن یتیم روی Core Redis)."""
    if not track_hash or not payload:
        return
    await _call_worker(
        "POST",
        "/api/cache/music",
        payload={"track_hash": track_hash, "bot_tag": BOT_TAG, "payload": payload},
        timeout=15.0,
        retry_on_read_timeout=True,
    )


async def _delete_temp_files_on_worker(file_ids: List[str]) -> None:
    clean_ids = [str(fid).strip() for fid in file_ids if str(fid or "").strip()]
    if not clean_ids:
        return
    try:
        await _call_worker(
            "POST",
            "/api/temp/delete",
            payload={"file_ids": clean_ids},
            timeout=10.0,
        )
    except Exception:
        pass


async def _fetch_meta_bundle(url_hash: str, lazy_caption: bool = False) -> Dict[str, Any]:
    if not url_hash:
        return {"url": "", "caption": "", "meta": {}}

    qs = "?lazy_caption=true" if lazy_caption else "?lazy_caption=false"
    res = await _call_worker(
        "GET",
        f"/api/meta/{url_hash}{qs}",
        timeout=24.0 if lazy_caption else 16.0,
        retry_on_read_timeout=True,
    )
    if res.get("ok"):
        url_val = str(res.get("url") or "").strip()
        if url_val:
            _cache_url_hash(url_hash, url_val)
        return {
            "url": url_val,
            "caption": str(res.get("caption") or "").strip(),
            "meta": res.get("meta") if isinstance(res.get("meta"), dict) else {},
        }

    # فقط اگر ارتباط با Worker کاملاً قطع بود، خوانش پشتیبان از Core انجام بده
    if res.get("_worker_unreachable"):
        ref = await _redis_get_json(f"octa:cb:{url_hash}") or {}
        meta = await _redis_get_json(f"octa:socmeta:{url_hash}") or {}
        url_val = str(ref.get("url") or meta.get("canonical_url") or "").strip()
        if url_val:
            _cache_url_hash(url_hash, url_val)
        return {
            "url": url_val,
            "caption": str(meta.get("caption") or "").strip(),
            "meta": meta,
        }

    return {"url": "", "caption": "", "meta": {}}


async def _resolve_url_by_hash(url_hash: str) -> Optional[str]:
    cached = _get_cached_url_hash(url_hash)
    if cached:
        return cached
    bundle = await _fetch_meta_bundle(url_hash, lazy_caption=False)
    return bundle["url"] or None


async def resolve_url_from_reply_message(reply_msg: Optional[Message]) -> Optional[str]:
    if not reply_msg:
        return None

    replied_text = (reply_msg.text or reply_msg.caption or "").strip()
    direct_url = extract_social_url(replied_text)
    if direct_url:
        return direct_url

    markup = reply_msg.reply_markup
    if markup and getattr(markup, "inline_keyboard", None):
        prefixes = (
            "soc_cap:",
            "soc_rec:",
            "soc_hd:",
            "soc_720:",
            "soc_1080:",
            "soc_mp3:",
            "cap:",
            "rec:",
            "hd:",
            "q720:",
            "q1080:",
            "mp3:",
        )
        for row in markup.inline_keyboard:
            for btn in row:
                cb = str(getattr(btn, "callback_data", "") or "")
                if cb.startswith(prefixes):
                    url_hash = cb.split(":", 1)[1].strip()
                    resolved = await _resolve_url_by_hash(url_hash)
                    if resolved:
                        return resolved
    return None


# =========================================================
# ۳. فراخوانی Worker API با بیدار کردن خودکار Serverless، Refund و Polling پیشرفت
# =========================================================

async def _call_worker(
    method: str,
    path: str,
    payload: Optional[Dict[str, Any]] = None,
    timeout: float = 180.0,
    retry_on_read_timeout: bool = False,
) -> Dict[str, Any]:
    base = _worker_url()
    secret = _worker_secret()
    if not base or not secret:
        return {"ok": False, "_worker_unreachable": True, "error": "سرویس دانلودر هنوز پیکربندی نشده است."}

    url = f"{base}{path}"
    headers = {
        "X-Worker-Secret": secret,
        "Content-Type": "application/json",
    }
    client = _get_http()

    for attempt in range(2):
        try:
            if method.upper() == "GET":
                resp = await client.get(url, headers=headers, timeout=timeout)
            else:
                resp = await client.post(url, headers=headers, json=payload or {}, timeout=timeout)

            if resp.status_code in (502, 503, 504) and attempt == 0:
                log.info("Worker sleeping (HTTP %s); waking via /health...", resp.status_code)
                try:
                    await client.get(f"{base}/health", timeout=20.0)
                except Exception:
                    pass
                await asyncio.sleep(2.0)
                continue

            if resp.status_code == 401:
                return {"ok": False, "error": "خطای احراز هویت با سرور دانلودر (عدم تطابق Worker Secret)."}

            try:
                data = resp.json()
                if isinstance(data, dict):
                    return data
            except Exception:
                pass
            return {"ok": False, "error": f"پاسخ نامعتبر از سرور دانلودر (HTTP {resp.status_code})."}
        except (httpx.ConnectError, httpx.ConnectTimeout, httpx.RemoteProtocolError) as exc:
            if attempt == 0:
                log.info("Worker connection retry after cold start (%s)...", type(exc).__name__)
                try:
                    await client.get(f"{base}/health", timeout=20.0)
                except Exception:
                    pass
                await asyncio.sleep(2.0)
                continue
            return {
                "ok": False,
                "_worker_unreachable": True,
                "error": "ارتباط با سرور دانلودر برقرار نشد. لطفاً لحظاتی بعد دوباره تلاش کنید.",
            }
        except httpx.ReadTimeout:
            if retry_on_read_timeout and attempt == 0:
                log.info("Worker ReadTimeout on %s; waking via /health and retrying...", path)
                try:
                    await client.get(f"{base}/health", timeout=20.0)
                except Exception:
                    pass
                await asyncio.sleep(2.0)
                continue
            return {
                "ok": False,
                "_worker_unreachable": True,
                "error": "زمان پردازش این لینک بیش از حد مجاز طول کشید.",
            }
        except Exception as exc:
            log.exception("Unexpected worker call error: %s", exc)
            return {
                "ok": False,
                "_worker_unreachable": True,
                "error": "خطای داخلی در ارتباط با سرور دانلودر.",
            }

    return {"ok": False, "_worker_unreachable": True, "error": "سرور دانلودر در دسترس نیست."}


async def _refund_credits_on_worker(credits_info: Optional[Dict[str, Any]]) -> bool:
    if not credits_info or bool(credits_info.get("is_admin")):
        return False
    uid = int(credits_info.get("user_id") or 0)
    daily_sp = int(credits_info.get("daily_spent") or 0)
    bonus_sp = int(credits_info.get("bonus_spent") or 0)
    date_str = str(credits_info.get("date_str") or "")
    if not uid or not date_str or (daily_sp <= 0 and bonus_sp <= 0):
        return False
    try:
        res = await _call_worker(
            "POST",
            "/api/credits/refund",
            payload={
                "user_id": uid,
                "date_str": date_str,
                "daily_spent": daily_sp,
                "bonus_spent": bonus_sp,
            },
            timeout=12.0,
            retry_on_read_timeout=True,
        )
        return bool(res.get("ok"))
    except Exception:
        return False


def _cancel_notice(credits_info: Optional[Dict[str, Any]], refunded: bool, during_upload: bool = False) -> str:
    has_paid = bool(
        credits_info
        and int(credits_info.get("cost") or 0) > 0
        and not bool(credits_info.get("is_admin"))
    )
    if refunded and has_paid:
        return "🚫 عملیات دانلود لغو شد و کردیت شما بازگردانده شد."
    if during_upload and has_paid:
        return "🚫 عملیات در حین آپلود لغو شد (به دلیل مصرف ترافیک، کردیت بازگردانده نشد)."
    return "🚫 عملیات دانلود توسط شما لغو شد."


def _build_cancel_keyboard(job_id: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [[InlineKeyboardButton("❌ لغو عملیات", callback_data=f"soc_cancel:{job_id}")]]
    )


def _initial_progress_text(quality: str = "standard") -> str:
    q = _normalize_quality(quality)
    tag_map = {
        "1080": " (1080p)",
        "720": " (720p)",
        "hd": " (کیفیت بالا)",
        "mp3": " (MP3)",
    }
    q_tag = tag_map.get(q, "")
    return f"🔍 در حال تحلیل لینک و آماده‌سازی{q_tag}...\n▰▱▱▱▱▱▱▱▱▱ 8%"


async def _poll_worker_progress(
    status_msg: Message,
    job_id: str,
    stop_event: asyncio.Event,
    initial_text: str,
) -> None:
    base = _worker_url()
    secret = _worker_secret()
    if not base or not secret or not job_id:
        return

    headers = {"X-Worker-Secret": secret}
    client = _get_http()
    cancel_kb = _build_cancel_keyboard(job_id)
    last_text = initial_text

    while not stop_event.is_set():
        try:
            await asyncio.wait_for(stop_event.wait(), timeout=1.3)
            break
        except asyncio.TimeoutError:
            pass

        if stop_event.is_set() or _is_job_cancelled(job_id):
            break

        try:
            resp = await client.get(f"{base}/api/job/{job_id}", headers=headers, timeout=6.0)
            if resp.status_code != 200:
                continue
            data = resp.json()
            if not isinstance(data, dict) or not data.get("found"):
                continue
            job_obj = data.get("job") or {}
            stage = str(job_obj.get("stage") or "")
            if job_obj.get("cancelled") or stage in ("cancelled", "done", "error"):
                break
            card_text = str(data.get("card_text") or "").strip()
            if (
                card_text
                and card_text != last_text
                and not stop_event.is_set()
                and not _is_job_cancelled(job_id)
            ):
                await _safe_edit(status_msg, card_text, reply_markup=cancel_kb)
                last_text = card_text
        except Exception:
            continue


# =========================================================
# ۴. ساخت کیبورد شیشه‌ای منظم (720p / 1080p / MP3 / موزیک / کپشن)
# =========================================================

def _cost_tag_fa(cost: int) -> str:
    return "رایگان" if cost <= 0 else f"{cost} کردیت"


def _compute_cost_from_settings(
    settings: Optional[Dict[str, Any]], action_kind: str, duration_sec: int = 0
) -> int:
    s = {**DEFAULT_CREDIT_SETTINGS, **(settings or {})}
    k = (action_kind or "").strip().lower()
    if k == "720":
        return int(s.get("cost_720", 1))
    if k in ("1080", "hd"):
        return int(s.get("cost_1080", 2))
    if k == "mp3":
        free_sec = int(s.get("mp3_free_max_min", 20)) * 60
        if duration_sec <= 0 or duration_sec <= free_sec:
            return 0
        return int(s.get("cost_long_mp3", 1))
    return 0


def _build_inline_keyboard(
    url_hash: str,
    has_caption: bool,
    music_button_mode: str = "none",
    current_quality: str = "standard",
    duration_sec: int = 0,
    can_720: bool = False,
    can_1080: bool = False,
    can_mp3: bool = False,
    audio_only_card: bool = False,
    cached_flags: Optional[Dict[str, bool]] = None,
    settings: Optional[Dict[str, Any]] = None,
) -> Optional[InlineKeyboardMarkup]:
    q_cur = _normalize_quality(current_quality)
    c_flags = cached_flags or {}
    rows: List[List[InlineKeyboardButton]] = []

    mp3_cost = _compute_cost_from_settings(settings, "mp3", duration_sec=duration_sec)
    cost_720 = _compute_cost_from_settings(settings, "720", duration_sec=duration_sec)
    cost_1080 = _compute_cost_from_settings(settings, "1080", duration_sec=duration_sec)

    def _mp3_btn(full_label: bool = False) -> InlineKeyboardButton:
        bolt = "⚡ " if c_flags.get("has_mp3_cache") else ""
        txt = (
            f"{bolt}🎧 دانلود صوتی MP3 ({_cost_tag_fa(mp3_cost)})"
            if full_label
            else f"{bolt}🎧 MP3 ({_cost_tag_fa(mp3_cost)})"
        )
        return InlineKeyboardButton(txt, callback_data=f"soc_mp3:{url_hash}")

    def _720_btn() -> InlineKeyboardButton:
        bolt = "⚡ " if c_flags.get("has_720_cache") else "🎬 "
        return InlineKeyboardButton(
            f"{bolt}720p ({_cost_tag_fa(cost_720)})",
            callback_data=f"soc_720:{url_hash}",
        )

    def _1080_btn() -> InlineKeyboardButton:
        bolt = "⚡ " if c_flags.get("has_1080_cache") else "💎 "
        return InlineKeyboardButton(
            f"{bolt}1080p ({_cost_tag_fa(cost_1080)})",
            callback_data=f"soc_1080:{url_hash}",
        )

    if audio_only_card:
        if can_mp3:
            rows.append([_mp3_btn(full_label=True)])
        hd_row: List[InlineKeyboardButton] = []
        if can_720:
            hd_row.append(_720_btn())
        if can_1080:
            hd_row.append(_1080_btn())
        if hd_row:
            rows.append(hd_row)
        if has_caption:
            rows.append(
                [InlineKeyboardButton("📝 دریافت کپشن", callback_data=f"soc_cap:{url_hash}")]
            )
        return InlineKeyboardMarkup(rows) if rows else None

    row1: List[InlineKeyboardButton] = []
    if can_mp3 and q_cur != "mp3":
        row1.append(_mp3_btn(full_label=False))
    else:
        if music_button_mode == "official":
            row1.append(
                InlineKeyboardButton("🎵 دانلود موزیک", callback_data=f"soc_rec:{url_hash}")
            )
        elif music_button_mode == "detect":
            row1.append(
                InlineKeyboardButton("🎵 تشخیص موزیک", callback_data=f"soc_rec:{url_hash}")
            )

    if has_caption:
        row1.append(
            InlineKeyboardButton("📝 دریافت کپشن", callback_data=f"soc_cap:{url_hash}")
        )

    if row1:
        rows.append(row1)

    if q_cur in ("standard", "mp3"):
        row2: List[InlineKeyboardButton] = []
        if can_720:
            row2.append(_720_btn())
        if can_1080:
            row2.append(_1080_btn())
        if row2:
            rows.append(row2)
    elif q_cur == "720" and can_1080:
        rows.append([_1080_btn()])

    return InlineKeyboardMarkup(rows) if rows else None


def _keyboard_to_dict(markup: Optional[InlineKeyboardMarkup]) -> Optional[Dict[str, Any]]:
    return markup.to_dict() if markup else None


def _extract_file_id_from_ptb_msg(msg: Optional[Message]) -> Tuple[str, str]:
    if not msg:
        return "", ""
    if msg.video:
        return "video", msg.video.file_id
    if msg.photo:
        return "photo", msg.photo[-1].file_id
    if msg.animation:
        return "video", msg.animation.file_id
    if msg.audio:
        return "audio", msg.audio.file_id
    return "", ""


def _extract_slides_file_ids_from_rich_json(msg: Dict[str, Any]) -> List[Dict[str, str]]:
    extracted: List[Dict[str, str]] = []
    if not isinstance(msg, dict):
        return extracted

    def _walk(node: Any) -> None:
        if isinstance(node, dict):
            btype = (node.get("type") or "").lower()
            if btype == "photo":
                p = node.get("photo")
                if isinstance(p, list) and p:
                    fid = p[-1].get("file_id")
                    if fid:
                        extracted.append({"media_type": "photo", "file_id": str(fid)})
                elif isinstance(p, dict):
                    if p.get("file_id"):
                        extracted.append({"media_type": "photo", "file_id": str(p["file_id"])})
                    elif isinstance(p.get("photo"), list) and p["photo"]:
                        fid = p["photo"][-1].get("file_id")
                        if fid:
                            extracted.append({"media_type": "photo", "file_id": str(fid)})
            elif btype in ("video", "animation"):
                v = node.get("video") or node.get("animation")
                if isinstance(v, dict) and v.get("file_id"):
                    extracted.append({"media_type": "video", "file_id": str(v["file_id"])})
            for val in node.values():
                if isinstance(val, (dict, list)):
                    _walk(val)
        elif isinstance(node, list):
            for item in node:
                _walk(item)

    _walk(msg.get("rich_message") or msg)
    return extracted


# =========================================================
# ۵. ارسال رسانه (تکی، آپلود مستقیم بایت‌ها، MP3، اسلایدر و کانال پل/آرشیو)
# =========================================================

async def _send_rich_slideshow_api(
    bot_token: str,
    chat_id: int,
    items: List[Dict[str, str]],
    caption: str,
    reply_markup: Optional[InlineKeyboardMarkup],
    reply_to_id: Optional[int],
) -> Tuple[bool, List[Dict[str, str]], str]:
    blocks: List[Dict[str, Any]] = []
    for item in items[:20]:
        mtype = item.get("media_type") or "photo"
        media_ref = item.get("value") or ""
        if not media_ref:
            continue
        if mtype == "photo":
            blocks.append({"type": "photo", "photo": {"type": "photo", "media": media_ref}})
        else:
            blocks.append(
                {
                    "type": "video",
                    "video": {"type": "video", "media": media_ref, "supports_streaming": True},
                }
            )

    if len(blocks) < 2:
        return False, [], "NOT_ENOUGH_SLIDES"

    slideshow_block: Dict[str, Any] = {"type": "slideshow", "blocks": blocks}
    if caption:
        slideshow_block["caption"] = {"text": caption[:1024]}

    payload: Dict[str, Any] = {
        "chat_id": chat_id,
        "rich_message": {"is_rtl": True, "blocks": [slideshow_block]},
    }
    if reply_to_id:
        payload["reply_parameters"] = {
            "message_id": reply_to_id,
            "allow_sending_without_reply": True,
        }
    if reply_markup:
        payload["reply_markup"] = _keyboard_to_dict(reply_markup)

    try:
        resp = await _get_http().post(
            f"https://api.telegram.org/bot{bot_token}/sendRichMessage",
            json=payload,
            timeout=70.0,
        )
        data = resp.json()
        if isinstance(data, dict) and data.get("ok"):
            fids = _extract_slides_file_ids_from_rich_json(data.get("result") or {})
            return True, fids, ""
        err = str((data or {}).get("description") or f"HTTP {resp.status_code}")
        return False, [], err
    except Exception as exc:
        return False, [], f"{type(exc).__name__}: {exc}"


async def _send_media_group_fallback(
    context: ContextTypes.DEFAULT_TYPE,
    chat_id: int,
    items: List[Dict[str, str]],
    caption: str,
    reply_markup: Optional[InlineKeyboardMarkup],
    reply_to_id: Optional[int],
) -> Tuple[bool, List[Dict[str, str]], str]:
    collected: List[Dict[str, str]] = []
    any_sent = False
    last_err = ""

    for start in range(0, len(items), 10):
        chunk = items[start : start + 10]
        if len(chunk) == 1:
            one = chunk[0]
            try:
                if one["media_type"] == "photo":
                    m = await context.bot.send_photo(
                        chat_id=chat_id,
                        photo=one["value"],
                        caption=caption if start == 0 else None,
                        reply_to_message_id=reply_to_id if start == 0 else None,
                        allow_sending_without_reply=True,
                    )
                else:
                    m = await context.bot.send_video(
                        chat_id=chat_id,
                        video=one["value"],
                        caption=caption if start == 0 else None,
                        supports_streaming=True,
                        reply_to_message_id=reply_to_id if start == 0 else None,
                        allow_sending_without_reply=True,
                    )
                any_sent = True
                mt, fid = _extract_file_id_from_ptb_msg(m)
                if fid:
                    collected.append({"media_type": mt or one["media_type"], "file_id": fid})
            except TelegramError as exc:
                last_err = str(exc)
            continue

        media_objs = []
        for idx, item in enumerate(chunk):
            cap_arg = caption[:1024] if (start == 0 and idx == 0 and caption) else None
            if item["media_type"] == "photo":
                media_objs.append(InputMediaPhoto(media=item["value"], caption=cap_arg))
            else:
                media_objs.append(
                    InputMediaVideo(
                        media=item["value"],
                        caption=cap_arg,
                        supports_streaming=True,
                    )
                )

        try:
            msgs = await context.bot.send_media_group(
                chat_id=chat_id,
                media=media_objs,
                reply_to_message_id=reply_to_id if start == 0 else None,
                allow_sending_without_reply=True,
                read_timeout=75.0,
                write_timeout=75.0,
            )
            any_sent = True
            for m in msgs:
                mt, fid = _extract_file_id_from_ptb_msg(m)
                if fid:
                    collected.append({"media_type": mt, "file_id": fid})
        except TelegramError as exc:
            last_err = str(exc)

    if any_sent and reply_markup:
        try:
            await context.bot.send_message(
                chat_id=chat_id,
                text="⬇️ گزینه‌های این پست:",
                reply_markup=reply_markup,
            )
        except Exception:
            pass

    return any_sent, collected, last_err


async def _send_single_from_ref(
    context: ContextTypes.DEFAULT_TYPE,
    chat_id: int,
    media_type: str,
    media_ref: str,
    caption: str,
    reply_markup: Optional[InlineKeyboardMarkup],
    reply_to_id: Optional[int],
    width: int = 0,
    height: int = 0,
    duration: int = 0,
    title: str = "",
    performer: str = "",
    parse_mode: Optional[str] = None,
) -> Tuple[bool, str, str]:
    try:
        if media_type == "photo":
            msg = await context.bot.send_photo(
                chat_id=chat_id,
                photo=media_ref,
                caption=caption[:1024],
                parse_mode=parse_mode,
                reply_markup=reply_markup,
                reply_to_message_id=reply_to_id,
                allow_sending_without_reply=True,
                read_timeout=60.0,
                write_timeout=60.0,
            )
        elif media_type == "audio":
            audio_kwargs: Dict[str, Any] = {
                "chat_id": chat_id,
                "audio": media_ref,
                "caption": caption[:1024],
                "parse_mode": parse_mode,
                "reply_markup": reply_markup,
                "reply_to_message_id": reply_to_id,
                "allow_sending_without_reply": True,
                "read_timeout": 120.0,
                "write_timeout": 120.0,
            }
            if title:
                audio_kwargs["title"] = title[:120]
            if performer:
                audio_kwargs["performer"] = performer[:120]
            if duration:
                audio_kwargs["duration"] = int(duration)
            msg = await context.bot.send_audio(**audio_kwargs)
        else:
            kwargs: Dict[str, Any] = {
                "chat_id": chat_id,
                "video": media_ref,
                "caption": caption[:1024],
                "parse_mode": parse_mode,
                "supports_streaming": True,
                "reply_markup": reply_markup,
                "reply_to_message_id": reply_to_id,
                "allow_sending_without_reply": True,
                "read_timeout": 90.0,
                "write_timeout": 90.0,
            }
            if width:
                kwargs["width"] = int(width)
            if height:
                kwargs["height"] = int(height)
            if duration:
                kwargs["duration"] = int(duration)
            msg = await context.bot.send_video(**kwargs)

        _, fid = _extract_file_id_from_ptb_msg(msg)
        return True, fid, ""
    except TelegramError as exc:
        return False, "", str(exc)


async def _send_single_via_bytes_fallback(
    context: ContextTypes.DEFAULT_TYPE,
    chat_id: int,
    media_type: str,
    download_url: str,
    caption: str,
    reply_markup: Optional[InlineKeyboardMarkup],
    reply_to_id: Optional[int],
    width: int = 0,
    height: int = 0,
    duration: int = 0,
    title: str = "",
    performer: str = "",
    filename: str = "",
    parse_mode: Optional[str] = None,
    job_id: str = "",
) -> Tuple[bool, str, str]:
    if not download_url or not download_url.startswith(("http://", "https://")):
        return False, "", "آدرس دانلود فایل موقت نامعتبر است."

    if _is_job_cancelled(job_id):
        return False, "", "CANCELLED"

    try:
        resp = await _get_http().get(
            download_url,
            follow_redirects=True,
            timeout=httpx.Timeout(120.0, connect=15.0),
        )
        if resp.status_code != 200:
            return False, "", f"دریافت فایل از سرور دانلودر ناموفق بود (HTTP {resp.status_code})."

        file_bytes = resp.content
        if len(file_bytes) < 1024:
            return False, "", "فایل دریافتی از سرور دانلودر خالی یا خراب بود."

        max_tg = 10 * 1024 * 1024 if media_type == "photo" else 50 * 1024 * 1024
        if len(file_bytes) > max_tg:
            return False, "", "حجم فایل بیش از سقف مجاز ۵۰ مگابایت تلگرام است."

        if _is_job_cancelled(job_id):
            return False, "", "CANCELLED"

        if media_type == "photo":
            msg = await context.bot.send_photo(
                chat_id=chat_id,
                photo=file_bytes,
                filename=filename or "octa_photo.jpg",
                caption=caption[:1024],
                parse_mode=parse_mode,
                reply_markup=reply_markup,
                reply_to_message_id=reply_to_id,
                allow_sending_without_reply=True,
                read_timeout=120.0,
                write_timeout=120.0,
            )
        elif media_type == "audio":
            audio_kwargs: Dict[str, Any] = {
                "chat_id": chat_id,
                "audio": file_bytes,
                "filename": filename or "octa_audio.mp3",
                "caption": caption[:1024],
                "parse_mode": parse_mode,
                "reply_markup": reply_markup,
                "reply_to_message_id": reply_to_id,
                "allow_sending_without_reply": True,
                "read_timeout": 150.0,
                "write_timeout": 150.0,
            }
            if title:
                audio_kwargs["title"] = title[:120]
            if performer:
                audio_kwargs["performer"] = performer[:120]
            if duration:
                audio_kwargs["duration"] = int(duration)
            msg = await context.bot.send_audio(**audio_kwargs)
        else:
            kwargs: Dict[str, Any] = {
                "chat_id": chat_id,
                "video": file_bytes,
                "filename": filename or "octa_video.mp4",
                "caption": caption[:1024],
                "parse_mode": parse_mode,
                "supports_streaming": True,
                "reply_markup": reply_markup,
                "reply_to_message_id": reply_to_id,
                "allow_sending_without_reply": True,
                "read_timeout": 150.0,
                "write_timeout": 150.0,
            }
            if width:
                kwargs["width"] = int(width)
            if height:
                kwargs["height"] = int(height)
            if duration:
                kwargs["duration"] = int(duration)
            msg = await context.bot.send_video(**kwargs)

        _, fid = _extract_file_id_from_ptb_msg(msg)
        return True, fid, ""
    except TelegramError as exc:
        return False, "", str(exc)
    except Exception as exc:
        log.warning("Bytes upload fallback failed: %s", exc)
        return False, "", f"خطا در آپلود مستقیم فایل ({type(exc).__name__})"


async def _deliver_from_bridge(
    context: ContextTypes.DEFAULT_TYPE,
    chat_id: int,
    bridge_items: List[Dict[str, Any]],
    caption: str,
    reply_markup: Optional[InlineKeyboardMarkup],
    reply_to_id: Optional[int],
    parse_mode: Optional[str] = None,
) -> Tuple[bool, str]:
    if not bridge_items:
        return False, "اطلاعات کانال پل خالی است."

    if len(bridge_items) == 1:
        item = bridge_items[0]
        try:
            await context.bot.copy_message(
                chat_id=chat_id,
                from_chat_id=int(item["channel_id"]),
                message_id=int(item["message_id"]),
                caption=caption[:1024],
                parse_mode=parse_mode,
                reply_markup=reply_markup,
                reply_to_message_id=reply_to_id,
                allow_sending_without_reply=True,
            )
            return True, ""
        except TelegramError as exc:
            log.warning("Bridge copy_message failed: %s", exc)
            return False, (
                "خطا در انتقال فایل از کانال پل/آرشیو (اطمینان حاصل کنید ربات در کانال ادمین باشد)."
            )

    sent_any = False
    for idx, item in enumerate(bridge_items):
        try:
            await context.bot.copy_message(
                chat_id=chat_id,
                from_chat_id=int(item["channel_id"]),
                message_id=int(item["message_id"]),
                caption=caption[:1024] if idx == 0 else "",
                parse_mode=parse_mode if idx == 0 else None,
                reply_to_message_id=reply_to_id if idx == 0 else None,
                allow_sending_without_reply=True,
            )
            sent_any = True
        except TelegramError as exc:
            log.warning("Bridge multi copy_message item %d failed: %s", idx, exc)

    if sent_any and reply_markup:
        try:
            await context.bot.send_message(
                chat_id=chat_id,
                text="⬇️ گزینه‌های این پست:",
                reply_markup=reply_markup,
            )
        except Exception:
            pass
    return sent_any, "" if sent_any else "خطا در ارسال اسلایدها از کانال پل."


def _slides_to_items(slides: List[Dict[str, Any]]) -> List[Dict[str, str]]:
    items: List[Dict[str, str]] = []
    for s in slides:
        ref = s.get("temp_url") if s.get("delivery") == "temp_url" else s.get("direct_url")
        if ref:
            items.append({"media_type": s.get("media_type") or "photo", "value": str(ref)})
    return items


async def _deliver_slideshow_with_fallback(
    context: ContextTypes.DEFAULT_TYPE,
    chat_id: int,
    items: List[Dict[str, str]],
    caption: str,
    reply_markup: Optional[InlineKeyboardMarkup],
    reply_to_id: Optional[int],
) -> Tuple[bool, List[Dict[str, str]], str]:
    ok, fids, _ = await _send_rich_slideshow_api(
        context.bot.token, chat_id, items, caption, reply_markup, reply_to_id
    )
    if ok:
        return True, fids, ""
    return await _send_media_group_fallback(
        context, chat_id, items, caption, reply_markup, reply_to_id
    )


async def _reply_or_edit(
    context: ContextTypes.DEFAULT_TYPE,
    chat_id: int,
    reply_to_id: Optional[int],
    status_msg: Optional[Message],
    text: str,
    parse_mode: Optional[str] = None,
    reply_markup: Optional[InlineKeyboardMarkup] = None,
) -> None:
    if status_msg is not None:
        await _safe_edit(status_msg, text, parse_mode=parse_mode, reply_markup=reply_markup)
    else:
        try:
            await context.bot.send_message(
                chat_id=chat_id,
                text=text[:4096],
                parse_mode=parse_mode,
                reply_markup=reply_markup,
                reply_to_message_id=reply_to_id,
                allow_sending_without_reply=True,
            )
        except Exception:
            pass


async def _deliver_mp3_ready(
    context: ContextTypes.DEFAULT_TYPE,
    chat_id: int,
    reply_to_id: Optional[int],
    status_msg: Optional[Message],
    mp3: Dict[str, Any],
    cache_hash: str,
    credits_info: Dict[str, Any],
    job_id: str,
    temp_fids_to_clean: List[str],
) -> None:
    """تحویل یکپارچه فایل صوتی MP3 آماده (هم در مسیر اصلی و هم در Fallback پس از شکست کش)."""
    if mp3.get("temp_file_id"):
        temp_fids_to_clean.append(str(mp3["temp_file_id"]))

    if _is_job_cancelled(job_id):
        refunded = await _refund_credits_on_worker(credits_info)
        await _reply_or_edit(
            context, chat_id, reply_to_id, status_msg, _cancel_notice(credits_info, refunded=refunded)
        )
        return

    mp3_title = str(mp3.get("title") or "YouTube Audio")
    mp3_author = str(mp3.get("author") or _brand_tag())
    mp3_dur = int(mp3.get("duration") or 0)
    mp3_size = int(mp3.get("size_bytes") or 0)
    mp3_url = str(mp3.get("temp_url") or "")
    mp3_fn = str(mp3.get("filename") or "octa_audio.mp3")

    caption_mp3 = (
        f"🎧 <b>{html.escape(mp3_title[:120])}</b>\n"
        f"{_brand_footer(quality='mp3', credits_info=credits_info)}"
    )

    if status_msg:
        await _safe_edit(
            status_msg,
            "☁️ در حال آپلود فایل صوتی MP3 به تلگرام...\n▰▰▰▰▰▰▰▰▰▱ 95%",
            reply_markup=_build_cancel_keyboard(job_id),
        )

    ok_m, fid_m, err_m = False, "", ""
    if mp3_url and mp3_size <= (19 * 1024 * 1024):
        ok_m, fid_m, err_m = await _send_single_from_ref(
            context=context,
            chat_id=chat_id,
            media_type="audio",
            media_ref=mp3_url,
            caption=caption_mp3,
            reply_markup=None,
            reply_to_id=reply_to_id,
            duration=mp3_dur,
            title=mp3_title,
            performer=mp3_author,
            parse_mode=ParseMode.HTML,
        )

    if not ok_m and mp3_url and not _is_job_cancelled(job_id):
        ok_m, fid_m, err_m = await _send_single_via_bytes_fallback(
            context=context,
            chat_id=chat_id,
            media_type="audio",
            download_url=mp3_url,
            caption=caption_mp3,
            reply_markup=None,
            reply_to_id=reply_to_id,
            duration=mp3_dur,
            title=mp3_title,
            performer=mp3_author,
            filename=mp3_fn,
            parse_mode=ParseMode.HTML,
            job_id=job_id,
        )

    if ok_m:
        await _safe_delete(status_msg)
        if fid_m:
            _fire_bg(
                _save_main_social_cache(
                    cache_hash,
                    {
                        "is_slideshow": False,
                        "media_type": "audio",
                        "file_id": fid_m,
                        "title": mp3_title,
                        "author": mp3_author,
                        "duration": mp3_dur,
                    },
                )
            )
        return

    if err_m == "CANCELLED" or _is_job_cancelled(job_id):
        await _reply_or_edit(
            context,
            chat_id,
            reply_to_id,
            status_msg,
            _cancel_notice(credits_info, refunded=False, during_upload=True),
        )
    else:
        await _refund_credits_on_worker(credits_info)
        await _reply_or_edit(
            context,
            chat_id,
            reply_to_id,
            status_msg,
            f"❌ ارسال فایل صوتی ناموفق بود: {err_m or 'خطای موقت تلگرام'}",
        )


# =========================================================
# ۶. هسته اجرای دانلود لینک (پرسرعت برای اینستاگرام + کارت پیشرفت برای یوتیوب/HD)
# =========================================================

async def _execute_social_download(
    context: ContextTypes.DEFAULT_TYPE,
    chat_id: int,
    reply_to_id: Optional[int],
    raw_url: str,
    quality: str = "standard",
    user_id: int = 0,
    chat_type: str = "private",
) -> None:
    q = _normalize_quality(quality)
    is_adm = _is_admin_user(user_id)
    job_id = uuid.uuid4().hex[:12]
    temp_fids_to_clean: List[str] = []

    try:
        action = ChatAction.UPLOAD_VOICE if q == "mp3" else ChatAction.UPLOAD_VIDEO
        await context.bot.send_chat_action(chat_id=chat_id, action=action)
    except Exception:
        pass

    # فقط برای یوتیوب یا کیفیت‌های سنگین (720p/1080p/MP3) کارت پیشرفت و Polling باز می‌کنیم؛
    # لینک‌های اینستاگرام/تیک‌تاک/X بدون پیام اضافی مستقیم و فوق‌سریع تحویل داده می‌شوند
    show_progress_ui = bool(_is_youtube_url(raw_url) or q in ("720", "1080", "hd", "mp3"))
    status_msg: Optional[Message] = None
    stop_poll = asyncio.Event()
    poll_task: Optional[asyncio.Task] = None

    if show_progress_ui:
        init_text = _initial_progress_text(quality=q)
        status_msg = await context.bot.send_message(
            chat_id=chat_id,
            text=init_text,
            reply_to_message_id=reply_to_id,
            reply_markup=_build_cancel_keyboard(job_id),
            allow_sending_without_reply=True,
        )
        poll_task = asyncio.create_task(
            _poll_worker_progress(status_msg, job_id, stop_poll, init_text)
        )

    async def _stop_polling() -> None:
        stop_poll.set()
        if poll_task and not poll_task.done():
            poll_task.cancel()
            try:
                await poll_task
            except asyncio.CancelledError:
                pass

    worker_timeout = 330.0 if q in ("720", "1080", "hd", "mp3") else 175.0

    try:
        data = await _call_worker(
            "POST",
            "/api/download",
            payload={
                "url": raw_url,
                "bot_tag": BOT_TAG,
                "brand_tag": _brand_tag(),
                "use_bridge": True,
                "quality": q,
                "job_id": job_id,
                "user_id": int(user_id or 0),
                "is_admin": is_adm,
                "chat_type": chat_type or "private",
            },
            timeout=worker_timeout,
        )

        if data.get("cancelled"):
            await _stop_polling()
            cancel_txt = str(data.get("error") or "عملیات دانلود توسط شما لغو شد.")
            if not cancel_txt.startswith("🚫"):
                cancel_txt = f"🚫 {cancel_txt}"
            await _reply_or_edit(context, chat_id, reply_to_id, status_msg, cancel_txt)
            return

        if not data.get("ok"):
            await _stop_polling()
            err_kb = None
            if isinstance(data.get("reply_markup"), dict):
                try:
                    err_kb = InlineKeyboardMarkup.de_json(data["reply_markup"], context.bot)
                except Exception:
                    err_kb = None
            err_pm = ParseMode.HTML if str(data.get("parse_mode") or "").upper() == "HTML" else None
            err_msg = str(data.get("error") or "دریافت محتوا از این لینک ناموفق بود.")
            if not err_msg.startswith(("🔒", "⚠️", "🔋", "⏳", "❌", "🚫")):
                err_msg = f"❌ {err_msg}"
            await _reply_or_edit(
                context, chat_id, reply_to_id, status_msg, err_msg, parse_mode=err_pm, reply_markup=err_kb
            )
            return

        mode = str(data.get("mode") or "extracted")
        url_hash = str(data.get("url_hash") or "")
        cache_hash = str(
            data.get("cache_hash") or (url_hash if q == "standard" else f"{url_hash}:{q}")
        )
        canonical_url = str(data.get("canonical_url") or raw_url)
        credits_info: Dict[str, Any] = data.get("credits_info") or {}
        settings_dict: Dict[str, Any] = data.get("settings") or DEFAULT_CREDIT_SETTINGS
        cached_flags: Dict[str, bool] = data.get("cached_flags") or {}

        # ذخیره آنی نگاشت url_hash -> canonical_url در RAM برای کلیک‌های بعدی و ریپلای‌ها
        if url_hash and canonical_url:
            _cache_url_hash(url_hash, canonical_url)

        # حالت ۰: کارت متنی صوتی برای ویدیوهای طولانی یوتیوب
        if mode == "audio_only_card":
            await _stop_polling()
            card_html = str(data.get("card_text_html") or "🎧 این ویدیو به صورت فایل صوتی MP3 قابل دریافت است.")
            kb_card = _build_inline_keyboard(
                url_hash=url_hash,
                has_caption=bool(data.get("caption")),
                current_quality="standard",
                duration_sec=int(data.get("max_video_duration") or 0),
                can_720=bool(data.get("can_720")),
                can_1080=bool(data.get("can_1080")),
                can_mp3=bool(data.get("can_mp3")),
                audio_only_card=True,
                cached_flags=cached_flags,
                settings=settings_dict,
            )
            await _reply_or_edit(
                context, chat_id, reply_to_id, status_msg, card_html, parse_mode=ParseMode.HTML, reply_markup=kb_card
            )
            return

        # حالت ۰-ب: فایل صوتی MP3 تازه تبدیل‌شده روی Worker
        if mode == "mp3_ready" and isinstance(data.get("mp3"), dict):
            await _stop_polling()
            await _deliver_mp3_ready(
                context=context,
                chat_id=chat_id,
                reply_to_id=reply_to_id,
                status_msg=status_msg,
                mp3=data["mp3"],
                cache_hash=cache_hash,
                credits_info=credits_info,
                job_id=job_id,
                temp_fids_to_clean=temp_fids_to_clean,
            )
            return

        # حالت ۱: ارسال فوری از کش اختصاصی @AIOctabot در Redis
        if mode == "redis_cache" and isinstance(data.get("cached_media"), dict):
            await _stop_polling()
            if _is_job_cancelled(job_id):
                refunded = await _refund_credits_on_worker(credits_info)
                await _reply_or_edit(
                    context, chat_id, reply_to_id, status_msg, _cancel_notice(credits_info, refunded=refunded)
                )
                return

            cached = data["cached_media"]
            meta = data.get("meta") or {}
            cached_type = str(cached.get("media_type") or ("audio" if q == "mp3" else "video"))
            cached_h = int(cached.get("quality_height") or meta.get("current_height") or 0)

            if cached_type == "audio" and cached.get("file_id"):
                c_title = str(cached.get("title") or meta.get("title") or "فایل صوتی")
                cap_audio = (
                    f"🎧 <b>{html.escape(c_title[:120])}</b>\n"
                    f"{_brand_footer(quality='mp3', credits_info=credits_info)}"
                )
                ok_a, _, _ = await _send_single_from_ref(
                    context=context,
                    chat_id=chat_id,
                    media_type="audio",
                    media_ref=str(cached["file_id"]),
                    caption=cap_audio,
                    reply_markup=None,
                    reply_to_id=reply_to_id,
                    parse_mode=ParseMode.HTML,
                )
                if ok_a:
                    await _safe_delete(status_msg)
                    return
            else:
                caption_footer = _brand_footer(
                    quality=q, quality_height=cached_h, credits_info=credits_info
                )
                kb = _build_inline_keyboard(
                    url_hash=url_hash,
                    has_caption=_should_show_caption_btn(meta),
                    music_button_mode=_resolve_music_button_mode(meta),
                    current_quality=q,
                    duration_sec=int(meta.get("max_video_duration") or 0),
                    can_720=bool(meta.get("can_720")),
                    can_1080=bool(meta.get("can_1080")),
                    can_mp3=bool(meta.get("can_mp3")),
                    cached_flags=cached_flags,
                    settings=settings_dict,
                )

                if cached.get("is_slideshow") and cached.get("slides"):
                    items = [
                        {"media_type": s.get("media_type", "photo"), "value": s.get("file_id", "")}
                        for s in cached["slides"]
                        if s.get("file_id")
                    ]
                    if items:
                        ok, _, _ = await _deliver_slideshow_with_fallback(
                            context, chat_id, items, caption_footer, kb, reply_to_id
                        )
                        if ok:
                            await _safe_delete(status_msg)
                            return
                elif cached.get("file_id"):
                    ok, _, _ = await _send_single_from_ref(
                        context=context,
                        chat_id=chat_id,
                        media_type=cached_type,
                        media_ref=str(cached["file_id"]),
                        caption=caption_footer,
                        reply_markup=kb,
                        reply_to_id=reply_to_id,
                    )
                    if ok:
                        await _safe_delete(status_msg)
                        return

            # کش منقضی/معیوب بود: بازگشت کردیت قبلی و درخواست ساخت/دانلود تازه از Worker
            await _refund_credits_on_worker(credits_info)
            data = await _call_worker(
                "POST",
                "/api/download",
                payload={
                    "url": canonical_url,
                    "bot_tag": BOT_TAG,
                    "brand_tag": _brand_tag(),
                    "force_download_indices": [0],
                    "use_bridge": True,
                    "quality": q,
                    "job_id": job_id,
                    "user_id": int(user_id or 0),
                    "is_admin": is_adm,
                    "chat_type": chat_type or "private",
                },
                timeout=worker_timeout,
            )
            if data.get("cancelled"):
                await _reply_or_edit(
                    context, chat_id, reply_to_id, status_msg, f"🚫 {data.get('error') or 'عملیات دانلود توسط شما لغو شد.'}"
                )
                return
            if not data.get("ok"):
                await _reply_or_edit(
                    context, chat_id, reply_to_id, status_msg, f"❌ {data.get('error') or 'خطا در دریافت مجدد محتوا.'}"
                )
                return
            mode = str(data.get("mode") or "extracted")
            credits_info = data.get("credits_info") or {}
            cached_flags = data.get("cached_flags") or cached_flags

            # پوشش Fallback برای فایل MP3 که پس از شکست کش تازه ساخته شده است
            if mode == "mp3_ready" and isinstance(data.get("mp3"), dict):
                await _deliver_mp3_ready(
                    context=context,
                    chat_id=chat_id,
                    reply_to_id=reply_to_id,
                    status_msg=status_msg,
                    mp3=data["mp3"],
                    cache_hash=cache_hash,
                    credits_info=credits_info,
                    job_id=job_id,
                    temp_fids_to_clean=temp_fids_to_clean,
                )
                return

        # حالت ۲: ارسال فوری از کانال پل (شامل لایه ۰ Userbot و فایل‌های سنگین MTProto — ۰ بایت مصرف Railway)
        if mode == "bridge_cache" and isinstance(data.get("bridge"), dict):
            await _stop_polling()
            if _is_job_cancelled(job_id):
                refunded = await _refund_credits_on_worker(credits_info)
                await _reply_or_edit(
                    context, chat_id, reply_to_id, status_msg, _cancel_notice(credits_info, refunded=refunded)
                )
                return

            meta = data.get("meta") or {}
            br_items = data["bridge"].get("items") or []
            br_h = int((br_items[0] or {}).get("quality_height") or 0) if br_items else 0
            caption_footer = _brand_footer(
                quality=q, quality_height=br_h, credits_info=credits_info
            )
            kb = _build_inline_keyboard(
                url_hash=url_hash,
                has_caption=_should_show_caption_btn(meta),
                music_button_mode=_resolve_music_button_mode(meta),
                current_quality=q,
                duration_sec=int(meta.get("max_video_duration") or 0),
                can_720=bool(meta.get("can_720")),
                can_1080=bool(meta.get("can_1080")),
                can_mp3=bool(meta.get("can_mp3")),
                cached_flags=cached_flags,
                settings=settings_dict,
            )
            ok_br, err_br = await _deliver_from_bridge(
                context=context,
                chat_id=chat_id,
                bridge_items=br_items,
                caption=caption_footer,
                reply_markup=kb,
                reply_to_id=reply_to_id,
            )
            if ok_br:
                await _safe_delete(status_msg)
                return
            await _refund_credits_on_worker(credits_info)
            await _reply_or_edit(context, chat_id, reply_to_id, status_msg, f"❌ {err_br}")
            return

        # حالت ۳: فایل استخراج‌شده جدید (extracted)
        await _stop_polling()
        slides: List[Dict[str, Any]] = data.get("slides") or []
        for s in slides:
            if s.get("temp_file_id"):
                temp_fids_to_clean.append(str(s["temp_file_id"]))

        if _is_job_cancelled(job_id):
            refunded = await _refund_credits_on_worker(credits_info)
            await _reply_or_edit(
                context, chat_id, reply_to_id, status_msg, _cancel_notice(credits_info, refunded=refunded)
            )
            return

        if not slides:
            await _refund_credits_on_worker(credits_info)
            await _reply_or_edit(context, chat_id, reply_to_id, status_msg, "❌ رسانه‌ای در این لینک پیدا نشد.")
            return

        cur_h = int(data.get("current_height") or 0)
        if status_msg:
            q_tag = f" ({cur_h}p)" if cur_h > 0 else (f" ({q}p)" if q in ("720", "1080") else "")
            await _safe_edit(
                status_msg,
                f"☁️ در حال آپلود به تلگرام{q_tag}...\n▰▰▰▰▰▰▰▰▰▱ 94%",
                reply_markup=_build_cancel_keyboard(job_id),
            )

        caption_footer = _brand_footer(
            quality=q, quality_height=cur_h, credits_info=credits_info
        )
        kb = _build_inline_keyboard(
            url_hash=url_hash,
            has_caption=_should_show_caption_btn(data),
            music_button_mode=_resolve_music_button_mode(data),
            current_quality=q,
            duration_sec=int(data.get("max_video_duration") or 0),
            can_720=bool(data.get("can_720")),
            can_1080=bool(data.get("can_1080")),
            can_mp3=bool(data.get("can_mp3")),
            cached_flags=cached_flags,
            settings=settings_dict,
        )

        valid_slides = [s for s in slides if s.get("delivery") != "too_large"]
        if not valid_slides:
            await _refund_credits_on_worker(credits_info)
            await _reply_or_edit(
                context, chat_id, reply_to_id, status_msg, "❌ حجم فایل‌های این پست بیش از سقف مجاز است."
            )
            return

        # ۳-الف: پست تک‌رسانه‌ای
        if len(valid_slides) == 1:
            if _is_job_cancelled(job_id):
                refunded = await _refund_credits_on_worker(credits_info)
                await _reply_or_edit(
                    context, chat_id, reply_to_id, status_msg, _cancel_notice(credits_info, refunded=refunded)
                )
                return

            s0 = valid_slides[0]
            delivery = s0.get("delivery") or "direct_url"
            s0_type = s0.get("media_type") or "video"
            s0_size = int(s0.get("size_bytes") or 0)
            s0_w = int(s0.get("width") or 0)
            s0_h = int(s0.get("height") or 0)
            s0_dur = int(s0.get("duration") or 0)

            if delivery == "bridge" and s0.get("bridge"):
                ok_br, err_br = await _deliver_from_bridge(
                    context, chat_id, [s0["bridge"]], caption_footer, kb, reply_to_id
                )
                if ok_br:
                    await _safe_delete(status_msg)
                    return
                await _refund_credits_on_worker(credits_info)
                await _reply_or_edit(context, chat_id, reply_to_id, status_msg, f"❌ {err_br}")
                return

            ok, fid, err = False, "", ""
            upload_started = False
            media_ref = str(
                (s0.get("temp_url") if delivery == "temp_url" else s0.get("direct_url")) or ""
            )
            url_size_cap = (4 * 1024 * 1024) if s0_type == "photo" else (19 * 1024 * 1024)

            if media_ref and not (delivery == "temp_url" and s0_size > url_size_cap):
                upload_started = True
                ok, fid, err = await _send_single_from_ref(
                    context=context,
                    chat_id=chat_id,
                    media_type=s0_type,
                    media_ref=media_ref,
                    caption=caption_footer,
                    reply_markup=kb,
                    reply_to_id=reply_to_id,
                    width=s0_w,
                    height=s0_h,
                    duration=s0_dur,
                )

            if not ok and delivery == "temp_url" and s0.get("temp_url") and not _is_job_cancelled(job_id):
                upload_started = True
                ok, fid, err = await _send_single_via_bytes_fallback(
                    context=context,
                    chat_id=chat_id,
                    media_type=s0_type,
                    download_url=str(s0["temp_url"]),
                    caption=caption_footer,
                    reply_markup=kb,
                    reply_to_id=reply_to_id,
                    width=s0_w,
                    height=s0_h,
                    duration=s0_dur,
                    job_id=job_id,
                )

            if not ok and delivery == "direct_url" and not _is_job_cancelled(job_id):
                prep = await _call_worker(
                    "POST",
                    "/api/prepare_temp",
                    payload={
                        "url": canonical_url,
                        "slide_indices": [int(s0.get("index") or 0)],
                        "use_bridge": True,
                        "quality": q,
                        "job_id": job_id,
                    },
                    timeout=140.0,
                )
                if _is_job_cancelled(job_id) or prep.get("cancelled"):
                    refunded = await _refund_credits_on_worker(credits_info) if not upload_started else False
                    await _reply_or_edit(
                        context,
                        chat_id,
                        reply_to_id,
                        status_msg,
                        _cancel_notice(credits_info, refunded=refunded, during_upload=upload_started),
                    )
                    return
                prep_slides = (prep.get("slides") or []) if prep.get("ok") else []
                for ps in prep_slides:
                    if ps.get("temp_file_id"):
                        temp_fids_to_clean.append(str(ps["temp_file_id"]))
                if prep_slides:
                    ps0 = prep_slides[0]
                    if ps0.get("delivery") == "bridge" and ps0.get("bridge"):
                        ok_br, err_br = await _deliver_from_bridge(
                            context, chat_id, [ps0["bridge"]], caption_footer, kb, reply_to_id
                        )
                        if ok_br:
                            await _safe_delete(status_msg)
                            return
                        err = err_br
                    elif ps0.get("temp_url"):
                        ps_size = int(ps0.get("size_bytes") or 0)
                        ps_type = ps0.get("media_type") or s0_type
                        ps_w = int(ps0.get("width") or s0_w)
                        ps_h = int(ps0.get("height") or s0_h)
                        ps_dur = int(ps0.get("duration") or s0_dur)
                        upload_started = True
                        if ps_size <= url_size_cap:
                            ok, fid, err = await _send_single_from_ref(
                                context=context,
                                chat_id=chat_id,
                                media_type=ps_type,
                                media_ref=str(ps0["temp_url"]),
                                caption=caption_footer,
                                reply_markup=kb,
                                reply_to_id=reply_to_id,
                                width=ps_w,
                                height=ps_h,
                                duration=ps_dur,
                            )
                        if not ok and not _is_job_cancelled(job_id):
                            ok, fid, err = await _send_single_via_bytes_fallback(
                                context=context,
                                chat_id=chat_id,
                                media_type=ps_type,
                                download_url=str(ps0["temp_url"]),
                                caption=caption_footer,
                                reply_markup=kb,
                                reply_to_id=reply_to_id,
                                width=ps_w,
                                height=ps_h,
                                duration=ps_dur,
                                job_id=job_id,
                            )

            if _is_job_cancelled(job_id) or err == "CANCELLED":
                refunded = await _refund_credits_on_worker(credits_info) if not upload_started else False
                await _reply_or_edit(
                    context,
                    chat_id,
                    reply_to_id,
                    status_msg,
                    _cancel_notice(credits_info, refunded=refunded, during_upload=upload_started),
                )
                return

            if ok:
                await _safe_delete(status_msg)
                if fid:
                    _fire_bg(
                        _save_main_social_cache(
                            cache_hash,
                            {
                                "is_slideshow": False,
                                "media_type": s0_type,
                                "file_id": fid,
                                "quality_height": int(s0.get("quality_height") or cur_h),
                            },
                        )
                    )
                return

            await _refund_credits_on_worker(credits_info)
            await _reply_or_edit(
                context, chat_id, reply_to_id, status_msg, f"❌ ارسال فایل ناموفق بود: {err or 'خطای موقت تلگرام'}"
            )
            return

        # ۳-ب: پست چنداسلایدی (Slideshow)
        if _is_job_cancelled(job_id):
            refunded = await _refund_credits_on_worker(credits_info)
            await _reply_or_edit(
                context, chat_id, reply_to_id, status_msg, _cancel_notice(credits_info, refunded=refunded)
            )
            return

        bridge_only = [
            s["bridge"] for s in valid_slides if s.get("delivery") == "bridge" and s.get("bridge")
        ]
        if len(bridge_only) == len(valid_slides):
            ok_br, err_br = await _deliver_from_bridge(
                context, chat_id, bridge_only, caption_footer, kb, reply_to_id
            )
            if ok_br:
                await _safe_delete(status_msg)
                return
            await _refund_credits_on_worker(credits_info)
            await _reply_or_edit(context, chat_id, reply_to_id, status_msg, f"❌ {err_br}")
            return

        slide_items = _slides_to_items(valid_slides)
        ok_sl, fids_sl, err_sl = await _deliver_slideshow_with_fallback(
            context, chat_id, slide_items, caption_footer, kb, reply_to_id
        )

        if (
            not ok_sl
            and any(s.get("delivery") == "direct_url" for s in valid_slides)
            and not _is_job_cancelled(job_id)
        ):
            indices = [int(s.get("index", i)) for i, s in enumerate(valid_slides)]
            prep = await _call_worker(
                "POST",
                "/api/prepare_temp",
                payload={
                    "url": canonical_url,
                    "slide_indices": indices,
                    "use_bridge": True,
                    "quality": q,
                    "job_id": job_id,
                },
                timeout=140.0,
            )
            if _is_job_cancelled(job_id) or prep.get("cancelled"):
                await _reply_or_edit(
                    context,
                    chat_id,
                    reply_to_id,
                    status_msg,
                    _cancel_notice(credits_info, refunded=False, during_upload=True),
                )
                return
            if prep.get("ok") and prep.get("slides"):
                for ps in prep["slides"]:
                    if ps.get("temp_file_id"):
                        temp_fids_to_clean.append(str(ps["temp_file_id"]))
                prep_valid = [s for s in prep["slides"] if s.get("delivery") != "too_large"]
                prep_items = _slides_to_items(prep_valid)
                if prep_items:
                    ok_sl, fids_sl, err_sl = await _deliver_slideshow_with_fallback(
                        context, chat_id, prep_items, caption_footer, kb, reply_to_id
                    )

        if ok_sl:
            await _safe_delete(status_msg)
            if fids_sl:
                _fire_bg(
                    _save_main_social_cache(cache_hash, {"is_slideshow": True, "slides": fids_sl})
                )
            return

        await _refund_credits_on_worker(credits_info)
        await _reply_or_edit(
            context,
            chat_id,
            reply_to_id,
            status_msg,
            f"❌ خطا در ارسال پست اسلایدی: {err_sl or 'مشکل موقت در ارتباط با تلگرام'}",
        )
    finally:
        await _stop_polling()
        if temp_fids_to_clean:
            _fire_bg(_delete_temp_files_on_worker(temp_fids_to_clean))


async def handle_social_link_message(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    raw_url: str,
    want_music_directly: bool = False,
) -> bool:
    if not is_worker_configured() or not update.effective_chat or not update.effective_message:
        return False

    chat_id = update.effective_chat.id
    chat_type = str(update.effective_chat.type or "private")
    user_id = int(update.effective_user.id) if update.effective_user else 0
    reply_to_id = update.effective_message.message_id

    if want_music_directly:
        await _run_music_recognition_flow(
            context=context,
            chat_id=chat_id,
            reply_to_id=reply_to_id,
            raw_url=raw_url,
            user_id=user_id,
            force_audio_scan=True,
        )
        return True

    await _execute_social_download(
        context=context,
        chat_id=chat_id,
        reply_to_id=reply_to_id,
        raw_url=raw_url,
        quality="standard",
        user_id=user_id,
        chat_type=chat_type,
    )
    return True


# =========================================================
# ۷. تشخیص موزیک + ارسال آنی از آرشیو دائمی + دکمه ۳ مرحله‌ای «موزیک اشتباه بود؟»
# =========================================================

async def _deliver_recognized_music_response(
    context: ContextTypes.DEFAULT_TYPE,
    chat_id: int,
    reply_to_id: Optional[int],
    status_msg: Optional[Message],
    res: Dict[str, Any],
) -> None:
    """تحویل یکپارچه خروجی /api/recognize و /api/music_retry به همراه دکمه ۳ مرحله‌ای."""
    temp_fid = ""
    try:
        if not res.get("ok"):
            if res.get("exhausted"):
                await _reply_or_edit(
                    context, chat_id, reply_to_id, status_msg, str(res.get("error") or MUSIC_EXHAUSTED_MESSAGE)
                )
                return
            if res.get("can_retry_more") and res.get("retry_token"):
                step = int(res.get("retry_step") or 1)
                max_r = int(res.get("max_retries") or MAX_MUSIC_RETRIES)
                kb_more = InlineKeyboardMarkup(
                    [
                        [
                            InlineKeyboardButton(
                                f"🔄 بررسی بخش دیگر ویدیو ({step + 1} از {max_r})",
                                callback_data=f"soc_mretry:{res['retry_token']}",
                            )
                        ]
                    ]
                )
                await _reply_or_edit(
                    context,
                    chat_id,
                    reply_to_id,
                    status_msg,
                    f"⚠️ {res.get('error') or 'در این بخش از ویدیو موزیک جدیدی پیدا نشد.'}",
                    reply_markup=kb_more,
                )
                return
            await _reply_or_edit(
                context,
                chat_id,
                reply_to_id,
                status_msg,
                f"❌ {res.get('error') or 'موزیک مشخصی در این ویدیو شناسایی نشد.'}",
            )
            return

        recognized = res.get("recognized") or {}
        music = res.get("music") or {}
        temp_fid = str(music.get("temp_file_id") or "")
        retry_token = str(res.get("retry_token") or "")
        retry_step = int(res.get("retry_step") or 0)
        max_retries = int(res.get("max_retries") or MAX_MUSIC_RETRIES)
        retry_kb = _build_music_retry_keyboard(retry_token, step=retry_step, max_retries=max_retries)

        artist = str(music.get("artist") or recognized.get("artist") or "").strip()
        title = str(music.get("title") or recognized.get("title") or "").strip()
        display = (
            f"{artist} - {title}"
            if (artist and title)
            else (title or artist or str(recognized.get("lyrics_query") or "موزیک"))
        )

        if not music.get("ok"):
            if retry_step >= max_retries:
                await _reply_or_edit(context, chat_id, reply_to_id, status_msg, MUSIC_EXHAUSTED_MESSAGE)
            else:
                await _reply_or_edit(
                    context,
                    chat_id,
                    reply_to_id,
                    status_msg,
                    f"🎵 نام آهنگ شناسایی‌شده:\n<b>{html.escape(display)}</b>\n\n⚠️ فایل کامل MP3 این آهنگ در منابع پیدا نشد.",
                    parse_mode=ParseMode.HTML,
                    reply_markup=retry_kb,
                )
            return

        caption_audio = f"🎵 <b>{html.escape(display)}</b>\n{_brand_footer()}"
        track_hash = str(music.get("track_hash") or "")
        duration = int(music.get("duration") or 0) or None

        # ۱) ارسال آنی از کانال آرشیو دائمی (۰ بایت ترافیک Railway، زیر ۲۰۰ms)
        arch_ch = int(music.get("archive_channel_id") or 0)
        arch_mid = int(music.get("archive_message_id") or 0)
        if arch_ch and arch_mid:
            ok_ar, _ = await _deliver_from_bridge(
                context=context,
                chat_id=chat_id,
                bridge_items=[{"channel_id": arch_ch, "message_id": arch_mid}],
                caption=caption_audio,
                reply_markup=retry_kb,
                reply_to_id=reply_to_id,
                parse_mode=ParseMode.HTML,
            )
            if ok_ar:
                await _safe_delete(status_msg)
                return

        # ۲) ارسال آنی از کش file_id
        cached_fid = str(music.get("cached_file_id") or "")
        if cached_fid:
            try:
                await context.bot.send_audio(
                    chat_id=chat_id,
                    audio=cached_fid,
                    caption=caption_audio,
                    parse_mode=ParseMode.HTML,
                    reply_markup=retry_kb,
                    reply_to_message_id=reply_to_id,
                    allow_sending_without_reply=True,
                )
                await _safe_delete(status_msg)
                return
            except TelegramError as exc:
                log.info("Cached main music file_id failed (%s); falling back to temp_url", exc)

        # ۳) ارسال از temp_url (با پشتیبان آپلود مستقیم بایت‌ها)
        temp_url = str(music.get("temp_url") or "")
        if temp_url:
            try:
                sent_msg = await context.bot.send_audio(
                    chat_id=chat_id,
                    audio=temp_url,
                    caption=caption_audio,
                    parse_mode=ParseMode.HTML,
                    title=title or display,
                    performer=artist or _brand_tag(),
                    duration=duration,
                    reply_markup=retry_kb,
                    reply_to_message_id=reply_to_id,
                    allow_sending_without_reply=True,
                    read_timeout=90.0,
                    write_timeout=90.0,
                )
                await _safe_delete(status_msg)
                _, new_fid = _extract_file_id_from_ptb_msg(sent_msg)
                if new_fid and track_hash:
                    _fire_bg(
                        _save_main_music_cache(
                            track_hash,
                            {
                                "file_id": new_fid,
                                "artist": artist,
                                "title": title,
                                "duration": duration or 0,
                                "cover_url": str(music.get("cover_url") or ""),
                            },
                        )
                    )
                return
            except TelegramError:
                try:
                    dl_resp = await _get_http().get(temp_url, timeout=60.0)
                    if dl_resp.status_code == 200 and len(dl_resp.content) > 4096:
                        sent_msg = await context.bot.send_audio(
                            chat_id=chat_id,
                            audio=dl_resp.content,
                            filename=str(music.get("filename") or "music.mp3"),
                            caption=caption_audio,
                            parse_mode=ParseMode.HTML,
                            title=title or display,
                            performer=artist or _brand_tag(),
                            duration=duration,
                            reply_markup=retry_kb,
                            reply_to_message_id=reply_to_id,
                            allow_sending_without_reply=True,
                            read_timeout=90.0,
                            write_timeout=90.0,
                        )
                        await _safe_delete(status_msg)
                        _, new_fid = _extract_file_id_from_ptb_msg(sent_msg)
                        if new_fid and track_hash:
                            _fire_bg(
                                _save_main_music_cache(
                                    track_hash,
                                    {
                                        "file_id": new_fid,
                                        "artist": artist,
                                        "title": title,
                                        "duration": duration or 0,
                                    },
                                )
                            )
                        return
                except Exception as exc2:
                    log.warning("Fallback audio bytes upload failed: %s", exc2)

        await _reply_or_edit(
            context,
            chat_id,
            reply_to_id,
            status_msg,
            f"🎵 <b>{html.escape(display)}</b>\n❌ خطا در ارسال فایل صوتی.",
            parse_mode=ParseMode.HTML,
            reply_markup=retry_kb,
        )
    finally:
        if temp_fid:
            _fire_bg(_delete_temp_files_on_worker([temp_fid]))


async def _run_music_recognition_flow(
    context: ContextTypes.DEFAULT_TYPE,
    chat_id: int,
    reply_to_id: Optional[int],
    raw_url: str,
    user_id: int = 0,
    force_audio_scan: bool = False,
) -> None:
    try:
        await context.bot.send_chat_action(chat_id=chat_id, action=ChatAction.UPLOAD_VOICE)
    except Exception:
        pass

    status_msg = await context.bot.send_message(
        chat_id=chat_id,
        text="🎵 در حال شناسایی و دریافت موزیک...",
        reply_to_message_id=reply_to_id,
        allow_sending_without_reply=True,
    )

    res = await _call_worker(
        "POST",
        "/api/recognize",
        payload={
            "url": raw_url,
            "bot_tag": BOT_TAG,
            "brand_tag": _brand_tag(),
            "download_mp3": True,
            "force_audio_scan": force_audio_scan,
            "user_id": int(user_id or 0),
        },
        timeout=135.0,
    )
    await _deliver_recognized_music_response(context, chat_id, reply_to_id, status_msg, res)


async def _run_music_retry_flow(
    context: ContextTypes.DEFAULT_TYPE,
    chat_id: int,
    reply_to_id: Optional[int],
    retry_token: str,
) -> None:
    try:
        await context.bot.send_chat_action(chat_id=chat_id, action=ChatAction.UPLOAD_VOICE)
    except Exception:
        pass

    status_msg = await context.bot.send_message(
        chat_id=chat_id,
        text="🔄 در حال بررسی مجدد ویدیو و جستجوی موزیک جایگزین...",
        reply_to_message_id=reply_to_id,
        allow_sending_without_reply=True,
    )

    res = await _call_worker(
        "POST",
        "/api/music_retry",
        payload={
            "retry_token": retry_token,
            "bot_tag": BOT_TAG,
            "brand_tag": _brand_tag(),
        },
        timeout=135.0,
    )
    await _deliver_recognized_music_response(context, chat_id, reply_to_id, status_msg, res)


# =========================================================
# ۸. هندلر دکمه‌های شیشه‌ای (ایمن در برابر خواب Serverless)، /credits و /worker
# =========================================================

async def handle_social_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if not query or not query.data:
        return

    data = query.data
    chat_obj = query.message.chat if query.message else update.effective_chat
    chat_id = chat_obj.id if chat_obj else 0
    chat_type = str(chat_obj.type or "private") if chat_obj else "private"
    user_id = int(query.from_user.id) if query.from_user else 0
    reply_to_id = query.message.message_id if query.message else None
    if not chat_id:
        await _safe_answer(query)
        return

    # ۱) لغو فوری عملیات دانلود/آپلود
    if data.startswith("soc_cancel:"):
        job_id = data.split(":", 1)[1].strip()
        _mark_job_cancelled(job_id)
        await _safe_answer(query, "در حال لغو عملیات...")
        await _call_worker("POST", f"/api/job/{job_id}/cancel", timeout=10.0)
        return

    # ۲) دکمه ۳ مرحله‌ای «❌ موزیک اشتباه بود؟»
    if data.startswith("soc_mretry:"):
        if user_id and user_id in _active_callback_users:
            await _safe_answer(
                query,
                "⏳ یک جستجوی دیگر برای شما در حال انجام است؛ چند لحظه صبر کنید.",
                show_alert=True,
            )
            return

        retry_token = data.split(":", 1)[1].strip()
        await _safe_answer(query, "در حال بررسی مجدد...")
        if query.message:
            try:
                await query.message.edit_reply_markup(reply_markup=None)
            except Exception:
                pass

        if user_id:
            _active_callback_users.add(user_id)
        try:
            await _run_music_retry_flow(
                context=context,
                chat_id=chat_id,
                reply_to_id=reply_to_id,
                retry_token=retry_token,
            )
        finally:
            if user_id:
                _active_callback_users.discard(user_id)
        return

    # ۳) دریافت کپشن (همراه با استخراج تنبل در صورت خالی بودن کش)
    if data.startswith("soc_cap:"):
        url_hash = data.split(":", 1)[1].strip()
        await _safe_answer(query, "در حال دریافت کپشن...")
        bundle = await _fetch_meta_bundle(url_hash, lazy_caption=True)
        caption = bundle["caption"]
        if not caption:
            await context.bot.send_message(
                chat_id=chat_id,
                text="📝 این پست کپشنی ندارد یا کپشن آن در دسترس نیست.",
                reply_to_message_id=reply_to_id,
                allow_sending_without_reply=True,
            )
            return

        full_text = f"📝 کپشن پست:\n\n{caption}"
        for i in range(0, len(full_text), 3800):
            await context.bot.send_message(
                chat_id=chat_id,
                text=full_text[i : i + 3800],
                reply_to_message_id=reply_to_id if i == 0 else None,
                allow_sending_without_reply=True,
            )
        return

    # ۴) دکمه‌های کیفیت تفکیک‌شده (soc_720 / soc_1080 / soc_hd) و فایل صوتی (soc_mp3)
    if data.startswith(("soc_720:", "soc_1080:", "soc_hd:", "soc_mp3:")):
        if user_id and user_id in _active_callback_users:
            await _safe_answer(
                query,
                "⏳ یک درخواست دانلود دیگر برای شما در حال پردازش است؛ چند لحظه صبر کنید.",
                show_alert=True,
            )
            return

        prefix, url_hash = data.split(":", 1)
        url_hash = url_hash.strip()
        q_map = {
            "soc_720": "720",
            "soc_1080": "1080",
            "soc_hd": "hd",
            "soc_mp3": "mp3",
        }
        toast_map = {
            "soc_720": "در حال آماده‌سازی کیفیت 720p...",
            "soc_1080": "در حال آماده‌سازی کیفیت 1080p...",
            "soc_hd": "در حال آماده‌سازی نسخه باکیفیت...",
            "soc_mp3": "در حال آماده‌سازی فایل صوتی MP3...",
        }

        # پاسخ آنی به تلگرام پیش از هر فراخوانی شبکه (رفع کرش Query is too old روی خواب Serverless)
        await _safe_answer(query, toast_map.get(prefix, "در حال پردازش..."))

        if user_id:
            _active_callback_users.add(user_id)
        try:
            target_url = await _resolve_url_by_hash(url_hash)
            if not target_url:
                await context.bot.send_message(
                    chat_id=chat_id,
                    text="⚠️ اطلاعات این لینک منقضی شده است؛ لطفاً لینک را دوباره ارسال کنید.",
                    reply_to_message_id=reply_to_id,
                    allow_sending_without_reply=True,
                )
                return

            await _execute_social_download(
                context=context,
                chat_id=chat_id,
                reply_to_id=reply_to_id,
                raw_url=target_url,
                quality=q_map[prefix],
                user_id=user_id,
                chat_type=chat_type,
            )
        finally:
            if user_id:
                _active_callback_users.discard(user_id)
        return

    # ۵) تشخیص/دانلود موزیک
    if data.startswith("soc_rec:"):
        if user_id and user_id in _active_callback_users:
            await _safe_answer(
                query,
                "⏳ یک درخواست دیگر برای شما در حال پردازش است؛ چند لحظه صبر کنید.",
                show_alert=True,
            )
            return

        url_hash = data.split(":", 1)[1].strip()
        await _safe_answer(query, "در حال دریافت موزیک...")

        if user_id:
            _active_callback_users.add(user_id)
        try:
            target_url = await _resolve_url_by_hash(url_hash)
            if not target_url:
                await context.bot.send_message(
                    chat_id=chat_id,
                    text="⚠️ اطلاعات این لینک منقضی شده است؛ لطفاً لینک را دوباره ارسال کنید.",
                    reply_to_message_id=reply_to_id,
                    allow_sending_without_reply=True,
                )
                return

            await _run_music_recognition_flow(
                context=context,
                chat_id=chat_id,
                reply_to_id=reply_to_id,
                raw_url=target_url,
                user_id=user_id,
                force_audio_scan=False,
            )
        finally:
            if user_id:
                _active_callback_users.discard(user_id)
        return

    await _safe_answer(query)


async def handle_credits_command(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    if not update.effective_message or not update.effective_user:
        return
    if not is_worker_configured():
        await update.effective_message.reply_text("❌ سرویس دانلودر هنوز پیکربندی نشده است.")
        return

    uid = int(update.effective_user.id)
    is_adm = _is_admin_user(uid)
    res = await _call_worker(
        "GET",
        f"/api/credits/{uid}?is_admin={'true' if is_adm else 'false'}",
        timeout=20.0,
        retry_on_read_timeout=True,
    )
    if res.get("ok") and res.get("text_html"):
        await update.effective_message.reply_text(
            str(res["text_html"]), parse_mode=ParseMode.HTML
        )
    else:
        await update.effective_message.reply_text(
            f"❌ دریافت اطلاعات کردیت ناموفق بود: {res.get('error') or 'خطای موقت'}"
        )


async def handle_worker_status_command(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    if not update.effective_message:
        return
    if not is_worker_configured():
        await update.effective_message.reply_text(
            "❌ متغیرهای DOWNLOADER_WORKER_URL یا DOWNLOADER_WORKER_SECRET تنظیم نشده‌اند."
        )
        return

    wait_msg = await update.effective_message.reply_text("⏳ در حال تست ارتباط با سرور دانلودر...")
    res = await _call_worker(
        "GET",
        "/api/status?ping=true",
        timeout=25.0,
        retry_on_read_timeout=True,
    )
    if not res.get("ok"):
        await _safe_edit(wait_msg, f"❌ خطا در اتصال به Worker:\n{res.get('error')}")
        return

    uptime_min = int((res.get("uptime_sec") or 0) // 60)
    redis_info = res.get("redis") or {}
    cfg_info = res.get("config") or {}
    ub_info = res.get("userbot_pool") or {}
    c_set = res.get("credits_settings") or {}
    used_mb = int(res.get("global_daily_mb_used") or 0)
    cap_mb = int(c_set.get("global_daily_mb") or 2500)

    ub_txt = (
        f"✅ {ub_info.get('healthy_accounts', 0)}/{ub_info.get('total_accounts', 0)} سالم ({ub_info.get('target_bot', '')})"
        if (ub_info.get("configured") and c_set.get("userbot_enabled", True))
        else ("⚪ خاموش در پنل" if ub_info.get("configured") else "⚪ تنظیم‌نشده")
    )

    txt = (
        f"✅ <b>اتصال {_brand_tag()} به سرور دانلودر برقرار است</b>\n\n"
        f"🌐 Worker: <code>{html.escape(_worker_url())}</code>\n"
        f"⏱ آپتایم سرور دانلودر: <code>{uptime_min}</code> دقیقه\n"
        f"⚡ استخر Userbot: <b>{html.escape(ub_txt)}</b>\n"
        f"🎵 کانال آرشیو موزیک: {'✅ فعال' if cfg_info.get('music_archive_enabled') else '⚪ غیرفعال'}\n"
        f"🗄 اکانت‌های سالم Redis: <code>{redis_info.get('healthy_accounts', 0)}/{redis_info.get('total_accounts', 0)}</code>\n"
        f"🌉 کانال پل: {'✅ فعال' if cfg_info.get('bridge_channel_enabled') else '⚪ غیرفعال'}\n"
        f"🚀 سرویس MTProto (>50MB): {'✅ آماده' if cfg_info.get('mtproto_ready') else '⚪ غیرفعال/تنظیم‌نشده'}\n"
        f"📊 مصرف امروز سرور سنگین: <code>{used_mb}/{cap_mb} MB</code>"
    )
    await _safe_edit(wait_msg, txt, parse_mode=ParseMode.HTML)


async def _safe_answer(
    query: CallbackQuery, text: Optional[str] = None, show_alert: bool = False
) -> None:
    try:
        if text:
            await query.answer(text=text[:200], show_alert=show_alert)
        else:
            await query.answer()
    except TelegramError:
        pass


async def _safe_delete(msg: Optional[Message]) -> None:
    if not msg:
        return
    try:
        await msg.delete()
    except Exception:
        pass


async def _safe_edit(
    msg: Optional[Message],
    text: str,
    parse_mode: Optional[str] = None,
    reply_markup: Optional[InlineKeyboardMarkup] = None,
) -> None:
    if not msg:
        return
    try:
        await msg.edit_text(text[:4096], parse_mode=parse_mode, reply_markup=reply_markup)
    except BadRequest:
        pass
    except Exception:
        pass
