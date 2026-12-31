import asyncio
import base64
import hashlib
import json
import logging
import os
import re
import tempfile
import time
import uuid
from collections import OrderedDict
from html import unescape as html_unescape
from urllib.parse import quote_plus, unquote

import httpx

from config import (
    BOT_USERNAME,
    GROQ_ROUTER_MODEL,
    PROVIDERS,
    clean_api_key_list,
    clean_env,
    groq_client,
)

try:
    import yt_dlp
except ImportError:
    yt_dlp = None

logger = logging.getLogger(__name__)

SERPER_API_KEYS = clean_api_key_list("SERPER_API_KEYS", "SERPER_API_KEY")
UPSTASH_REDIS_REST_URL = clean_env("UPSTASH_REDIS_REST_URL").rstrip("/")
UPSTASH_REDIS_REST_TOKEN = clean_env("UPSTASH_REDIS_REST_TOKEN")
WORKER_URL = clean_env("DOWNLOADER_WORKER_URL").rstrip("/")
WORKER_SECRET = clean_env("DOWNLOADER_WORKER_SECRET")
MUSIC_PREFERRED_BITRATE = clean_env("MUSIC_PREFERRED_BITRATE", "320")
YT_COOKIES_B64 = clean_env("YT_COOKIES_B64")

MAX_MUSIC_BYTES = 20 * 1024 * 1024   # سقف ۲۰ مگابایت برای حفظ رم و سرعت آپلود روی Railway
MIN_MUSIC_BYTES = 350 * 1024         # رد کردن صفحات خطا یا فایل‌های خراب زیر ۳۵۰ کیلوبایت
MIN_DURATION_SEC = 50                # رد کردن دموها و پیش‌نمایش‌های ۳۰ ثانیه‌ای
MAX_DURATION_SEC = 750               # رد کردن پادکست‌ها و میکس‌های بالای ۱۲.۵ دقیقه
MUSIC_CACHE_TTL_SEC = 60 * 86400     # انقضای ۶۰ روزه برای کش file_id
MAX_MUSIC_MEM_CACHE = 300
SERPER_COOLDOWN_SEC = 3600.0

_http: httpx.AsyncClient | None = None
_http_loop_id: int | None = None
_redis_http: httpx.AsyncClient | None = None
_redis_loop_id: int | None = None
_serper_rr: int = 0
_serper_cooldowns: dict[str, float] = {}
_music_fid_mem_cache: OrderedDict[str, dict] = OrderedDict()
_archive_mem_cache: OrderedDict[str, dict] = OrderedDict()
_last_music_search_error: str = ""

_BROWSER_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/132.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "fa-IR,fa;q=0.9,en-US;q=0.8,en;q=0.7",
}

_MUSIC_TRIGGER_RE = re.compile(
    r"(?:آهنگ|اهنگ|موزیک|موسیقی|ترک|ترانه|ریمیکس|سینگل|فایل\s*صوتی|mp3|song|track|music)",
    re.IGNORECASE,
)
_MUSIC_ACTION_RE = re.compile(
    r"(?:بفرست|بفرستید|بفرستی|برام\s*بفرست|دانلود|پیدا\s*کن|بیار|پخش\s*کن|گوش\s*بدم|میخوام|می‌خوام|بده|send|download|find|play)",
    re.IGNORECASE,
)
_AI_CREATE_RE = re.compile(
    r"(?:بساز|بسازی|بسازید|تولید\s*کن|درست\s*کن|خلق\s*کن|ساخت\s*(?:آهنگ|موزیک)|با\s*هوش\s*مصنوعی|generate|create|compose)",
    re.IGNORECASE,
)
_LYRICS_OR_INFO_RE = re.compile(
    r"(?:متن\s*(?:آهنگ|اهنگ|موزیک|ترانه)|شعر\s*(?:آهنگ|ترانه)|ترجمه\s*(?:آهنگ|موزیک)|معنی\s*(?:آهنگ|موزیک)|درباره\s*(?:آهنگ|موزیک)|تاریخ\s*انتشار|کدوم\s*آلبوم|lyrics|meaning)",
    re.IGNORECASE,
)
_STRONG_DOWNLOAD_ACTION_RE = re.compile(
    r"(?:دانلود|بفرست(?:ی|ید)?|پخش\s*کن|گوش\s*بدم|download|play)",
    re.IGNORECASE,
)
_EXPLICIT_DOWNLOAD_WORD_RE = re.compile(r"(?:دانلود|download)", re.IGNORECASE)
_NON_MUSIC_MEDIA_RE = re.compile(
    r"(?:عکس|تصویر|ویدیو|ویدئو|فیلم|کلیپ|استیکر|گیف|ویس|صدا|فایل|پاورپوینت|اکسل|ورد|"
    r"پی\s*دی\s*اف|pdf|zip|rar|apk|برنامه|اپلیکیشن|نرم\s*افزار|بازی|فونت|کتاب|جزوه|مقاله|"
    r"کد|اسکریپت|پرامپت|لوگو|پوستر|بنر|لینک|سایت|آدرس|شماره|قیمت|لیست|جدول|متن|خلاصه|توضیح|مثال|ایده|"
    r"image|photo|picture|video|movie|clip|app|software|game|book|code|link|file)",
    re.IGNORECASE,
)

_PREFERRED_FA_DOMAINS = (
    "music-fa.com",
    "musics-fa.com",
    "upmusics.com",
    "rozmusic.com",
    "musicdel.ir",
    "nex1music.ir",
    "golsarmusic.ir",
    "behmusic.com",
    "pop-music.ir",
    "tabanmusic.com",
    "sakhamusic.ir",
    "myahang.com",
    "musicguitars.ir",
    "fazmusic.com",
    "sevilmusics.com",
    "ahanghaa.com",
    "birmusic.ir",
    "irmp3.ir",
)

_BLOCKED_SCRAPE_DOMAINS = (
    "youtube.com",
    "youtu.be",
    "instagram.com",
    "spotify.com",
    "music.apple.com",
    "soundcloud.com",
    "aparat.com",
    "wikipedia.org",
    "t.me",
    "telegram.me",
    "genius.com",
    "musixmatch.com",
    "namasha.com",
    "tamasha.com",
)

_PERSIAN_CHAR_RE = re.compile(r"[\u0600-\u06FF]")
_LATIN_CHAR_RE = re.compile(r"[A-Za-z]")
_JUNK_TITLE_RE = re.compile(
    r"\s*[\(\[](?:official\s*(?:music\s*)?(?:video|audio|lyric\s*video)|lyric\s*video|audio|hd|hq|320|128|mp3|full\s*version|original\s*mix)[\)\]]",
    re.IGNORECASE,
)

_FA_TO_LATIN_MAP = {
    "ا": "a", "آ": "a", "أ": "a", "إ": "e", "ب": "b", "پ": "p", "ت": "t", "ث": "s",
    "ج": "j", "چ": "ch", "ح": "h", "خ": "kh", "د": "d", "ذ": "z", "ر": "r", "ز": "z",
    "ژ": "zh", "س": "s", "ش": "sh", "ص": "s", "ض": "z", "ط": "t", "ظ": "z", "ع": "a",
    "غ": "gh", "ف": "f", "ق": "gh", "ک": "k", "ك": "k", "گ": "g", "ل": "l", "م": "m",
    "ن": "n", "و": "o", "ه": "h", "ة": "h", "ی": "i", "ي": "i", "ئ": "i", "\u200c": " ",
}


def _get_http() -> httpx.AsyncClient:
    global _http, _http_loop_id
    loop_id = id(asyncio.get_running_loop())
    if _http is None or _http.is_closed or _http_loop_id != loop_id:
        _http = httpx.AsyncClient(
            timeout=httpx.Timeout(25.0, connect=8.0),
            follow_redirects=True,
            headers=_BROWSER_HEADERS,
            limits=httpx.Limits(max_keepalive_connections=15, max_connections=30),
        )
        _http_loop_id = loop_id
    return _http


def _get_redis_http() -> httpx.AsyncClient:
    global _redis_http, _redis_loop_id
    loop_id = id(asyncio.get_running_loop())
    if _redis_http is None or _redis_http.is_closed or _redis_loop_id != loop_id:
        _redis_http = httpx.AsyncClient(
            timeout=httpx.Timeout(8.0, connect=4.0),
            limits=httpx.Limits(max_keepalive_connections=10, max_connections=20),
        )
        _redis_loop_id = loop_id
    return _redis_http


async def close_music_search_http() -> None:
    global _http, _http_loop_id, _redis_http, _redis_loop_id
    for cli in (_http, _redis_http):
        if cli and not cli.is_closed:
            try:
                await cli.aclose()
            except Exception:
                pass
    _http = None
    _http_loop_id = None
    _redis_http = None
    _redis_loop_id = None


async def _redis_cmd(*args):
    if not UPSTASH_REDIS_REST_URL or not UPSTASH_REDIS_REST_TOKEN:
        return None
    try:
        resp = await _get_redis_http().post(
            UPSTASH_REDIS_REST_URL,
            headers={"Authorization": f"Bearer {UPSTASH_REDIS_REST_TOKEN}"},
            json=list(args),
        )
        if resp.status_code == 200:
            return resp.json().get("result")
    except Exception as exc:
        logger.warning("MusicSearch Redis error (%s): %s", args[0], exc)
    return None


def get_music_search_status() -> str:
    now = time.monotonic()
    ready = sum(1 for k in SERPER_API_KEYS if _serper_cooldowns.get(k, 0.0) <= now)
    serper_info = f"Serper ({ready}/{len(SERPER_API_KEYS)} کلید آماده)" if SERPER_API_KEYS else "بدون Serper"
    ytdlp_info = "yt-dlp ✅" if yt_dlp else "yt-dlp ❌"
    return f"✅ فعال [{serper_info} | {ytdlp_info} | آرشیو دائمی دوکلیدی]"


def get_last_music_search_error() -> str:
    return _last_music_search_error


# ==============================================================================
# ۱. نرمال‌سازی، تضمین انگلیسی بودن عنوان و کلیدهای آرشیو دائمی دوکلیدی
# ==============================================================================
def _is_clean_english(text: str) -> bool:
    s = (text or "").strip()
    return bool(s and _LATIN_CHAR_RE.search(s) and not _PERSIAN_CHAR_RE.search(s))


def _transliterate_fa_to_en(text: str) -> str:
    out = []
    src = (text or "").strip()
    for idx, ch in enumerate(src):
        if ch == "و" and (idx == 0 or src[idx - 1].isspace()):
            out.append("v")
        elif ch in _FA_TO_LATIN_MAP:
            out.append(_FA_TO_LATIN_MAP[ch])
        elif ch.isascii() and (ch.isalnum() or ch in " -'&()"):
            out.append(ch)
        else:
            out.append(" ")
    cleaned = re.sub(r"\s+", " ", "".join(out)).strip()
    return cleaned.title() if cleaned else "Music Track"


def clean_english_title(title: str, fallback: str = "") -> str:
    for candidate in (title, fallback):
        s = (candidate or "").strip()
        s = _JUNK_TITLE_RE.sub("", s)
        s = re.sub(r"\s*[-|–—]\s*(?:official|full|mp3|320|128).*$", "", s, flags=re.IGNORECASE)
        s = re.sub(r"\s+", " ", s).strip(" -_|")
        if _is_clean_english(s):
            return s[:85]
    return _transliterate_fa_to_en(title or fallback)[:85]


def _normalize_track_part(raw: str) -> str:
    """دقیقاً منطبق با normalize_persian_text در Octa-Downloader/redis_pool.py"""
    if not raw:
        return ""
    text = (
        raw.strip()
        .lower()
        .replace("\u200c", " ")
        .replace("ي", "ی")
        .replace("ى", "ی")
        .replace("ك", "ک")
        .replace("ۀ", "ه")
        .replace("ة", "ه")
    )
    text = re.sub(r"[\u064b-\u065f\u0670]", "", text)
    text = re.sub(r"[^\w\s\u0600-\u06ff]+", " ", text)
    return re.sub(r"\s+", " ", text).strip()


def _compute_unified_track_hash(artist: str, title: str) -> str:
    """هش ۱۶ کاراکتری دقیقاً یکسان با compute_track_hash در Octa-Downloader"""
    seed = f"{_normalize_track_part(artist)}|{_normalize_track_part(title)}"
    return hashlib.sha256(seed.encode("utf-8")).hexdigest()[:16]


def _make_unified_cache_key(artist_en: str, title_en: str) -> str:
    return f"octa:music_fid:main:{_compute_unified_track_hash(artist_en, title_en)}"


def _make_legacy_cache_key(artist_en: str, title_en: str) -> str:
    raw = f"{artist_en.lower().strip()}::{title_en.lower().strip()}"
    norm = re.sub(r"[^a-z0-9]+", "_", raw).strip("_")
    digest = hashlib.md5(raw.encode("utf-8")).hexdigest()[:10]
    return f"octa:music_fid:{norm[:40]}:{digest}"


def _put_lru(cache: OrderedDict, key: str, data: dict) -> None:
    cache[key] = dict(data)
    cache.move_to_end(key)
    while len(cache) > MAX_MUSIC_MEM_CACHE:
        cache.popitem(last=False)


async def lookup_permanent_music_archive(
    artist_en: str = "",
    title_en: str = "",
    artist_fa: str = "",
    title_fa: str = "",
    shazam_key: str = "",
) -> dict | None:
    """
    جستجوی آنی در آرشیو دائمی دوکلیدی موزیک (مشترک بین @AIOctabot و @octadownloaderbot):
    ۱) ابتدا کش RAM
    ۲) استعلام از Worker API (/api/music_archive/lookup — سازگار با استخر چنداکانتی Redis)
    ۳) Fallback مستقیم روی Upstash Redis برای هر سه کلید (shazam_key + هش انگلیسی + هش فارسی)
    """
    clean_shz = str(shazam_key or "").strip()
    th_en = _compute_unified_track_hash(artist_en, title_en) if (artist_en or title_en) else ""
    th_fa = _compute_unified_track_hash(artist_fa, title_fa) if (artist_fa or title_fa) else ""

    lookup_keys: list[str] = []
    if clean_shz:
        lookup_keys.append(f"octa:m_arch:shz:{clean_shz}")
    if th_en:
        lookup_keys.append(f"octa:m_arch:txt:{th_en}")
    if th_fa and th_fa != th_en:
        lookup_keys.append(f"octa:m_arch:txt:{th_fa}")

    for k in lookup_keys:
        if k in _archive_mem_cache:
            _archive_mem_cache.move_to_end(k)
            return dict(_archive_mem_cache[k])

    # ۱) استعلام سریع از Worker API (روی تمام نودهای استخر Redis)
    if WORKER_URL and WORKER_SECRET:
        try:
            params: dict[str, str] = {}
            if clean_shz:
                params["shazam_key"] = clean_shz
            if th_en:
                params["track_hash"] = th_en
            resp = await _get_redis_http().get(
                f"{WORKER_URL}/api/music_archive/lookup",
                headers={"X-Worker-Secret": WORKER_SECRET},
                params=params,
                timeout=4.5,
            )
            if resp.status_code == 200:
                payload = resp.json()
                entry = (payload or {}).get("entry")
                if isinstance(entry, dict) and entry.get("channel_id") and entry.get("message_id"):
                    for k in lookup_keys:
                        _put_lru(_archive_mem_cache, k, entry)
                    return dict(entry)

            if th_fa and th_fa != th_en:
                resp2 = await _get_redis_http().get(
                    f"{WORKER_URL}/api/music_archive/lookup",
                    headers={"X-Worker-Secret": WORKER_SECRET},
                    params={"track_hash": th_fa},
                    timeout=4.5,
                )
                if resp2.status_code == 200:
                    entry2 = (resp2.json() or {}).get("entry")
                    if isinstance(entry2, dict) and entry2.get("channel_id") and entry2.get("message_id"):
                        for k in lookup_keys:
                            _put_lru(_archive_mem_cache, k, entry2)
                        return dict(entry2)
        except Exception as exc:
            logger.debug("Worker archive lookup skipped: %s", exc)

    # ۲) Fallback مستقیم روی Upstash Redis
    for k in lookup_keys:
        raw = await _redis_cmd("GET", k)
        if isinstance(raw, str) and raw.strip():
            try:
                entry = json.loads(raw)
                if isinstance(entry, dict) and entry.get("channel_id") and entry.get("message_id"):
                    for lk in lookup_keys:
                        _put_lru(_archive_mem_cache, lk, entry)
                    return dict(entry)
            except Exception:
                pass

    return None


async def save_permanent_archive_entry(
    channel_id: int,
    message_id: int,
    artist_en: str = "",
    title_en: str = "",
    artist_fa: str = "",
    title_fa: str = "",
    shazam_key: str = "",
    duration: int = 0,
    cover_url: str = "",
    source: str = "organic_main",
) -> None:
    """ثبت دائمی (بدون انقضا) آهنگ در آرشیو مشترک از طریق استخر ۱۲ نودی Worker."""
    if not channel_id or not message_id:
        return

    clean_shz = str(shazam_key or "").strip()
    th_en = _compute_unified_track_hash(artist_en, title_en) if (artist_en or title_en) else ""
    th_fa = _compute_unified_track_hash(artist_fa, title_fa) if (artist_fa or title_fa) else ""

    payload = {
        "channel_id": int(channel_id),
        "message_id": int(message_id),
        "shazam_key": clean_shz,
        "track_hash": th_en or th_fa,
        "artist": (artist_fa or artist_en or "").strip(),
        "title": (title_fa or title_en or "").strip(),
        "duration": int(duration or 0),
        "cover_url": (cover_url or "").strip(),
        "source": source,
        "ts": int(time.time()),
    }

    keys_to_write: list[str] = []
    if th_en:
        keys_to_write.append(f"octa:m_arch:txt:{th_en}")
    if th_fa and th_fa != th_en:
        keys_to_write.append(f"octa:m_arch:txt:{th_fa}")
    if clean_shz:
        keys_to_write.append(f"octa:m_arch:shz:{clean_shz}")

    for k in keys_to_write:
        _put_lru(_archive_mem_cache, k, payload)

    # ۱) ارسال به Worker API تا روی استخر ۱۲ دیتابیسی Upstash ثبت شود
    if WORKER_URL and WORKER_SECRET:
        try:
            resp = await _get_redis_http().post(
                f"{WORKER_URL}/api/music_archive/save",
                headers={
                    "X-Worker-Secret": WORKER_SECRET,
                    "Content-Type": "application/json",
                },
                json={
                    "channel_id": int(channel_id),
                    "message_id": int(message_id),
                    "artist": artist_en or artist_fa,
                    "title": title_en or title_fa,
                    "alt_artist": artist_fa,
                    "alt_title": title_fa,
                    "shazam_key": clean_shz,
                    "duration": int(duration or 0),
                    "cover_url": (cover_url or "").strip(),
                    "source": source,
                },
                timeout=10.0,
            )
            if resp.status_code == 200 and (resp.json() or {}).get("ok"):
                return
        except Exception as exc:
            logger.debug("Worker archive save failed; falling back to Core Redis: %s", exc)

    # ۲) Fallback روی Core فقط در صورت در دسترس نبودن Worker
    if keys_to_write:
        encoded = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
        await asyncio.gather(
            *(_redis_cmd("SET", k, encoded) for k in keys_to_write),
            return_exceptions=True,
        )


async def get_cached_music_entry(artist_en: str, title_en: str) -> dict | None:
    unified_key = _make_unified_cache_key(artist_en, title_en)
    if unified_key in _music_fid_mem_cache:
        _music_fid_mem_cache.move_to_end(unified_key)
        return dict(_music_fid_mem_cache[unified_key])

    legacy_key = _make_legacy_cache_key(artist_en, title_en)
    for key in (unified_key, legacy_key):
        raw = await _redis_cmd("GET", key)
        if isinstance(raw, str) and raw.strip():
            try:
                data = json.loads(raw)
                if isinstance(data, dict) and data.get("file_id"):
                    _put_lru(_music_fid_mem_cache, unified_key, data)
                    return dict(data)
            except Exception:
                pass
    return None


async def save_cached_music_entry(artist_en: str, title_en: str, entry: dict) -> None:
    if not entry.get("file_id"):
        return
    track_hash = _compute_unified_track_hash(artist_en, title_en)
    unified_key = f"octa:music_fid:main:{track_hash}"
    payload = {
        **entry,
        "artist": entry.get("artist") or artist_en,
        "title": entry.get("title") or entry.get("title_en") or title_en,
        "ts": int(time.time()),
    }
    _put_lru(_music_fid_mem_cache, unified_key, payload)

    # وقتی Worker متصل است، کش فقط در استخر ۱۲ نودی Worker ذخیره می‌شود تا سهمیه Core Redis مصرف نشود
    if WORKER_URL and WORKER_SECRET:
        try:
            resp = await _get_redis_http().post(
                f"{WORKER_URL}/api/cache/music",
                headers={
                    "X-Worker-Secret": WORKER_SECRET,
                    "Content-Type": "application/json",
                },
                json={"track_hash": track_hash, "bot_tag": "main", "payload": payload},
                timeout=8.0,
            )
            if resp.status_code == 200 and (resp.json() or {}).get("ok"):
                return
        except Exception as exc:
            logger.debug("Worker music cache save failed; falling back to Core Redis: %s", exc)

    await _redis_cmd("SET", unified_key, json.dumps(payload, ensure_ascii=False), "EX", MUSIC_CACHE_TTL_SEC)


# ==============================================================================
# ۲. تشخیص هوشمند درخواست دانلود آهنگ واقعی + سپر قطعی ضد سقوط به AI Music
# ==============================================================================
def is_explicit_music_download_intent(text: str) -> bool:
    norm = (text or "").replace("ي", "ی").replace("ك", "ک").strip()
    if not norm or len(norm) > 160:
        return False
    if _AI_CREATE_RE.search(norm) or _LYRICS_OR_INFO_RE.search(norm) or _NON_MUSIC_MEDIA_RE.search(norm):
        return False
    return bool(_EXPLICIT_DOWNLOAD_WORD_RE.search(norm) and _MUSIC_TRIGGER_RE.search(norm))


def build_fallback_music_request(user_text: str) -> dict | None:
    norm = (user_text or "").replace("ي", "ی").replace("ك", "ک").strip()
    cleaned = re.sub(
        r"(?:دانلود|بفرست(?:ی|ید)?|پخش\s*کن|برام|برای\s*من|لطف[ااً]?|آهنگ|اهنگ|موزیک|موسیقی|ترانه|ترک|جدید|کامل|با\s*کیفیت|mp3|download|send|song|music|track)",
        " ",
        norm,
        flags=re.IGNORECASE,
    )
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" -–—:،.؟?!")
    if not cleaned:
        return None

    # فقط وقتی کلمات دیگر باقی می‌مانند، «یک/یه/رو/را» حذف شود تا «دانلود آهنگ یه» خالی نشود
    trimmed = re.sub(r"\b(?:رو|را|یک|یه)\b", " ", cleaned)
    trimmed = re.sub(r"\s+", " ", trimmed).strip(" -–—:،.؟?!")
    if len(trimmed) >= 2:
        cleaned = trimmed
    elif len(cleaned) < 2:
        return None

    is_remix = bool(re.search(r"(?:ریمیکس|remix)", norm, re.IGNORECASE))
    is_persian = bool(_PERSIAN_CHAR_RE.search(cleaned))

    song_part = cleaned
    artist_part = ""
    split_m = re.search(r"\s+(?:از|by)\s+", cleaned, flags=re.IGNORECASE)
    if split_m:
        left = cleaned[:split_m.start()].strip()
        right = cleaned[split_m.end():].strip()
        if left and right:
            song_part = left
            artist_part = right
        elif right:
            song_part = ""
            artist_part = right

    song_fa = song_part if is_persian else ""
    artist_fa = artist_part if is_persian else ""
    song_en = clean_english_title(song_part, song_fa) if song_part else ""
    artist_en = clean_english_title(artist_part, artist_fa) if artist_part else ""
    is_ambiguous = (not artist_en and not artist_fa) or (not song_en and not song_fa)
    query_fa = f"دانلود آهنگ {song_fa} {artist_fa}".strip() if is_persian else ""

    return {
        "is_ambiguous": is_ambiguous,
        "needs_confirmation": True,
        "is_persian": is_persian,
        "is_remix": is_remix,
        "song_title_en": song_en,
        "artist_en": artist_en,
        "song_title_fa": song_fa,
        "artist_fa": artist_fa,
        "corrected_song_en": "",
        "corrected_artist_en": "",
        "corrected_song_fa": "",
        "corrected_artist_fa": "",
        "query_fa": query_fa,
        "raw_query": user_text.strip(),
    }


def _might_be_music_search(text: str) -> bool:
    norm = (text or "").replace("ي", "ی").replace("ك", "ک").strip()
    if not norm or len(norm) > 220:
        return False
    if _LYRICS_OR_INFO_RE.search(norm):
        return False
    if _AI_CREATE_RE.search(norm) and not re.search(r"(?:دانلود|بفرست|send|download)", norm, re.IGNORECASE):
        return False

    words = norm.split()
    has_music_word = bool(_MUSIC_TRIGGER_RE.search(norm))
    has_action = bool(_MUSIC_ACTION_RE.search(norm))

    if has_music_word and (has_action or len(words) <= 10):
        return True

    if (
        2 <= len(words) <= 9
        and _STRONG_DOWNLOAD_ACTION_RE.search(norm)
        and not _NON_MUSIC_MEDIA_RE.search(norm)
    ):
        return True

    return False


async def _call_fast_json_llm(system_msg: str, user_msg: str) -> dict | None:
    candidates = []
    if groq_client:
        candidates.append((groq_client, GROQ_ROUTER_MODEL, 8.0))
    for p in PROVIDERS:
        if p["models"]:
            candidates.append((p["client"], p["models"][0], 10.0))

    for client, model, timeout in candidates[:3]:
        try:
            resp = await asyncio.wait_for(
                client.chat.completions.create(
                    model=model,
                    messages=[
                        {"role": "system", "content": system_msg},
                        {"role": "user", "content": user_msg},
                    ],
                    temperature=0.0,
                    max_tokens=320,
                    timeout=timeout,
                ),
                timeout=timeout + 2.0,
            )
            content = (resp.choices[0].message.content or "").strip()
            m = re.search(r"\{.*\}", content, flags=re.DOTALL)
            if m:
                return json.loads(m.group(0))
        except Exception as exc:
            logger.warning("Music intent LLM (%s) failed: %s", model, exc)
    return None


async def detect_music_search_request(
    user_text: str, recent_history: list[dict] | None = None
) -> dict | None:
    if not _might_be_music_search(user_text):
        return None

    context_lines = []
    for item in (recent_history or [])[-4:]:
        role = item.get("role", "")
        c = str(item.get("content", ""))[:120]
        if c:
            context_lines.append(f"{role}: {c}")
    ctx_block = "\n".join(context_lines)

    sys_prompt = (
        "You are a strict music intent extractor for a Persian/English Telegram bot.\n"
        "Decide if the user wants to DOWNLOAD / RECEIVE / LISTEN TO an existing real song file.\n"
        "Return ONLY valid JSON with these exact keys:\n"
        "{\n"
        '  "is_music_search": true/false,\n'
        '  "is_ambiguous": true/false,\n'
        '  "needs_confirmation": true/false,\n'
        '  "is_persian": true/false,\n'
        '  "is_remix": true/false,\n'
        '  "song_title_en": "English/Finglish title in Title Case (ASCII only, no Persian chars)",\n'
        '  "artist_en": "English/Finglish artist name in Title Case (ASCII only, empty if user did NOT mention an artist)",\n'
        '  "song_title_fa": "Persian song title if Persian else empty",\n'
        '  "artist_fa": "Persian artist name if user mentioned an artist else empty",\n'
        '  "corrected_song_en": "corrected official English/Finglish song title ONLY if typo/mismatch detected else empty",\n'
        '  "corrected_artist_en": "true official English/Finglish artist ONLY if user gave wrong artist or typo else empty",\n'
        '  "corrected_song_fa": "corrected Persian song title ONLY if typo/mismatch detected else empty",\n'
        '  "corrected_artist_fa": "true Persian artist ONLY if user gave wrong artist or typo else empty",\n'
        '  "query_fa": "best Persian search query like دانلود آهنگ عبور محسن یگانه if Persian else empty"\n'
        "}\n\n"
        "Rules:\n"
        "- ALWAYS set is_music_search=true if user says 'دانلود آهنگ ...', 'دانلود موزیک ...', or 'آهنگ ... رو بفرست', EVEN IF the title has a typo, is very short (like 'یه'), or has a wrong artist.\n"
        "- Set is_music_search=false ONLY if user explicitly wants AI to GENERATE/CREATE/COMPOSE a new song, OR asks for lyrics/translation/info.\n"
        "- Set is_ambiguous=true when EITHER the song title is missing/incomplete OR the artist name is NOT mentioned by the user.\n"
        "- Set needs_confirmation=true whenever: (1) the user made a spelling mistake/typo or gave an unclear/too-short fragment (like 'یه'), OR (2) the song clearly belongs to a DIFFERENT famous artist than the one the user named (e.g., user asks for 'گل یخ شادمهر عقیلی' when 'گل یخ' is actually by Kourosh Yaghmaei / کوروش یغمایی). In that case, fill corrected_* with the real song/artist so the bot can ask the user to confirm.\n"
        "- Do NOT invent or guess an artist name in artist_en/artist_fa if the user did not mention one.\n"
        "- ALWAYS separate song title and artist name cleanly, even if you think that artist never sang that song (extract the exact artist the user asked for; never merge artist and title into one field).\n"
        "- For Persian songs, ALWAYS provide accurate natural Finglish/English spelling for song_title_en and artist_en."
    )

    user_payload = f"پیام کاربر: {user_text}"
    if ctx_block:
        user_payload = f"زمینه پیام‌های اخیر:\n{ctx_block}\n\n{user_payload}"

    parsed = await _call_fast_json_llm(sys_prompt, user_payload)
    if not parsed or not parsed.get("is_music_search"):
        if is_explicit_music_download_intent(user_text):
            return build_fallback_music_request(user_text)
        return None

    song_fa = str(parsed.get("song_title_fa") or "").strip()
    artist_fa = str(parsed.get("artist_fa") or "").strip()
    song_en = clean_english_title(str(parsed.get("song_title_en") or ""), song_fa) if (parsed.get("song_title_en") or song_fa) else ""
    artist_en = clean_english_title(str(parsed.get("artist_en") or ""), artist_fa) if (parsed.get("artist_en") or artist_fa) else ""

    corr_song_fa = str(parsed.get("corrected_song_fa") or "").strip()
    corr_artist_fa = str(parsed.get("corrected_artist_fa") or "").strip()
    corr_song_en = clean_english_title(str(parsed.get("corrected_song_en") or ""), corr_song_fa) if (parsed.get("corrected_song_en") or corr_song_fa) else ""
    corr_artist_en = clean_english_title(str(parsed.get("corrected_artist_en") or ""), corr_artist_fa) if (parsed.get("corrected_artist_en") or corr_artist_fa) else ""

    is_persian = bool(parsed.get("is_persian")) or bool(_PERSIAN_CHAR_RE.search(song_fa + artist_fa + corr_song_fa + corr_artist_fa))

    has_song = bool(song_en or song_fa)
    has_artist = bool(artist_en or artist_fa)
    too_short_title = (len(song_fa) <= 2 and len(song_en) <= 2)
    needs_confirmation = bool(parsed.get("needs_confirmation")) or too_short_title or bool(corr_artist_en or corr_artist_fa or corr_song_en or corr_song_fa)
    is_ambiguous = bool(parsed.get("is_ambiguous")) or (not has_song) or (not has_artist) or too_short_title

    query_fa = str(parsed.get("query_fa") or "").strip()
    if is_persian and not query_fa and (song_fa or artist_fa):
        query_fa = f"دانلود آهنگ {song_fa} {artist_fa}".strip()

    if not song_en and not artist_en and not query_fa:
        if is_explicit_music_download_intent(user_text):
            return build_fallback_music_request(user_text)
        return None

    return {
        "is_ambiguous": is_ambiguous,
        "needs_confirmation": needs_confirmation,
        "is_persian": is_persian,
        "is_remix": bool(parsed.get("is_remix")),
        "song_title_en": song_en,
        "artist_en": artist_en,
        "song_title_fa": song_fa,
        "artist_fa": artist_fa,
        "corrected_song_en": corr_song_en,
        "corrected_artist_en": corr_artist_en,
        "corrected_song_fa": corr_song_fa,
        "corrected_artist_fa": corr_artist_fa,
        "query_fa": query_fa,
        "raw_query": user_text.strip(),
    }


# ==============================================================================
# ۳. استعلام متادیتای رسمی + کاور و پیشنهاد موزیک‌های واقعی (iTunes + Deezer + Serper)
# ==============================================================================
async def search_itunes_tracks(term: str, limit: int = 5) -> list[dict]:
    if not term.strip():
        return []
    try:
        url = f"https://itunes.apple.com/search?term={quote_plus(term)}&media=music&entity=song&limit={limit}"
        resp = await _get_http().get(url, timeout=6.0)
        if resp.status_code != 200:
            return []
        results = resp.json().get("results") or []
        out: list[dict] = []
        for r in results:
            track = str(r.get("trackName") or "").strip()
            artist = str(r.get("artistName") or "").strip()
            art = str(r.get("artworkUrl100") or "").replace("100x100bb", "600x600bb")
            if track and artist:
                out.append({
                    "track_raw": track,
                    "artist_raw": artist,
                    "cover_url": art,
                    "duration_sec": int((r.get("trackTimeMillis") or 0) / 1000),
                    "source": "iTunes",
                })
        return out
    except Exception as exc:
        logger.warning("iTunes search failed: %s", exc)
        return []


async def search_deezer_tracks(term: str, limit: int = 5) -> list[dict]:
    if not term.strip():
        return []
    try:
        url = f"https://api.deezer.com/search?q={quote_plus(term)}&limit={limit}"
        resp = await _get_http().get(url, timeout=6.0)
        if resp.status_code != 200:
            return []
        results = resp.json().get("data") or []
        out: list[dict] = []
        for r in results:
            track = str(r.get("title") or "").strip()
            artist = str((r.get("artist") or {}).get("name") or "").strip()
            album = r.get("album") or {}
            art = str(album.get("cover_xl") or album.get("cover_big") or album.get("cover_medium") or "")
            if track and artist:
                out.append({
                    "track_raw": track,
                    "artist_raw": artist,
                    "cover_url": art,
                    "duration_sec": int(r.get("duration") or 0),
                    "source": "Deezer",
                })
        return out
    except Exception as exc:
        logger.warning("Deezer search failed: %s", exc)
        return []


def _parse_persian_serper_option(
    page_title: str, page_url: str, req: dict, relaxed: bool = False
) -> dict | None:
    if any(b in page_url.lower() for b in _BLOCKED_SCRAPE_DOMAINS):
        return None
    raw_t = (page_title or "").replace("ي", "ی").replace("ك", "ک").strip()
    if not raw_t:
        return None
    if any(bad in raw_t for bad in ("گلچین", "پلی لیست", "فول آلبوم", "بهترین آهنگ", "مجموعه آهنگ", "آلبوم کامل")):
        return None
    if not req.get("is_remix") and ("ریمیکس" in raw_t or "remix" in raw_t.lower()):
        return None

    head = re.split(r"\s*[|•+]\s*", raw_t)[0].strip()
    head = re.sub(
        r"(?:دانلود\s*(?:آهنگ|اهنگ|موزیک|ترانه)\s*(?:جدید|قدیمی|زیبا|غمگین|شاد)?|آهنگ\s*جدید|موزیک\s*جدید|"
        r"با\s*(?:دو\s*)?کیفیت.*$|با\s*لینک\s*مستقیم.*$|همراه\s*با\s*متن.*$|با\s*متن.*$|"
        r"کیفیت\s*(?:320|128|عالی).*$|mp3|320|128|کامل)",
        " ",
        head,
        flags=re.IGNORECASE,
    )
    head = re.sub(r"\s+", " ", head).strip(" -–—ـ:،.()[]«»")
    if len(head) < 3:
        return None

    found_song_fa = ""
    found_artist_fa = ""

    # ۱) الگوهای رایج سایت‌های فارسی: «خواننده به نام آهنگ» یا «آهنگ از خواننده» یا «خواننده - آهنگ»
    m_benam = re.split(r"\s+(?:به\s*نام|بنام)\s+", head, maxsplit=1)
    m_az = re.split(r"\s+از\s+", head, maxsplit=1)
    m_dash = re.split(r"\s+[-–—]\s+", head, maxsplit=1)

    if len(m_benam) == 2 and m_benam[0].strip() and m_benam[1].strip():
        found_artist_fa = m_benam[0].strip(" -ـ:،.()[]«»")
        found_song_fa = m_benam[1].strip(" -ـ:،.()[]«»")
    elif len(m_az) == 2 and m_az[0].strip() and m_az[1].strip():
        found_song_fa = m_az[0].strip(" -ـ:،.()[]«»")
        found_artist_fa = m_az[1].strip(" -ـ:،.()[]«»")
    elif len(m_dash) == 2 and m_dash[0].strip() and m_dash[1].strip():
        left, right = m_dash[0].strip(" -ـ:،.()[]«»"), m_dash[1].strip(" -ـ:،.()[]«»")
        song_hint = (req.get("corrected_song_fa") or req.get("song_title_fa") or "").replace("ي", "ی").replace("ك", "ک").strip()
        if song_hint and song_hint in left and song_hint not in right:
            found_song_fa, found_artist_fa = left, right
        else:
            found_artist_fa, found_song_fa = left, right
    else:
        song_fa = (req.get("corrected_song_fa") or req.get("song_title_fa") or "").replace("ي", "ی").replace("ك", "ک").strip()
        artist_fa = (req.get("corrected_artist_fa") or req.get("artist_fa") or "").replace("ي", "ی").replace("ك", "ک").strip()

        if song_fa and len(song_fa) >= 3 and song_fa in head and (relaxed or not artist_fa):
            rem = re.sub(re.escape(song_fa), " ", head, count=1)
            rem = re.sub(r"\b(?:به\s*نام|بنام|از|آهنگ|اهنگ|موزیک|جدید)\b", " ", rem)
            rem = re.sub(r"\s+", " ", rem).strip(" -ـ:،.()[]«»")
            if 2 <= len(rem) <= 35 and len(rem.split()) <= 4:
                found_song_fa = song_fa
                found_artist_fa = rem
        elif artist_fa and len(artist_fa) >= 3 and artist_fa in head and (relaxed or not song_fa):
            rem = re.sub(re.escape(artist_fa), " ", head, count=1)
            rem = re.sub(r"\b(?:به\s*نام|بنام|از|آهنگ|اهنگ|موزیک|جدید)\b", " ", rem)
            rem = re.sub(r"\s+", " ", rem).strip(" -ـ:،.()[]«»")
            if 2 <= len(rem) <= 35 and len(rem.split()) <= 5:
                found_song_fa = rem
                found_artist_fa = artist_fa

    if not found_song_fa or not found_artist_fa:
        return None
    if len(found_song_fa) > 45 or len(found_artist_fa) > 40:
        return None

    t_en = clean_english_title("", found_song_fa)
    a_en = clean_english_title("", found_artist_fa)
    return {
        "is_ambiguous": False,
        "needs_confirmation": False,
        "song_title_en": t_en,
        "artist_en": a_en,
        "song_title_fa": found_song_fa,
        "artist_fa": found_artist_fa,
        "is_persian": True,
        "is_remix": bool(req.get("is_remix")),
        "query_fa": f"دانلود آهنگ {found_song_fa} {found_artist_fa}".strip(),
        "preferred_page_url": page_url,
        "cover_url": "",
    }


async def fetch_track_options(
    req: dict, limit: int = 3, relaxed: bool = False
) -> list[dict]:
    """
    یافتن تا limit آهنگ پیشنهادی واقعی (پیش‌فرض ۳ گزینه) برای ابهام، غلط املایی یا خواننده اشتباه.
    """
    is_persian = bool(req.get("is_persian"))
    use_relaxed = relaxed or bool(req.get("needs_confirmation"))

    corr_song_en = str(req.get("corrected_song_en") or "").strip()
    corr_artist_en = str(req.get("corrected_artist_en") or "").strip()
    corr_song_fa = str(req.get("corrected_song_fa") or "").strip()
    corr_artist_fa = str(req.get("corrected_artist_fa") or "").strip()

    song_en = str(req.get("song_title_en") or "").strip()
    artist_en = str(req.get("artist_en") or "").strip()
    song_fa = str(req.get("song_title_fa") or "").strip()
    artist_fa = str(req.get("artist_fa") or "").strip()

    # لیست اولویت‌دار عبارت‌های جستجو برای iTunes / Deezer
    search_terms: list[str] = []

    def _add_term(t: str) -> None:
        clean_t = re.sub(r"\s+", " ", (t or "").strip())
        if len(clean_t) >= 2 and clean_t not in search_terms:
            search_terms.append(clean_t)

    # ۱) اگر مدل اصلاح املا یا خواننده واقعی را تشخیص داده، اولویت اول با همان است
    if corr_song_en or corr_artist_en:
        _add_term(f"{corr_artist_en or artist_en} {corr_song_en or song_en}")
    if corr_song_fa or corr_artist_fa:
        _add_term(f"{corr_artist_fa or artist_fa} {corr_song_fa or song_fa}")

    # ۲) ترکیب اصلی کاربر
    _add_term(f"{artist_en} {song_en}")
    _add_term(f"{artist_fa} {song_fa}")

    # ۳) در حالت relaxed / خواننده اشتباه / غلط املایی: جستجوی جداگانه فقط با اسم آهنگ و فقط با اسم خواننده
    if use_relaxed:
        _add_term(corr_song_en or song_en)
        _add_term(corr_song_fa or song_fa)
        _add_term(corr_artist_en or artist_en)
        _add_term(corr_artist_fa or artist_fa)

    if not search_terms:
        _add_term(str(req.get("raw_query") or ""))

    tasks = []
    for t in search_terms[:4]:
        tasks.append(search_itunes_tracks(t, limit=limit + 4))
    for t in search_terms[:2]:
        tasks.append(search_deezer_tracks(t, limit=limit + 3))

    batches = await asyncio.gather(*tasks, return_exceptions=True)
    items: list[dict] = []
    for b in batches:
        if isinstance(b, list):
            items.extend(b)

    seen_en: set[str] = set()
    seen_fa: set[str] = set()
    options: list[dict] = []

    eff_song_en = corr_song_en or song_en
    eff_song_fa = (corr_song_fa or song_fa).replace("ي", "ی").replace("ك", "ک").strip()
    target_song_en_toks = set(re.findall(r"[a-z0-9]+", eff_song_en.lower()))

    for item in items:
        raw_track = item["track_raw"]
        raw_artist = item["artist_raw"]
        if not req.get("is_remix") and any(w in raw_track.lower() for w in ("remix", "karaoke", "instrumental", "slowed")):
            continue

        t_en = clean_english_title(raw_track)
        a_en = clean_english_title(raw_artist)
        key_en = f"{a_en.lower()}::{t_en.lower()}"
        if key_en in seen_en:
            continue

        # در حالت عادی بدون خواننده، مطمئن شو عنوان آهنگ ربطی به درخواست داشته باشد
        if not use_relaxed and target_song_en_toks and not artist_en and not artist_fa:
            norm_tr_fa = raw_track.replace("ي", "ی").replace("ك", "ک")
            matches_en = any(tok in t_en.lower() for tok in target_song_en_toks if len(tok) >= 3)
            matches_fa = bool(eff_song_fa and len(eff_song_fa) >= 3 and eff_song_fa in norm_tr_fa)
            if not (matches_en or matches_fa):
                continue

        seen_en.add(key_en)
        t_fa = raw_track if _PERSIAN_CHAR_RE.search(raw_track) else ""
        a_fa = raw_artist if _PERSIAN_CHAR_RE.search(raw_artist) else ""
        if t_fa and a_fa:
            seen_fa.add(f"{a_fa}::{t_fa}")

        options.append({
            "is_ambiguous": False,
            "needs_confirmation": False,
            "song_title_en": t_en,
            "artist_en": a_en,
            "song_title_fa": t_fa,
            "artist_fa": a_fa,
            "is_persian": is_persian,
            "is_remix": bool(req.get("is_remix")),
            "query_fa": f"دانلود آهنگ {t_fa or raw_track} {a_fa or raw_artist}".strip(),
            "cover_url": item.get("cover_url", ""),
        })
        if len(options) >= limit:
            break

    # برای آهنگ‌های ایرانی (به‌خصوص غلط املایی مثل «یه» یا خواننده اشتباه مثل «گل یخ شادمهر»)، جستجو در سایت‌های فارسی
    if is_persian and len(options) < limit and SERPER_API_KEYS:
        fa_queries: list[str] = []

        def _add_fa_q(q: str) -> None:
            cq = re.sub(r"\s+", " ", (q or "").strip())
            if cq and cq not in fa_queries:
                fa_queries.append(cq)

        if corr_song_fa or corr_artist_fa:
            _add_fa_q(f"دانلود آهنگ {corr_song_fa or song_fa} {corr_artist_fa}")
        if song_fa:
            _add_fa_q(f"دانلود آهنگ {song_fa}")
        if artist_fa and not song_fa:
            _add_fa_q(f"دانلود آهنگ {artist_fa}")
        if not fa_queries and req.get("raw_query"):
            _add_fa_q(str(req["raw_query"]))

        for fq in fa_queries[:2]:
            if len(options) >= limit:
                break
            organic = await _serper_web_search(fq, is_persian=True)
            for res in organic:
                opt = _parse_persian_serper_option(
                    str(res.get("title") or ""),
                    str(res.get("link") or ""),
                    req,
                    relaxed=use_relaxed,
                )
                if not opt:
                    continue
                k_fa = f"{opt['artist_fa']}::{opt['song_title_fa']}"
                k_en = f"{opt['artist_en'].lower()}::{opt['song_title_en'].lower()}"
                if k_fa in seen_fa or k_en in seen_en:
                    continue
                seen_fa.add(k_fa)
                seen_en.add(k_en)
                options.append(opt)
                if len(options) >= limit:
                    break

    return options[:limit]


async def enrich_track_metadata(req: dict) -> dict:
    meta = dict(req)
    term_en = f"{req.get('artist_en', '')} {req.get('song_title_en', '')}".strip()
    term_fa = f"{req.get('artist_fa', '')} {req.get('song_title_fa', '')}".strip()

    it_res, dz_res = await asyncio.gather(
        search_itunes_tracks(term_en or term_fa, limit=4),
        search_deezer_tracks(term_en or term_fa, limit=4),
        return_exceptions=True,
    )
    candidates: list[dict] = []
    if isinstance(it_res, list):
        candidates.extend(it_res)
    if isinstance(dz_res, list):
        candidates.extend(dz_res)

    best = None
    target_song_toks = set(re.findall(r"[a-z0-9]+", (req.get("song_title_en") or "").lower()))
    target_artist_toks = set(re.findall(r"[a-z0-9]+", (req.get("artist_en") or "").lower()))

    best_score = -1
    for c in candidates:
        score = 0
        c_track_low = c["track_raw"].lower()
        c_artist_low = c["artist_raw"].lower()
        for tok in target_song_toks:
            if len(tok) >= 2 and tok in c_track_low:
                score += 4
        for tok in target_artist_toks:
            if len(tok) >= 2 and tok in c_artist_low:
                score += 3
        if _is_clean_english(c["track_raw"]):
            score += 2
        if c.get("cover_url"):
            score += 1
        if score > best_score:
            best_score = score
            best = c

    if best and (best_score >= 3 or not meta.get("song_title_en")):
        if _is_clean_english(best["track_raw"]):
            meta["song_title_en"] = clean_english_title(best["track_raw"], meta.get("song_title_en", ""))
        if _is_clean_english(best["artist_raw"]) and not meta.get("artist_en"):
            meta["artist_en"] = clean_english_title(best["artist_raw"])
        if best.get("cover_url") and not meta.get("cover_url"):
            meta["cover_url"] = best["cover_url"]

    meta["song_title_en"] = clean_english_title(
        meta.get("song_title_en", ""),
        meta.get("song_title_fa") or meta.get("raw_query", "Music"),
    )
    return meta


# ==============================================================================
# ۴. لایه اول دانلود: جستجو با Serper + اسکرپ موازی سایت‌های فارسی
# ==============================================================================
def _ordered_serper_keys() -> list[str]:
    global _serper_rr
    if not SERPER_API_KEYS:
        return []
    now = time.monotonic()
    n = len(SERPER_API_KEYS)
    start = _serper_rr % n
    _serper_rr = (_serper_rr + 1) % n
    return [
        SERPER_API_KEYS[(start + i) % n]
        for i in range(n)
        if _serper_cooldowns.get(SERPER_API_KEYS[(start + i) % n], 0.0) <= now
    ]


async def _serper_web_search(query: str, is_persian: bool = True) -> list[dict]:
    keys = _ordered_serper_keys()
    if not keys:
        return []
    payload = {
        "q": query,
        "num": 8,
        "gl": "ir" if is_persian else "us",
        "hl": "fa" if is_persian else "en",
    }
    for key in keys:
        try:
            resp = await _get_http().post(
                "https://google.serper.dev/search",
                headers={"X-API-KEY": key, "Content-Type": "application/json"},
                json=payload,
                timeout=8.0,
            )
            if resp.status_code == 200:
                return resp.json().get("organic") or []
            if resp.status_code in (400, 401, 402, 403, 429):
                _serper_cooldowns[key] = time.monotonic() + SERPER_COOLDOWN_SEC
                continue
        except Exception as exc:
            logger.warning("Serper music search error: %s", exc)
    return []


def _score_fa_page(url: str) -> int:
    low = url.lower()
    if any(b in low for b in _BLOCKED_SCRAPE_DOMAINS):
        return -100
    for idx, dom in enumerate(_PREFERRED_FA_DOMAINS):
        if dom in low:
            return 50 - idx
    return 5


def _score_mp3_link(url: str, want_remix: bool = False) -> int:
    low = unquote(url).lower()
    if any(bad in low for bad in ("demo", "teaser", "preview", "ringtone", "sample", "30s", "pishvaz")):
        return -100
    if not want_remix and any(r in low for r in ("remix", "ریمیکس", "dj ", "dj-", "dj_", "live", "concert")):
        return -40

    score = 10
    if MUSIC_PREFERRED_BITRATE == "128":
        if "128" in low:
            score += 20
        elif "320" in low:
            score += 12
    else:
        if "320" in low:
            score += 20
        elif "128" in low:
            score += 14
    return score


async def _scrape_mp3_links_from_page(page_url: str, want_remix: bool) -> list[tuple[int, str, str]]:
    mp3_re = re.compile(r"https?://[^\s\"'<>\\]+?\.mp3(?:\?[^\s\"'<>\\]*)?", re.IGNORECASE)
    try:
        page_resp = await _get_http().get(page_url, timeout=6.5)
        if page_resp.status_code != 200 or not page_resp.text:
            return []
        raw_links = mp3_re.findall(page_resp.text)
        if not raw_links:
            return []
        seen = set()
        scored: list[tuple[int, str, str]] = []
        for lnk in raw_links:
            clean_lnk = html_unescape(lnk).strip()
            if clean_lnk in seen:
                continue
            seen.add(clean_lnk)
            sc = _score_mp3_link(clean_lnk, want_remix)
            if sc >= 0:
                scored.append((sc, clean_lnk, page_url))
        scored.sort(key=lambda x: x[0], reverse=True)
        return scored[:3]
    except Exception:
        return []


def _page_matches_music_meta(page_title: str, page_url: str, meta: dict) -> bool:
    hay = _normalize_track_part(f"{page_title} {unquote(page_url)}")
    if not hay:
        return False

    stop = {"دانلود", "آهنگ", "اهنگ", "موزیک", "جدید", "کامل", "با", "از", "در", "به", "و", "mp3", "320", "128"}

    def _toks(s: str) -> list[str]:
        return [t for t in _normalize_track_part(s).split() if len(t) >= 2 and t not in stop]

    a_fa = _toks(meta.get("artist_fa") or "")
    a_en = _toks(meta.get("artist_en") or "")
    s_fa = _toks(meta.get("song_title_fa") or "")
    s_en = _toks(meta.get("song_title_en") or "")

    # اگر خواننده مشخص شده باشد، حتماً باید در عنوان صفحه یا لینک وجود داشته باشد
    if a_fa or a_en:
        a_ok_fa = bool(a_fa) and sum(1 for t in a_fa if t in hay) >= max(1, (len(a_fa) + 1) // 2)
        a_ok_en = bool(a_en) and sum(1 for t in a_en if t in hay) >= max(1, (len(a_en) + 1) // 2)
        if not (a_ok_fa or a_ok_en):
            return False

    # عنوان آهنگ هم باید حداقل نیمی از کلماتش تطابق داشته باشد
    if s_fa or s_en:
        s_ok_fa = bool(s_fa) and sum(1 for t in s_fa if t in hay) >= max(1, (len(s_fa) + 1) // 2)
        s_ok_en = bool(s_en) and sum(1 for t in s_en if t in hay) >= max(1, (len(s_en) + 1) // 2)
        if not (s_ok_fa or s_ok_en):
            return False

    # در حالت Fallback که خواننده جدا نشده، باید بخش عمده کلمات (۶۵٪+) در صفحه باشد
    if not (a_fa or a_en) and len(s_fa) >= 3:
        if sum(1 for t in s_fa if t in hay) / len(s_fa) < 0.65:
            return False

    return True


async def _download_persian_mp3_via_serper(meta: dict) -> tuple[bytes, str, str] | None:
    """لایه ۱: اسکرپ موازی سایت‌های فارسی و دانلود مستقیم فایل MP3 استودیویی"""
    pages: list[str] = []
    pref_url = str(meta.get("preferred_page_url") or "").strip()
    if pref_url.startswith("http") and _score_fa_page(pref_url) > 0:
        pages.append(pref_url)

    if SERPER_API_KEYS:
        q_fa = meta.get("query_fa") or f"دانلود آهنگ {meta.get('song_title_fa') or meta.get('song_title_en')} {meta.get('artist_fa') or meta.get('artist_en')}"
        organic = await _serper_web_search(f"{q_fa} mp3", is_persian=True)
        scored_pages = sorted(
            [
                (_score_fa_page(str(item.get("link") or "")), str(item.get("link") or ""))
                for item in organic
                if _page_matches_music_meta(str(item.get("title") or ""), str(item.get("link") or ""), meta)
            ],
            key=lambda x: x[0],
            reverse=True,
        )
        for sc, u in scored_pages:
            if sc > 0 and u.startswith("http") and u not in pages:
                pages.append(u)
            if len(pages) >= 4:
                break

    if not pages:
        return None

    want_remix = bool(meta.get("is_remix"))
    batches = await asyncio.gather(
        *(_scrape_mp3_links_from_page(u, want_remix) for u in pages[:4]),
        return_exceptions=True,
    )

    candidates: list[tuple[int, str, str]] = []
    seen_u = set()
    for batch in batches:
        if not isinstance(batch, list):
            continue
        for sc, mp3_u, ref_page in batch:
            if mp3_u not in seen_u:
                seen_u.add(mp3_u)
                candidates.append((sc, mp3_u, ref_page))

    candidates.sort(key=lambda x: x[0], reverse=True)

    for _, mp3_url, ref_page in candidates[:4]:
        try:
            async with _get_http().stream(
                "GET", mp3_url, headers={**_BROWSER_HEADERS, "Referer": ref_page}, timeout=22.0
            ) as r:
                if r.status_code != 200:
                    continue
                ctype = (r.headers.get("content-type") or "").lower()
                if "text/html" in ctype:
                    continue
                cl_raw = (r.headers.get("content-length") or "").strip()
                clen = int(cl_raw) if cl_raw.isdigit() else 0
                if clen > MAX_MUSIC_BYTES:
                    continue

                buf = bytearray()
                too_big = False
                async for chunk in r.aiter_bytes(chunk_size=131072):
                    buf.extend(chunk)
                    if len(buf) > MAX_MUSIC_BYTES:
                        too_big = True
                        break
                if too_big or len(buf) < MIN_MUSIC_BYTES:
                    continue

                data = bytes(buf)
                if not (data[:3] == b"ID3" or (data[0] == 0xFF and (data[1] & 0xE0) == 0xE0)):
                    continue

                dur = await _probe_audio_duration(data, ".mp3")
                if dur is not None and (dur < MIN_DURATION_SEC or dur > MAX_DURATION_SEC):
                    continue

                return data, ".mp3", "Serper Parallel MP3"
        except Exception as dl_exc:
            logger.debug("Direct MP3 download failed (%s): %s", mp3_url[:70], dl_exc)

    return None


# ==============================================================================
# ۵. لایه دوم و سوم دانلود: SoundCloud و YouTube با جستجوی سبک extract_flat
# ==============================================================================
def _prepare_yt_cookies_file() -> str | None:
    """نوشتن اتمیک فایل کوکی یوتیوب برای جلوگیری از تداخل هم‌زمانی."""
    if not YT_COOKIES_B64:
        return None
    cookie_path = "/tmp/octa_yt_cookies.txt"
    if os.path.exists(cookie_path) and os.path.getsize(cookie_path) > 20:
        return cookie_path
    tmp_path = f"{cookie_path}.{uuid.uuid4().hex[:8]}.tmp"
    try:
        raw = base64.b64decode(YT_COOKIES_B64)
        with open(tmp_path, "wb") as f:
            f.write(raw)
        os.replace(tmp_path, cookie_path)
        return cookie_path
    except Exception as exc:
        if os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except OSError:
                pass
        logger.warning("Invalid YT_COOKIES_B64: %s", exc)
        return None


def _ytdlp_search_and_download_sync(
    search_prefix: str,
    query: str,
    target_tokens: set[str],
    want_remix: bool = False,
    artist_tokens: set[str] | None = None,
    title_tokens: set[str] | None = None,
) -> tuple[bytes, str, str] | None:
    if yt_dlp is None:
        return None

    is_yt = search_prefix.startswith("yt")
    cookie_file = _prepare_yt_cookies_file() if is_yt else None
    base_opts = {
        "quiet": True,
        "no_warnings": True,
        "noplaylist": True,
        "socket_timeout": 12,
        "retries": 2,
        "extract_flat": "in_playlist",
        "ignoreerrors": True,
    }
    if cookie_file:
        base_opts["cookiefile"] = cookie_file

    with tempfile.TemporaryDirectory(prefix="octa_mus_", dir="/tmp") as tmpdir:
        try:
            with yt_dlp.YoutubeDL(base_opts) as ydl:
                info = ydl.extract_info(f"{search_prefix}:{query}", download=False)
            entries = [e for e in (info.get("entries") or []) if isinstance(e, dict)] if isinstance(info, dict) else []
        except Exception as exc:
            logger.warning("yt-dlp flat search (%s) failed: %s", search_prefix, exc)
            return None

        a_toks = {t for t in (artist_tokens or set()) if len(t) >= 2}
        t_toks = {t for t in (title_tokens or set()) if len(t) >= 2}

        best_entry = None
        best_url = ""
        best_score = -100
        for e in entries:
            url = str(e.get("webpage_url") or e.get("url") or "").strip()
            if not url:
                vid_id = str(e.get("id") or "").strip()
                if is_yt and vid_id:
                    url = f"https://www.youtube.com/watch?v={vid_id}"
                else:
                    continue
            if is_yt and not url.startswith("http"):
                url = f"https://www.youtube.com/watch?v={url}"

            dur = int(float(e.get("duration") or 0))
            if dur > 0 and (dur < MIN_DURATION_SEC or dur > MAX_DURATION_SEC):
                continue
            title_low = str(e.get("title") or "").lower()
            uploader_low = str(e.get("uploader") or e.get("channel") or "").lower()
            combined = f"{title_low} {uploader_low}"
            if not want_remix and any(w in title_low for w in ("remix", "slowed", "reverb", "8d", "cover", "karaoke", "instrumental")):
                continue
            if a_toks and sum(1 for t in a_toks if t in combined) < max(1, (len(a_toks) + 1) // 2):
                continue
            if t_toks and sum(1 for t in t_toks if t in combined) < max(1, (len(t_toks) + 1) // 2):
                continue
            score = sum(3 for t in target_tokens if len(t) >= 2 and t in combined)
            if 120 <= dur <= 390:
                score += 2
            if score > best_score:
                best_score = score
                best_entry = e
                best_url = url

        if not best_entry or not best_url or best_score < 3:
            return None

        dl_opts = {
            **base_opts,
            "extract_flat": False,
            "format": "bestaudio[ext=mp3][filesize<20M]/bestaudio[filesize<20M]/bestaudio/best",
            "max_filesize": MAX_MUSIC_BYTES,
            "outtmpl": os.path.join(tmpdir, "track.%(ext)s"),
        }
        try:
            with yt_dlp.YoutubeDL(dl_opts) as ydl:
                dl_info = ydl.extract_info(best_url, download=True)
        except Exception as exc:
            logger.warning("yt-dlp download (%s) failed: %s", search_prefix, exc)
            return None

        for fname in os.listdir(tmpdir):
            fpath = os.path.join(tmpdir, fname)
            if os.path.isfile(fpath) and os.path.getsize(fpath) >= MIN_MUSIC_BYTES:
                if os.path.getsize(fpath) > MAX_MUSIC_BYTES:
                    continue
                with open(fpath, "rb") as f:
                    raw_bytes = f.read()
                ext = os.path.splitext(fname)[1].lower() or ".mp3"
                thumb_url = str((dl_info or {}).get("thumbnail") or best_entry.get("thumbnail") or "")
                return raw_bytes, ext, thumb_url
    return None


# ==============================================================================
# ۶. پردازش ffmpeg: بازنویسی کامل تگ‌های ID3 + کاور + بندانگشتی تلگرام
# ==============================================================================
async def _probe_audio_duration(audio_bytes: bytes, ext: str = ".mp3") -> int | None:
    tmp_path = ""
    try:
        with tempfile.NamedTemporaryFile(suffix=ext, dir="/tmp", delete=False) as f:
            f.write(audio_bytes)
            tmp_path = f.name
        proc = await asyncio.create_subprocess_exec(
            "ffprobe",
            "-v", "error",
            "-show_entries", "format=duration",
            "-of", "default=noprint_wrappers=1:nokey=1",
            tmp_path,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
        out, _ = await asyncio.wait_for(proc.communicate(), timeout=12.0)
        val = out.decode(errors="ignore").strip()
        return int(float(val)) if val else None
    except Exception:
        return None
    finally:
        if tmp_path and os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except OSError:
                pass


async def _download_cover_and_thumbnail(cover_url: str) -> tuple[bytes | None, bytes | None]:
    if not cover_url or not cover_url.startswith("http"):
        return None, None
    in_path, thumb_path = "", ""
    try:
        resp = await _get_http().get(cover_url, timeout=8.0)
        if resp.status_code != 200 or len(resp.content) < 2048 or len(resp.content) > 5 * 1024 * 1024:
            return None, None
        raw_cover = resp.content

        with tempfile.NamedTemporaryFile(suffix=".jpg", dir="/tmp", delete=False) as f:
            f.write(raw_cover)
            in_path = f.name
        thumb_path = f"{in_path}_thumb.jpg"

        proc = await asyncio.create_subprocess_exec(
            "ffmpeg", "-y", "-i", in_path,
            "-vf", "scale='min(320,iw)':'min(320,ih)':force_original_aspect_ratio=decrease",
            "-q:v", "4", "-frames:v", "1", thumb_path,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )
        await asyncio.wait_for(proc.communicate(), timeout=15.0)
        thumb_bytes = None
        if proc.returncode == 0 and os.path.exists(thumb_path) and os.path.getsize(thumb_path) < 195 * 1024:
            with open(thumb_path, "rb") as tf:
                thumb_bytes = tf.read()
        return raw_cover, thumb_bytes
    except Exception as exc:
        logger.warning("Cover download/resize failed: %s", exc)
        return None, None
    finally:
        for p in (in_path, thumb_path):
            if p and os.path.exists(p):
                try:
                    os.remove(p)
                except OSError:
                    pass


async def _rewrite_mp3_tags_with_ffmpeg(
    raw_audio: bytes,
    ext: str,
    title_en: str,
    cover_bytes: bytes | None,
    artist_en: str = "",
) -> tuple[bytes, int | None]:
    in_path, cover_path, out_path = "", "", ""
    try:
        with tempfile.NamedTemporaryFile(suffix=ext or ".mp3", dir="/tmp", delete=False) as f:
            f.write(raw_audio)
            in_path = f.name
        out_path = f"{in_path}_tagged.mp3"

        if cover_bytes:
            with tempfile.NamedTemporaryFile(suffix=".jpg", dir="/tmp", delete=False) as cf:
                cf.write(cover_bytes)
                cover_path = cf.name

        is_mp3_input = (ext or "").lower() == ".mp3"
        clean_artist = (artist_en or BOT_USERNAME).strip()[:120]
        meta_args = [
            "-map_metadata", "-1",
            "-id3v2_version", "3",
            "-metadata", f"title={title_en}",
            "-metadata", f"artist={clean_artist}",
            "-metadata", f"album={BOT_USERNAME}",
            "-metadata", f"album_artist={clean_artist}",
            "-metadata", f"comment={BOT_USERNAME}",
        ]

        attempts = []
        if cover_path:
            if is_mp3_input:
                attempts.append((True, "copy"))
            attempts.append((True, "libmp3lame"))
        if is_mp3_input:
            attempts.append((False, "copy"))
        attempts.append((False, "libmp3lame"))

        success = False
        for use_cover, codec in attempts:
            audio_args = ["-c:a", "copy"] if codec == "copy" else ["-c:a", "libmp3lame", "-b:a", "192k"]
            if use_cover and cover_path:
                cmd = [
                    "ffmpeg", "-y", "-i", in_path, "-i", cover_path,
                    "-map", "0:a:0", "-map", "1:v:0",
                    *audio_args,
                    "-c:v", "mjpeg",
                    "-metadata:s:v", "title=Album cover",
                    "-metadata:s:v", "comment=Cover (front)",
                    "-disposition:v:0", "attached_pic",
                    *meta_args,
                    out_path,
                ]
            else:
                cmd = [
                    "ffmpeg", "-y", "-i", in_path,
                    "-map", "0:a:0",
                    *audio_args,
                    *meta_args,
                    out_path,
                ]
            proc = await asyncio.create_subprocess_exec(
                *cmd, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE
            )
            _, err = await asyncio.wait_for(proc.communicate(), timeout=55.0)
            if proc.returncode == 0 and os.path.exists(out_path) and os.path.getsize(out_path) >= MIN_MUSIC_BYTES:
                success = True
                break
            logger.warning("ffmpeg tag attempt failed: %s", err.decode(errors="ignore")[:140])

        if not success:
            raise RuntimeError("تبدیل و تگ‌گذاری فایل صوتی با ffmpeg ناموفق بود.")

        with open(out_path, "rb") as fout:
            final_bytes = fout.read()
        duration = await _probe_audio_duration(final_bytes, ".mp3")
        return final_bytes, duration
    finally:
        for p in (in_path, cover_path, out_path):
            if p and os.path.exists(p):
                try:
                    os.remove(p)
                except OSError:
                    pass


# ==============================================================================
# ۷. تابع اصلی یکپارچه: آرشیو دائمی دوکلیدی + کش + Worker + دانلود چندلایه موازی
# ==============================================================================
async def _request_worker_music_download(
    meta: dict,
    title_en: str,
    artist_en: str,
    title_fa: str,
    artist_fa: str,
    shazam_key: str,
    bypass_cache: bool = False,
) -> dict | None:
    """درخواست یکپارچه دانلود و آرشیو موزیک از Octa-Downloader (همراه با بیدار کردن خودکار Serverless)."""
    if not WORKER_URL or not WORKER_SECRET:
        return None

    url = f"{WORKER_URL}/api/music_search"
    headers = {
        "X-Worker-Secret": WORKER_SECRET,
        "Content-Type": "application/json",
    }
    payload = {
        "artist": artist_en or artist_fa,
        "title": title_en or title_fa,
        "alt_artist": artist_fa,
        "alt_title": title_fa,
        "query": f"{artist_fa} {title_fa}".strip() or meta.get("raw_query", ""),
        "cover_url": meta.get("cover_url") or "",
        "shazam_key": shazam_key,
        "bypass_cache": bypass_cache,
        "bot_tag": "main",
        "brand_tag": BOT_USERNAME,
    }
    client = _get_http()

    for attempt in range(2):
        try:
            resp = await client.post(url, headers=headers, json=payload, timeout=110.0)
            if resp.status_code in (502, 503, 504) and attempt == 0:
                try:
                    await client.get(f"{WORKER_URL}/health", timeout=15.0)
                except Exception:
                    pass
                await asyncio.sleep(2.0)
                continue

            if resp.status_code != 200:
                logger.warning("Worker /api/music_search HTTP %d", resp.status_code)
                return None

            data = resp.json()
            if not isinstance(data, dict) or not data.get("ok"):
                return None

            arch_ch = int(data.get("archive_channel_id") or 0)
            arch_mid = int(data.get("archive_message_id") or 0)
            cached_fid = str(data.get("cached_file_id") or "").strip()

            if (arch_ch and arch_mid) or cached_fid:
                res_artist = str(data.get("artist") or artist_fa or artist_en).strip()
                res_title = str(data.get("title") or title_fa or title_en).strip()
                return {
                    "archive_channel_id": arch_ch,
                    "archive_message_id": arch_mid,
                    "cached_file_id": cached_fid or None,
                    "shazam_key": str(data.get("shazam_key") or shazam_key),
                    "title_en": title_en,
                    "artist_en": artist_en,
                    "title_fa": title_fa,
                    "artist_fa": artist_fa,
                    "title_display": title_fa or res_title or title_en,
                    "artist_display": artist_fa or res_artist or artist_en,
                    "duration": int(data.get("duration") or 0) or None,
                    "engine": f"Octa-Downloader ({data.get('source') or 'worker'})",
                }
            return None
        except (httpx.ConnectError, httpx.ConnectTimeout, httpx.RemoteProtocolError):
            if attempt == 0:
                try:
                    await client.get(f"{WORKER_URL}/health", timeout=15.0)
                except Exception:
                    pass
                await asyncio.sleep(2.0)
                continue
            return None
        except Exception as exc:
            logger.warning("Worker /api/music_search failed; falling back locally: %s", exc)
            return None
    return None


async def find_and_prepare_music(req: dict) -> dict:
    """
    خروجی دیکشنری آماده برای ارسال در تلگرام:
    - archive_channel_id / archive_message_id (در صورت وجود در آرشیو دائمی مشترک — ۰ بایت مصرف Railway)
    - cached_file_id (در صورت وجود در کش file_id)
    - یا mp3_bytes + thumb_bytes برای آپلود و بایگانی ارگانیک
    """
    global _last_music_search_error
    meta = await enrich_track_metadata(req)
    title_en = meta["song_title_en"]
    artist_en = meta.get("artist_en") or ""
    title_fa = str(meta.get("song_title_fa") or "").strip()
    artist_fa = str(meta.get("artist_fa") or "").strip()
    shazam_key = str(meta.get("shazam_key") or "").strip()
    title_display = title_fa or title_en
    artist_display = artist_fa or artist_en

    # لایه ۰-الف: بررسی فوری آرشیو دائمی دوکلیدی (مشترک بین هر دو ربات، زیر ۲۰۰ms)
    if not req.get("_skip_archive"):
        arch = await lookup_permanent_music_archive(
            artist_en=artist_en,
            title_en=title_en,
            artist_fa=artist_fa,
            title_fa=title_fa,
            shazam_key=shazam_key,
        )
        if arch and arch.get("channel_id") and arch.get("message_id"):
            return {
                "archive_channel_id": int(arch["channel_id"]),
                "archive_message_id": int(arch["message_id"]),
                "cached_file_id": None,
                "shazam_key": str(arch.get("shazam_key") or shazam_key),
                "title_en": title_en,
                "artist_en": artist_en,
                "title_fa": title_fa,
                "artist_fa": artist_fa,
                "title_display": str(arch.get("title") or title_display),
                "artist_display": str(arch.get("artist") or artist_display),
                "duration": int(arch.get("duration") or 0) or None,
                "engine": "Permanent Music Archive (Instant)",
            }

    # لایه ۰-ب: بررسی کش file_id اختصاصی ربات اصلی در Redis
    cached = await get_cached_music_entry(artist_en, title_en)
    if cached and cached.get("file_id"):
        return {
            "archive_channel_id": 0,
            "archive_message_id": 0,
            "cached_file_id": cached["file_id"],
            "shazam_key": shazam_key,
            "title_en": cached.get("title_en") or cached.get("title") or title_en,
            "artist_en": artist_en,
            "title_fa": title_fa,
            "artist_fa": artist_fa,
            "title_display": cached.get("title_display") or cached.get("title") or title_display,
            "artist_display": cached.get("artist_display") or cached.get("artist") or artist_display,
            "duration": cached.get("duration"),
            "engine": "Redis File Cache (Instant)",
        }

    # لایه ۰-ج: واگذاری یکپارچه دانلود و آرشیو دائمی به سرور Octa-Downloader (Deno + YT Cookies + 12-Redis Pool)
    worker_res = await _request_worker_music_download(
        meta=meta,
        title_en=title_en,
        artist_en=artist_en,
        title_fa=title_fa,
        artist_fa=artist_fa,
        shazam_key=shazam_key,
        bypass_cache=bool(req.get("_skip_archive")),
    )
    if worker_res:
        _last_music_search_error = ""
        return worker_res

    raw_audio: bytes | None = None
    ext = ".mp3"
    engine = ""
    fallback_cover_url = meta.get("cover_url") or ""
    artist_toks = set(re.findall(r"[a-z0-9]+", artist_en.lower()))
    title_toks = set(re.findall(r"[a-z0-9]+", title_en.lower()))

    # لایه ۱: آهنگ‌های ایرانی با اسکرپ موازی Serper
    if meta.get("is_persian"):
        res_fa = await _download_persian_mp3_via_serper(meta)
        if res_fa:
            raw_audio, ext, engine = res_fa

    # لایه ۲: SoundCloud با yt-dlp (جستجوی سبک extract_flat)
    if raw_audio is None and yt_dlp is not None:
        sc_query = f"{artist_en} {title_en}".strip() or meta.get("raw_query", "")
        target_tokens = set(re.findall(r"[a-z0-9]+", sc_query.lower()))
        res_sc = await asyncio.to_thread(
            _ytdlp_search_and_download_sync,
            "scsearch6",
            sc_query,
            target_tokens,
            bool(meta.get("is_remix")),
            artist_toks,
            title_toks,
        )
        if res_sc:
            raw_audio, ext, sc_thumb = res_sc
            engine = "SoundCloud (yt-dlp)"
            if not fallback_cover_url and sc_thumb:
                fallback_cover_url = sc_thumb

    # لایه ۲.۵: شانس دوم روی Serper برای آهنگ‌های غیرایرانی
    if raw_audio is None and not meta.get("is_persian") and SERPER_API_KEYS:
        res_web = await _download_persian_mp3_via_serper({
            **meta,
            "query_fa": f"download {artist_en} {title_en}",
        })
        if res_web:
            raw_audio, ext, engine = res_web

    # لایه ۳: پشتیبان نهایی YouTube Audio با yt-dlp
    if raw_audio is None and yt_dlp is not None:
        yt_query = f"{artist_en} {title_en} audio".strip()
        target_tokens = set(re.findall(r"[a-z0-9]+", f"{artist_en} {title_en}".lower()))
        res_yt = await asyncio.to_thread(
            _ytdlp_search_and_download_sync,
            "ytsearch4",
            yt_query,
            target_tokens,
            bool(meta.get("is_remix")),
            artist_toks,
            title_toks,
        )
        if res_yt:
            raw_audio, ext, yt_thumb = res_yt
            engine = "YouTube Audio (yt-dlp)"
            if not fallback_cover_url and yt_thumb:
                fallback_cover_url = yt_thumb

    if raw_audio is None:
        _last_music_search_error = f"آهنگی برای «{title_display} {artist_display}» پیدا نشد."
        raise RuntimeError(
            "نتونستم فایل کامل و باکیفیت این موزیک رو پیدا کنم؛ "
            "لطفاً اسم آهنگ و خواننده رو دقیق‌تر بنویس تا دوباره بگردم."
        )

    cover_bytes, thumb_bytes = await _download_cover_and_thumbnail(fallback_cover_url)
    final_mp3, duration = await _rewrite_mp3_tags_with_ffmpeg(
        raw_audio, ext, title_en, cover_bytes, artist_en=artist_en
    )
    _last_music_search_error = ""

    return {
        "archive_channel_id": 0,
        "archive_message_id": 0,
        "cached_file_id": None,
        "shazam_key": shazam_key,
        "cover_url": fallback_cover_url,
        "mp3_bytes": final_mp3,
        "thumb_bytes": thumb_bytes,
        "title_en": title_en,
        "artist_en": artist_en,
        "title_fa": title_fa,
        "artist_fa": artist_fa,
        "title_display": title_display,
        "artist_display": artist_display,
        "duration": duration,
        "engine": engine,
    }

# END_OF_MUSIC_SEARCH_FILE
