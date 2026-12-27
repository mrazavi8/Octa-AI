import asyncio
import base64
import hashlib
import hmac
import json
import logging
import os
import re
import tempfile
import time
import uuid
from html import unescape as html_unescape
from urllib.parse import urljoin

import httpx

from config import clean_env
from services.music_search import (
    _call_fast_json_llm,
    _serper_web_search,
    clean_english_title,
)

try:
    from shazamio import Shazam
except ImportError:
    Shazam = None

try:
    import yt_dlp
except ImportError:
    yt_dlp = None

logger = logging.getLogger(__name__)

UPSTASH_REDIS_REST_URL = clean_env("UPSTASH_REDIS_REST_URL").rstrip("/")
UPSTASH_REDIS_REST_TOKEN = clean_env("UPSTASH_REDIS_REST_TOKEN")
SETTINGS_REDIS_KEY = "octa:bot_settings"

# متغیرهای اختیاری ACRCloud (سوت و زمزمه)، کوکی‌ها و Cobalt API
ACRCLOUD_HOST = clean_env("ACRCLOUD_HOST")
ACRCLOUD_ACCESS_KEY = clean_env("ACRCLOUD_ACCESS_KEY")
ACRCLOUD_ACCESS_SECRET = clean_env("ACRCLOUD_ACCESS_SECRET")
IG_COOKIES_B64 = clean_env("IG_COOKIES_B64")
YT_COOKIES_B64 = clean_env("YT_COOKIES_B64")
COBALT_API_URL = clean_env("COBALT_API_URL")

MAX_SOCIAL_MEDIA_BYTES = 30 * 1024 * 1024  # سقف ۳۰ مگابایت برای حفظ رم Railway و سرعت آپلود تلگرام

_redis_http: httpx.AsyncClient | None = None
_redis_http_loop_id: int | None = None
_acr_http: httpx.AsyncClient | None = None
_acr_http_loop_id: int | None = None
_social_http: httpx.AsyncClient | None = None
_social_http_loop_id: int | None = None
_settings_lock: asyncio.Lock | None = None
_settings_lock_loop_id: int | None = None
_bg_music_detect_enabled: bool = True
_settings_loaded: bool = False
_last_recognize_error: str = ""

_PERSIAN_CHAR_RE = re.compile(r"[\u0600-\u06FF]")

_BROWSER_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/132.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "en-US,en;q=0.9,fa;q=0.8",
}

_BOT_PREVIEW_HEADERS = {
    "User-Agent": "TelegramBot (like TwitterBot)",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
}

# استخراج لینک شبکه‌های اجتماعی پشتیبانی‌شده
_SOCIAL_URL_RE = re.compile(
    r"https?://(?:www\.|m\.|vm\.|vt\.|mobile\.)?"
    r"(?:instagram\.com/(?:reel|reels|p|tv|share/(?:reel|p|video))/[^\s]+|"
    r"instagr\.am/(?:reel|reels|p|tv)/[^\s]+|"
    r"tiktok\.com/[^\s]+|"
    r"youtube\.com/(?:shorts|watch)[^\s]+|"
    r"youtu\.be/[^\s]+|"
    r"(?:x\.com|twitter\.com)/[^\s]+/status/\d+[^\s]*|"
    r"facebook\.com/(?:reel|watch|share/(?:r|v))/[^\s]+|"
    r"fb\.watch/[^\s]+|"
    r"(?:pinterest\.com/pin/|pin\.it/)[^\s]+|"
    r"aparat\.com/v/[^\s]+)",
    re.IGNORECASE,
)

_IG_SHORTCODE_RE = re.compile(
    r"(?:instagram\.com|instagr\.am)/(reel|reels|p|tv)/([A-Za-z0-9_-]+)",
    re.IGNORECASE,
)

# تشخیص درخواست صریح پیدا کردن موزیک روی ویس، ویدیو یا لینک شبکه اجتماعی
_EXPLICIT_FIND_MUSIC_RE = re.compile(
    r"(?:"
    r"(?:اسم|نام)\s*(?:این\s*)?(?:آهنگ|اهنگ|موزیک|موسیقی|ترانه)(?:ش|اش)?"
    r"|(?:این\s*)?(?:آهنگ|اهنگ|موزیک|موسیقی|ترانه)(?:ش|اش)?\s*(?:اسم|نام)(?:ش|اش)?\s*(?:چیه|چیست|کدومه|کدامه|رو\s*بگو|رو\s*بفرست)?"
    r"|(?:این\s*)?(?:چه|کدوم|کدام)\s*(?:آهنگ|اهنگ|موزیک|ترانه)(?:ی|یه|ی‌یه|است|هست)?"
    r"|(?:آهنگ|اهنگ|موزیک|موسیقی|ترانه)(?:ش|شو|ش\s*رو|اش|اش\s*رو|\s*این(?:\s*(?:ریلز|ریل|ویدیو|ویدئو|کلیپ|پست|لینک|ویس))?|\s*رو(?:ی\s*(?:این\s*)?(?:ویدیو|ویدئو|کلیپ|ریلز|فیلم))?|\s*پس[\s\u200c]*زمینه)?\s*(?:رو\s*)?(?:برام\s*)?(?:پیدا\s*کن|بفرست(?:ی|ید)?|دانلود(?:\s*کن)?|بده|بیار|چیه|چیست|کدومه)"
    r"|(?:پیدا\s*کن|بفرست(?:ی|ید)?|دانلود\s*کن|بده)\s*(?:برام\s*)?(?:این\s*)?(?:آهنگ|اهنگ|موزیک|ترانه)(?:ش|شو|ش\s*رو)?"
    r"|(?:دانلود|فایل\s*صوتی)\s*(?:آهنگ|اهنگ|موزیک|ترانه)(?:ش|این)?"
    r"|(?:آهنگ|اهنگ|موزیک)ش\s*(?:چیه|چیست|کدومه|رو\s*میخوام|میخوام)"
    r"|(?:شزم|شازم|shazam)"
    r"|(?:what|which)\s+(?:song|track|music)\s+is\s+(?:this|playing)"
    r"|(?:find|identify|recognize|detect|send|download)\s+(?:this\s+|the\s+)?(?:song|track|music)"
    r")",
    re.IGNORECASE,
)

# درخواست صرفاً دانلود خود ویدیو/پست (بدون سؤال هوش مصنوعی)
_PURE_DOWNLOAD_CMD_RE = re.compile(
    r"^(?:لطف[ااً]?\s*)?(?:اینو|این\s*رو|این\s*لینک\s*رو|لینک\s*رو|ویدیوشو|ویدئوشو|کلیپشو|ریلزشو|پستشو|فیلمشو|عکسشو)?\s*"
    r"(?:برام\s*)?(?:دانلود(?:\s*کن)?|بفرست(?:ی|ید)?|بگیر|بیار|ذخیره\s*کن|download|dl|save)\s*"
    r"(?:کن|برام|لطف[ااً]?)?$",
    re.IGNORECASE,
)

# نویزها و توهم‌های رایج Whisper وقتی ویس فقط موسیقی یا سوت است
_WHISPER_NOISE_RE = re.compile(
    r"^(?:[\s.,!?؟…\-_\[\]()♪♫🎵🎶]+|"
    r"ممنون(?:\s+از\s+(?:تماشا|شنیدن|همراهی))?|"
    r"با\s+تشکر|خداحافظ|زیرنویس.*|"
    r"thank\s+you(?:\s+for\s+watching)?|thanks\s+for\s+watching|music|singing|whistling|humming|applause)$",
    re.IGNORECASE,
)

_GENERIC_AUDIO_NAMES = (
    "original audio",
    "original sound",
    "صدای اصلی",
    "صوت اصلی",
    "sonido original",
    "son original",
)

_BAD_PREVIEW_IMAGE_HINTS = (
    "rsrc.php",
    "instagram_logo",
    "static.cdninstagram.com",
    "favicon",
    "apple-touch-icon",
    "avatar",
    "profile_pic",
)


def _get_settings_lock() -> asyncio.Lock:
    global _settings_lock, _settings_lock_loop_id
    loop_id = id(asyncio.get_running_loop())
    if _settings_lock is None or _settings_lock_loop_id != loop_id:
        _settings_lock = asyncio.Lock()
        _settings_lock_loop_id = loop_id
    return _settings_lock


def _get_redis_http() -> httpx.AsyncClient:
    global _redis_http, _redis_http_loop_id
    loop_id = id(asyncio.get_running_loop())
    if _redis_http is None or _redis_http.is_closed or _redis_http_loop_id != loop_id:
        _redis_http = httpx.AsyncClient(timeout=httpx.Timeout(8.0, connect=4.0))
        _redis_http_loop_id = loop_id
    return _redis_http


def _get_acr_http() -> httpx.AsyncClient:
    global _acr_http, _acr_http_loop_id
    loop_id = id(asyncio.get_running_loop())
    if _acr_http is None or _acr_http.is_closed or _acr_http_loop_id != loop_id:
        _acr_http = httpx.AsyncClient(timeout=httpx.Timeout(12.0, connect=5.0))
        _acr_http_loop_id = loop_id
    return _acr_http


def _get_social_http() -> httpx.AsyncClient:
    global _social_http, _social_http_loop_id
    loop_id = id(asyncio.get_running_loop())
    if _social_http is None or _social_http.is_closed or _social_http_loop_id != loop_id:
        _social_http = httpx.AsyncClient(
            timeout=httpx.Timeout(25.0, connect=8.0),
            follow_redirects=True,
            headers=_BROWSER_HEADERS,
            limits=httpx.Limits(max_keepalive_connections=10, max_connections=20),
        )
        _social_http_loop_id = loop_id
    return _social_http


async def close_music_recognize_http() -> None:
    global _redis_http, _redis_http_loop_id, _acr_http, _acr_http_loop_id, _social_http, _social_http_loop_id
    for cli in (_redis_http, _acr_http, _social_http):
        if cli and not cli.is_closed:
            try:
                await cli.aclose()
            except Exception:
                pass
    _redis_http = None
    _redis_http_loop_id = None
    _acr_http = None
    _acr_http_loop_id = None
    _social_http = None
    _social_http_loop_id = None


async def _redis_cmd(*args: str) -> tuple[bool, object]:
    if not UPSTASH_REDIS_REST_URL or not UPSTASH_REDIS_REST_TOKEN:
        return False, None
    headers = {
        "Authorization": f"Bearer {UPSTASH_REDIS_REST_TOKEN}",
        "Content-Type": "application/json",
    }
    cmd_name = args[0] if args else "?"
    for attempt in range(2):
        try:
            resp = await _get_redis_http().post(
                UPSTASH_REDIS_REST_URL,
                headers=headers,
                json=list(args),
            )
            if resp.status_code == 200:
                data = resp.json()
                if isinstance(data, dict):
                    if data.get("error"):
                        logger.warning("MusicRecognize Redis error (%s): %s", cmd_name, str(data["error"])[:140])
                        return False, None
                    return True, data.get("result")
                return False, None
            if attempt == 0 and resp.status_code >= 500:
                await asyncio.sleep(0.15)
                continue
            return False, None
        except (httpx.RemoteProtocolError, httpx.ReadError, httpx.ConnectError, httpx.TimeoutException) as exc:
            if attempt == 0:
                await asyncio.sleep(0.15)
                continue
            logger.warning("MusicRecognize Redis transient error (%s): %s", cmd_name, exc)
            return False, None
        except Exception as exc:
            logger.warning("MusicRecognize Redis error (%s): %s", cmd_name, exc)
            return False, None
    return False, None


async def ensure_music_detect_settings_loaded() -> None:
    global _settings_loaded, _bg_music_detect_enabled
    if _settings_loaded:
        return
    if not UPSTASH_REDIS_REST_URL or not UPSTASH_REDIS_REST_TOKEN:
        _settings_loaded = True
        return
    async with _get_settings_lock():
        if _settings_loaded:
            return
        ok, raw = await _redis_cmd("GET", SETTINGS_REDIS_KEY)
        if not ok:
            return
        _settings_loaded = True
        if isinstance(raw, str) and raw.strip():
            try:
                data = json.loads(raw)
                if isinstance(data, dict) and "bg_music_detect" in data:
                    _bg_music_detect_enabled = bool(data["bg_music_detect"])
            except Exception:
                pass


def is_bg_music_detect_enabled() -> bool:
    return _bg_music_detect_enabled


async def toggle_bg_music_detect() -> tuple[bool, bool]:
    global _bg_music_detect_enabled
    await ensure_music_detect_settings_loaded()
    _bg_music_detect_enabled = not _bg_music_detect_enabled
    ok, _ = await _redis_cmd(
        "SET",
        SETTINGS_REDIS_KEY,
        json.dumps({"bg_music_detect": _bg_music_detect_enabled}),
    )
    return _bg_music_detect_enabled, ok


def get_music_recognize_status() -> str:
    shz = "shazamio ✅" if Shazam else "shazamio ❌"
    ig_c = "IG Cookies ✅" if IG_COOKIES_B64 else "IG Mirror+GQL"
    acr = "ACRCloud ✅" if (ACRCLOUD_HOST and ACRCLOUD_ACCESS_KEY and ACRCLOUD_ACCESS_SECRET) else "ACRCloud ⚪"
    bg = "پس‌زمینه: روشن" if _bg_music_detect_enabled else "پس‌زمینه: خاموش"
    return f"{shz} | {ig_c} | {acr} | {bg}"


def get_last_music_recognize_error() -> str:
    return _last_recognize_error


def extract_social_media_url(text: str) -> str | None:
    if not text:
        return None
    m = _SOCIAL_URL_RE.search(text)
    if not m:
        return None
    return m.group(0).rstrip(".,!?؟)»\"'")


def is_explicit_voice_music_find_request(text: str) -> bool:
    norm = (text or "").replace("ي", "ی").replace("ك", "ک").replace("\u200c", " ").strip()
    no_urls = re.sub(r"https?://\S+", " ", norm)
    no_urls = re.sub(r"\s+", " ", no_urls).strip()
    if not no_urls or len(no_urls) > 220:
        return False
    return bool(_EXPLICIT_FIND_MUSIC_RE.search(no_urls))


def is_social_download_only_request(text: str) -> str | None:
    """
    بررسی اینکه آیا پیام کاربر صرفاً یک لینک شبکه اجتماعی (یا دستور کوتاه دانلود همان لینک) است.
    اگر کاربر همراه لینک سؤال دیگری پرسیده باشد یا درخواست آهنگ داده باشد، None برمی‌گرداند.
    """
    url = extract_social_media_url(text)
    if not url:
        return None
    if is_explicit_voice_music_find_request(text):
        return None
    remainder = _SOCIAL_URL_RE.sub(" ", text or "")
    remainder = remainder.replace("ي", "ی").replace("ك", "ک").replace("\u200c", " ")
    remainder = re.sub(r"[؟?!.,،؛:\-_()\[\]«»\"'❤️🙏👋😊🌹🔥👍👌🎬📥]+", " ", remainder)
    remainder = re.sub(r"\s+", " ", remainder).strip()
    if not remainder:
        return url
    if _PURE_DOWNLOAD_CMD_RE.fullmatch(remainder):
        return url
    return None


def is_pure_download_reply_command(text: str) -> bool:
    """برای حالتی که کاربر روی پیام لینک ریپلای می‌کند و فقط می‌نویسد «دانلودش کن» یا «بفرست»"""
    norm = (text or "").replace("ي", "ی").replace("ك", "ک").replace("\u200c", " ")
    norm = re.sub(r"[؟?!.,،؛:\-_()\[\]«»\"']+", " ", norm)
    norm = re.sub(r"\s+", " ", norm).strip()
    if not norm or is_explicit_voice_music_find_request(norm):
        return False
    return bool(_PURE_DOWNLOAD_CMD_RE.fullmatch(norm))


def is_meaningless_transcription(text: str) -> bool:
    clean = (text or "").strip()
    if not clean or len(clean) < 3:
        return True
    return bool(_WHISPER_NOISE_RE.fullmatch(clean))


def _decode_json_escaped_str(raw: str) -> str:
    """دیکد امن رشته‌های دارای \\uXXXX بدون خراب کردن کاراکترهای UTF-8 فارسی."""
    if not raw:
        return ""
    try:
        return str(json.loads(f'"{raw}"')).strip()
    except Exception:
        return html_unescape(raw).strip()


# ==============================================================================
# 1. استخراج برش صوتی تمیز با ffmpeg (همراه با خاموشی قطعی پروسس در تایم‌اوت)
# ==============================================================================
async def _extract_recognition_clip(
    raw_bytes: bytes,
    ext: str = ".ogg",
    duration_hint: int = 0,
    start_sec_override: int | None = None,
) -> tuple[bytes, str]:
    in_path, out_path = "", ""
    try:
        safe_ext = ext if (ext and ext.startswith(".")) else ".ogg"
        with tempfile.NamedTemporaryFile(suffix=safe_ext, dir="/tmp", delete=False) as f:
            f.write(raw_bytes)
            in_path = f.name
        out_path = f"{in_path}_clip.mp3"

        if start_sec_override is not None:
            start_offsets = [max(0, int(start_sec_override))]
        else:
            start_offsets = [3, 0] if duration_hint >= 18 else [0]

        for ss in start_offsets:
            cmd = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y"]
            if ss > 0:
                cmd += ["-ss", str(ss)]
            cmd += [
                "-i", in_path,
                "-vn",
                "-t", "13",
                "-ac", "1",
                "-ar", "44100",
                "-c:a", "libmp3lame",
                "-b:a", "128k",
                out_path,
            ]
            proc = await asyncio.create_subprocess_exec(
                *cmd, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE
            )
            try:
                _, err = await asyncio.wait_for(proc.communicate(), timeout=25.0)
            except (asyncio.TimeoutError, asyncio.CancelledError):
                try:
                    proc.terminate()
                    await asyncio.wait_for(proc.wait(), timeout=2.0)
                except Exception:
                    try:
                        proc.kill()
                    except Exception:
                        pass
                raise

            if proc.returncode == 0 and os.path.exists(out_path) and os.path.getsize(out_path) > 4096:
                with open(out_path, "rb") as fout:
                    return fout.read(), ".mp3"
            logger.warning("ffmpeg clip extract (ss=%d) failed: %s", ss, err.decode(errors="ignore")[:120])

        raise RuntimeError("استخراج صدای فایل برای تشخیص موزیک ناموفق بود.")
    finally:
        for p in (in_path, out_path):
            if p and os.path.exists(p):
                try:
                    os.remove(p)
                except OSError:
                    pass


def _build_music_req_from_match(
    raw_title: str,
    raw_artist: str,
    cover_url: str = "",
    engine: str = "Shazam",
    shazam_key: str = "",
) -> dict:
    title_fa = raw_title if _PERSIAN_CHAR_RE.search(raw_title) else ""
    artist_fa = raw_artist if _PERSIAN_CHAR_RE.search(raw_artist) else ""
    title_en = clean_english_title(raw_title, title_fa) or raw_title.strip()[:85]
    artist_en = clean_english_title(raw_artist, artist_fa) if raw_artist else ""
    is_persian = bool(_PERSIAN_CHAR_RE.search(raw_title + raw_artist))
    query_fa = f"دانلود آهنگ {raw_title} {raw_artist}".strip() if is_persian else ""
    return {
        "is_ambiguous": False,
        "is_persian": is_persian,
        "is_remix": "remix" in raw_title.lower() or "ریمیکس" in raw_title,
        "song_title_en": title_en,
        "artist_en": artist_en,
        "song_title_fa": title_fa,
        "artist_fa": artist_fa,
        "query_fa": query_fa,
        "cover_url": cover_url,
        "shazam_key": str(shazam_key or "").strip(),
        "raw_query": f"{raw_artist} {raw_title}".strip(),
        "recognized_by": engine,
    }


def _is_generic_audio_label(name: str) -> bool:
    low = (name or "").strip().lower()
    return not low or any(g in low for g in _GENERIC_AUDIO_NAMES)


# ==============================================================================
# 2. لایه 1: تشخیص با shazamio (همراه با استخراج shazam_key جهت تطابق با آرشیو دائمی)
# ==============================================================================
async def _recognize_via_shazam(clip_bytes: bytes) -> dict | None:
    global _last_recognize_error
    if Shazam is None:
        return None
    tmp_path = ""
    try:
        with tempfile.NamedTemporaryFile(suffix=".mp3", dir="/tmp", delete=False) as f:
            f.write(clip_bytes)
            tmp_path = f.name

        shazam = Shazam()
        if hasattr(shazam, "recognize"):
            out = await asyncio.wait_for(shazam.recognize(tmp_path), timeout=12.0)
        else:
            out = await asyncio.wait_for(shazam.recognize_song(tmp_path), timeout=12.0)

        if not isinstance(out, dict):
            return None
        track = out.get("track")
        if not isinstance(track, dict):
            return None

        title = str(track.get("title") or "").strip()
        artist = str(track.get("subtitle") or "").strip()
        shazam_key = str(track.get("key") or "").strip()
        if not title:
            return None

        images = track.get("images") or {}
        cover_url = str(images.get("coverarthq") or images.get("coverart") or "").strip()
        logger.info("Shazam matched: %s - %s (key=%s)", artist, title, shazam_key or "-")
        _last_recognize_error = ""
        return _build_music_req_from_match(
            title,
            artist,
            cover_url=cover_url,
            engine="Shazam",
            shazam_key=shazam_key,
        )
    except Exception as exc:
        _last_recognize_error = f"Shazam: {type(exc).__name__} - {str(exc)[:120]}"
        logger.warning("Shazam recognize error: %s", exc)
        return None
    finally:
        if tmp_path and os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except OSError:
                pass


# ==============================================================================
# 3. لایه 2 (اختیاری): تشخیص سوت و زمزمه بی‌کلام با ACRCloud Humming API
# ==============================================================================
async def _recognize_via_acrcloud(clip_bytes: bytes) -> dict | None:
    global _last_recognize_error
    if not (ACRCLOUD_HOST and ACRCLOUD_ACCESS_KEY and ACRCLOUD_ACCESS_SECRET):
        return None
    try:
        http_method = "POST"
        http_uri = "/v1/identify"
        data_type = "audio"
        sig_version = "1"
        timestamp = str(int(time.time()))
        string_to_sign = f"{http_method}\n{http_uri}\n{ACRCLOUD_ACCESS_KEY}\n{data_type}\n{sig_version}\n{timestamp}"
        sign = base64.b64encode(
            hmac.new(
                ACRCLOUD_ACCESS_SECRET.encode("utf-8"),
                string_to_sign.encode("utf-8"),
                digestmod=hashlib.sha1,
            ).digest()
        ).decode("utf-8")

        host = ACRCLOUD_HOST.replace("https://", "").replace("http://", "").strip("/")
        url = f"https://{host}{http_uri}"

        resp = await _get_acr_http().post(
            url,
            data={
                "access_key": ACRCLOUD_ACCESS_KEY,
                "sample_bytes": str(len(clip_bytes)),
                "timestamp": timestamp,
                "signature": sign,
                "data_type": data_type,
                "signature_version": sig_version,
            },
            files={"sample": ("clip.mp3", clip_bytes, "audio/mpeg")},
        )
        if resp.status_code != 200:
            return None

        payload = resp.json()
        meta = payload.get("metadata") or {}
        candidates = (meta.get("music") or []) + (meta.get("humming") or [])
        if not candidates:
            return None

        best = candidates[0]
        title = str(best.get("title") or "").strip()
        artists = best.get("artists") or []
        artist = str(artists[0].get("name") or "").strip() if artists and isinstance(artists[0], dict) else ""
        if not title:
            return None

        engine_lbl = "ACRCloud Music" if meta.get("music") else "ACRCloud Humming"
        logger.info("%s matched: %s - %s", engine_lbl, artist, title)
        _last_recognize_error = ""
        return _build_music_req_from_match(title, artist, engine=engine_lbl)
    except Exception as exc:
        _last_recognize_error = f"ACRCloud: {type(exc).__name__} - {str(exc)[:120]}"
        logger.warning("ACRCloud recognize error: %s", exc)
        return None


async def recognize_music_from_media_bytes(
    raw_bytes: bytes,
    ext: str = ".ogg",
    allow_humming: bool = True,
    duration_hint: int = 0,
) -> dict | None:
    if not raw_bytes:
        return None
    try:
        clip_bytes, _ = await _extract_recognition_clip(raw_bytes, ext=ext, duration_hint=duration_hint)
    except Exception as exc:
        logger.warning("Clip extraction failed: %s", exc)
        return None

    match = await _recognize_via_shazam(clip_bytes)
    if match:
        return match

    # در درخواست صریح روی فایل‌های طولانی‌تر از ۲۵ ثانیه، یک برش میانی هم بررسی کن (مقابله با مقدمه/صحبت اول کلیپ)
    if allow_humming and duration_hint >= 25:
        mid_ss = min(22, max(12, duration_hint // 2))
        try:
            clip_mid, _ = await _extract_recognition_clip(
                raw_bytes, ext=ext, duration_hint=duration_hint, start_sec_override=mid_ss
            )
            match = await _recognize_via_shazam(clip_mid)
            if match:
                return match
        except Exception:
            pass

    if allow_humming:
        match = await _recognize_via_acrcloud(clip_bytes)
        if match:
            return match

    return None


# ==============================================================================
# 4. دانلود محتوا و تشخیص موزیک از لینک شبکه‌های اجتماعی (5 لایه محلی پشتیبان)
# ==============================================================================
def _prepare_cookie_file(b64_data: str, filename: str) -> str | None:
    """نوشتن اتمیک فایل کوکی برای جلوگیری از تداخل هم‌زمانی."""
    if not b64_data:
        return None
    path = os.path.join("/tmp", filename)
    if os.path.exists(path) and os.path.getsize(path) > 20:
        return path
    tmp_path = f"{path}.{uuid.uuid4().hex[:8]}.tmp"
    try:
        with open(tmp_path, "wb") as f:
            f.write(base64.b64decode(b64_data))
        os.replace(tmp_path, path)
        return path
    except Exception as exc:
        if os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except OSError:
                pass
        logger.warning("Invalid cookies (%s): %s", filename, exc)
        return None


def _detect_media_kind_from_bytes(data: bytes, ext: str = "") -> tuple[str, str]:
    """تشخیص نوع رسانه دانلودشده (photo | video | audio) از روی هدر بایت‌ها"""
    if len(data) >= 12:
        if data[:3] == b"\xff\xd8\xff":
            return "photo", ".jpg"
        if data[:8] == b"\x89PNG\r\n\x1a\n":
            return "photo", ".png"
        if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
            return "photo", ".webp"
    low_ext = (ext or "").lower()
    if low_ext in (".jpg", ".jpeg", ".png", ".webp"):
        return "photo", low_ext
    if low_ext in (".mp3", ".ogg", ".opus", ".wav", ".m4a", ".aac"):
        return "audio", low_ext
    return "video", low_ext or ".mp4"


def _extract_meta_video_urls(html_text: str, base_url: str) -> list[str]:
    urls: list[str] = []
    for tag in re.findall(r"<meta\b[^>]+>", html_text, flags=re.IGNORECASE):
        prop_m = re.search(r'(?:property|name)\s*=\s*["\']([^"\']+)["\']', tag, flags=re.IGNORECASE)
        cont_m = re.search(r'content\s*=\s*["\']([^"\']+)["\']', tag, flags=re.IGNORECASE)
        if not prop_m or not cont_m:
            continue
        prop = prop_m.group(1).strip().lower()
        if prop in ("og:video", "og:video:url", "og:video:secure_url", "twitter:player:stream"):
            val = html_unescape(cont_m.group(1)).strip()
            if val:
                full = urljoin(base_url, val)
                if full.startswith("http") and full not in urls:
                    urls.append(full)
    for vm in re.findall(r'<video[^>]+src\s*=\s*["\']([^"\']+)["\']', html_text, flags=re.IGNORECASE):
        full = urljoin(base_url, html_unescape(vm).strip())
        if full.startswith("http") and full not in urls:
            urls.append(full)
    return urls


def _extract_meta_image_urls(html_text: str, base_url: str) -> list[str]:
    urls: list[str] = []
    for tag in re.findall(r"<meta\b[^>]+>", html_text, flags=re.IGNORECASE):
        prop_m = re.search(r'(?:property|name)\s*=\s*["\']([^"\']+)["\']', tag, flags=re.IGNORECASE)
        cont_m = re.search(r'content\s*=\s*["\']([^"\']+)["\']', tag, flags=re.IGNORECASE)
        if not prop_m or not cont_m:
            continue
        prop = prop_m.group(1).strip().lower()
        if prop in ("og:image", "og:image:secure_url", "twitter:image"):
            val = html_unescape(cont_m.group(1)).strip()
            if val:
                full = urljoin(base_url, val)
                low = full.lower()
                if (
                    full.startswith("http")
                    and not any(bad in low for bad in _BAD_PREVIEW_IMAGE_HINTS)
                    and full not in urls
                ):
                    urls.append(full)
    return urls


async def _resolve_short_social_url(url: str) -> str:
    """باز کردن لینک‌های کوتاه‌شده مثل instagram.com/share/reel/... یا vm.tiktok.com"""
    low = url.lower()
    needs_resolve = any(
        h in low for h in ("instagram.com/share/", "instagr.am/", "vm.tiktok.com", "vt.tiktok.com", "fb.watch", "pin.it")
    )
    if not needs_resolve:
        return url
    try:
        resp = await _get_social_http().get(url, timeout=10.0)
        final_url = str(resp.url)
        if final_url.startswith("http"):
            return final_url
    except Exception:
        pass
    return url


async def _download_media_stream(
    media_url: str,
    headers: dict | None = None,
    min_bytes: int = 16384,
) -> tuple[bytes | None, str]:
    try:
        async with _get_social_http().stream(
            "GET",
            media_url,
            headers=headers or _BROWSER_HEADERS,
            timeout=25.0,
        ) as resp:
            if resp.status_code != 200:
                return None, f"HTTP {resp.status_code}"
            ctype = (resp.headers.get("content-type") or "").lower()
            if "text/html" in ctype or "application/json" in ctype:
                return None, f"non-media ({ctype[:25]})"
            cl_raw = (resp.headers.get("content-length") or "").strip()
            clen = int(cl_raw) if cl_raw.isdigit() else 0
            if clen > MAX_SOCIAL_MEDIA_BYTES:
                return None, "too-large"
            buf = bytearray()
            async for chunk in resp.aiter_bytes(chunk_size=65536):
                buf.extend(chunk)
                if len(buf) > MAX_SOCIAL_MEDIA_BYTES:
                    return None, "too-large"
            if len(buf) < min_bytes:
                return None, f"too-small ({len(buf)}B)"
            return bytes(buf), "ok"
    except Exception as exc:
        return None, type(exc).__name__


async def _fetch_instagram_via_mirrors(
    shortcode: str,
    path_kind: str = "reel",
    allow_photo: bool = True,
) -> tuple[bytes | None, str, str, str]:
    """لایه 1: عبور از بلاک IP دیتاسنتر با سرویس‌های واسط پیش‌نمایش اینستاگرام"""
    kind = "p" if path_kind == "p" else "reel"
    mirror_urls = (
        f"https://kkinstagram.com/{kind}/{shortcode}/",
        f"https://d.ddinstagram.com/{kind}/{shortcode}/",
        f"https://ddinstagram.com/{kind}/{shortcode}/",
        f"https://eeinstagram.com/{kind}/{shortcode}/",
    )
    errs: list[str] = []
    photo_fallback: tuple[bytes, str] | None = None

    for murl in mirror_urls:
        host = murl.split("/")[2]
        try:
            async with _get_social_http().stream(
                "GET", murl, headers=_BOT_PREVIEW_HEADERS, timeout=14.0
            ) as resp:
                if resp.status_code != 200:
                    errs.append(f"{host}:{resp.status_code}")
                    continue
                ctype = (resp.headers.get("content-type") or "").lower()
                if "video/" in ctype or "audio/" in ctype or "octet-stream" in ctype or (allow_photo and "image/" in ctype):
                    buf = bytearray()
                    too_big = False
                    async for chunk in resp.aiter_bytes(chunk_size=65536):
                        buf.extend(chunk)
                        if len(buf) > MAX_SOCIAL_MEDIA_BYTES:
                            too_big = True
                            break
                    if not too_big and len(buf) >= 12288:
                        raw = bytes(buf)
                        mtype, ext = _detect_media_kind_from_bytes(raw, ".jpg" if "image/" in ctype else ".mp4")
                        logger.info("IG Mirror direct %s ok via %s (%d KB)", mtype, host, len(raw) // 1024)
                        return raw, ext, mtype, "ok"
                    errs.append(f"{host}:bad-stream")
                    continue

                raw_html = await resp.aread()
                html_text = raw_html[:600_000].decode("utf-8", errors="ignore")
                video_urls = _extract_meta_video_urls(html_text, str(resp.url))
                for vurl in video_urls[:2]:
                    data, st = await _download_media_stream(
                        vurl, headers={**_BOT_PREVIEW_HEADERS, "Referer": murl}
                    )
                    if data:
                        logger.info("IG Mirror og:video ok via %s (%d KB)", host, len(data) // 1024)
                        return data, ".mp4", "video", "ok"
                    errs.append(f"{host}:dl-{st}")

                if allow_photo and photo_fallback is None:
                    img_urls = _extract_meta_image_urls(html_text, str(resp.url))
                    for iurl in img_urls[:2]:
                        data, st = await _download_media_stream(
                            iurl, headers={**_BOT_PREVIEW_HEADERS, "Referer": murl}, min_bytes=12288
                        )
                        if data:
                            mtype, ext = _detect_media_kind_from_bytes(data, ".jpg")
                            if mtype == "photo":
                                photo_fallback = (data, ext)
                                break

                if not video_urls:
                    errs.append(f"{host}:no-og-video")
        except Exception as exc:
            errs.append(f"{host}:{type(exc).__name__}")

    if photo_fallback:
        return photo_fallback[0], photo_fallback[1], "photo", "ok"
    return None, ".mp4", "video", ", ".join(errs[:3])


async def _fetch_instagram_via_graphql(
    shortcode: str,
    allow_photo: bool = True,
) -> tuple[bytes | None, str, str, dict | None, str]:
    """لایه 2: استعلام GraphQL عمومی اینستاگرام (ویدیو/عکس + متادیتای رسمی موزیک ریلز)"""
    gql_headers = {
        **_BROWSER_HEADERS,
        "Content-Type": "application/x-www-form-urlencoded",
        "X-IG-App-ID": "936619743392459",
        "X-FB-LSD": "AVqbxe3J_YA",
        "X-ASBD-ID": "129477",
        "Origin": "https://www.instagram.com",
        "Referer": f"https://www.instagram.com/reel/{shortcode}/",
    }
    variables = json.dumps({
        "shortcode": shortcode,
        "fetch_comment_count": 0,
        "fetch_related_profile_media_count": 0,
        "parent_comment_count": 0,
        "child_comment_count": 0,
        "fetch_like_count": 0,
        "fetch_tagged_user_count": 0,
        "fetch_preview_comment_count": 0,
        "has_threaded_comments": False,
        "hoisted_comment_id": None,
        "hoisted_reply_id": None,
    })

    meta_match: dict | None = None
    last_err = "empty"
    for doc_id in ("8845758582119845", "10015901848480474"):
        try:
            resp = await _get_social_http().post(
                "https://www.instagram.com/graphql/query",
                headers=gql_headers,
                data={
                    "lsd": "AVqbxe3J_YA",
                    "variables": variables,
                    "doc_id": doc_id,
                },
                timeout=12.0,
            )
            if resp.status_code != 200:
                last_err = f"HTTP {resp.status_code}"
                continue
            payload = resp.json()
            media = (payload.get("data") or {}).get("xdt_shortcode_media") or {}
            if not isinstance(media, dict) or not media:
                last_err = "no-media-node"
                continue

            music_info = media.get("clips_music_attribution_info") or {}
            if isinstance(music_info, dict) and not music_info.get("uses_original_audio"):
                s_name = str(music_info.get("song_name") or "").strip()
                a_name = str(music_info.get("artist_name") or "").strip()
                if s_name and not _is_generic_audio_label(s_name):
                    meta_match = _build_music_req_from_match(s_name, a_name, engine="Instagram GraphQL Meta")

            vurl = str(media.get("video_url") or "").strip()
            if vurl.startswith("http"):
                data, st = await _download_media_stream(
                    vurl, headers={**_BROWSER_HEADERS, "Referer": "https://www.instagram.com/"}
                )
                if data:
                    logger.info("IG GraphQL video ok (%d KB)", len(data) // 1024)
                    return data, ".mp4", "video", meta_match, "ok"
                last_err = f"dl-{st}"
            elif allow_photo:
                durl = str(media.get("display_url") or "").strip()
                if durl.startswith("http"):
                    data, st = await _download_media_stream(
                        durl,
                        headers={**_BROWSER_HEADERS, "Referer": "https://www.instagram.com/"},
                        min_bytes=12288,
                    )
                    if data:
                        _, ext = _detect_media_kind_from_bytes(data, ".jpg")
                        logger.info("IG GraphQL photo ok (%d KB)", len(data) // 1024)
                        return data, ext, "photo", meta_match, "ok"
                    last_err = f"img-dl-{st}"
                else:
                    last_err = "no-media-url"
            else:
                last_err = "no-video-url"
        except Exception as exc:
            last_err = type(exc).__name__

    return None, ".mp4", "video", meta_match, last_err


async def _fetch_instagram_embed_media(
    shortcode: str,
    allow_photo: bool = True,
) -> tuple[bytes | None, str, str, dict | None, str]:
    """لایه 3: خواندن صفحه Embed مستقیم اینستاگرام (با دیکد ایمن UTF-8 فارسی)"""
    embed_urls = (
        f"https://www.instagram.com/reel/{shortcode}/embed/captioned/",
        f"https://www.instagram.com/p/{shortcode}/embed/captioned/",
    )
    meta_match: dict | None = None
    last_err = "no-video"

    for eurl in embed_urls:
        try:
            resp = await _get_social_http().get(eurl, timeout=12.0)
            if resp.status_code != 200 or not resp.text:
                last_err = f"HTTP {resp.status_code}"
                continue
            body = resp.text

            m_title = re.search(r'"(?:song_title|audio_title|music_title|song_name)"\s*:\s*"([^"]+)"', body)
            m_artist = re.search(r'"(?:artist_name|display_artist|music_artist)"\s*:\s*"([^"]+)"', body)
            if m_title:
                raw_t = _decode_json_escaped_str(m_title.group(1))
                raw_a = _decode_json_escaped_str(m_artist.group(1)) if m_artist else ""
                if raw_t and not _is_generic_audio_label(raw_t):
                    meta_match = _build_music_req_from_match(raw_t, raw_a, engine="Instagram Embed Meta")

            video_url = ""
            for pat in (
                r'"video_url"\s*:\s*"(https?:[^"]+)"',
                r'<video[^>]+src="(https?:[^"]+)"',
                r'(https?:\\/\\/[^"\'\\]+?\.mp4[^"\'\\]*)',
            ):
                vm = re.search(pat, body)
                if vm:
                    cand = vm.group(1).replace("\\u0026", "&").replace("\\/", "/")
                    cand = html_unescape(cand).strip()
                    if cand.startswith("http"):
                        video_url = cand
                        break

            if video_url:
                data, st = await _download_media_stream(
                    video_url, headers={**_BROWSER_HEADERS, "Referer": "https://www.instagram.com/"}
                )
                if data:
                    logger.info("IG Embed video ok (%d KB)", len(data) // 1024)
                    return data, ".mp4", "video", meta_match, "ok"
                last_err = f"dl-{st}"
            elif allow_photo:
                img_m = re.search(r'<img[^>]+class="[^"]*EmbeddedMediaImage[^"]*"[^>]+src="(https?:[^"]+)"', body)
                if img_m:
                    iurl = html_unescape(img_m.group(1)).strip()
                    data, st = await _download_media_stream(
                        iurl,
                        headers={**_BROWSER_HEADERS, "Referer": "https://www.instagram.com/"},
                        min_bytes=12288,
                    )
                    if data:
                        _, ext = _detect_media_kind_from_bytes(data, ".jpg")
                        logger.info("IG Embed photo ok (%d KB)", len(data) // 1024)
                        return data, ext, "photo", meta_match, "ok"
                last_err = "login-wall-or-csr"
            else:
                last_err = "login-wall-or-csr"
        except Exception as exc:
            last_err = type(exc).__name__

    return None, ".mp4", "video", meta_match, last_err


async def _fetch_via_cobalt(url: str, prefer_audio: bool = False) -> tuple[bytes | None, str, str, str]:
    """لایه 4 (اختیاری): دانلود از سرور Cobalt در صورت تنظیم COBALT_API_URL"""
    if not COBALT_API_URL:
        return None, ".mp4", "video", "disabled"
    try:
        payload = (
            {"url": url, "downloadMode": "audio", "audioFormat": "mp3"}
            if prefer_audio
            else {"url": url, "downloadMode": "auto"}
        )
        resp = await _get_social_http().post(
            COBALT_API_URL.rstrip("/") + "/",
            headers={
                "Accept": "application/json",
                "Content-Type": "application/json",
            },
            json=payload,
            timeout=18.0,
        )
        if resp.status_code != 200:
            return None, ".mp4", "video", f"HTTP {resp.status_code}"
        data_json = resp.json()
        dl_url = str(data_json.get("url") or "").strip()
        if not dl_url.startswith("http"):
            picker = data_json.get("picker") or []
            if picker and isinstance(picker[0], dict):
                dl_url = str(picker[0].get("url") or "").strip()
        if not dl_url.startswith("http"):
            return None, ".mp4", "video", "no-url"
        raw, st = await _download_media_stream(dl_url, min_bytes=12288)
        if raw:
            default_ext = ".mp3" if prefer_audio else ".mp4"
            mtype, ext = _detect_media_kind_from_bytes(raw, default_ext)
            return raw, ext, mtype, "ok"
        return None, ".mp4", "video", f"dl-{st}"
    except Exception as exc:
        return None, ".mp4", "video", type(exc).__name__


def _download_social_with_ytdlp_sync(
    url: str,
    prefer_audio: bool = False,
) -> tuple[bytes | None, str, str, dict | None, int, str]:
    """لایه 5: استخراج ویدیو یا صدا با yt-dlp"""
    if yt_dlp is None:
        return None, ".mp4", "video", None, 0, "not-installed"

    low_url = url.lower()
    cookie_file = None
    if "instagram.com" in low_url or "instagr.am" in low_url:
        cookie_file = _prepare_cookie_file(IG_COOKIES_B64, "octa_ig_cookies.txt")
    elif "youtube.com" in low_url or "youtu.be" in low_url:
        cookie_file = _prepare_cookie_file(YT_COOKIES_B64, "octa_yt_cookies.txt")

    fmt = (
        "bestaudio[filesize<25M]/best[filesize<25M]/bestaudio/best"
        if prefer_audio
        else (
            "best[ext=mp4][vcodec!=none][acodec!=none][filesize<30M]/"
            "best[vcodec!=none][acodec!=none][filesize<30M]/"
            "bestvideo[ext=mp4][filesize<24M]+bestaudio[ext=m4a][filesize<6M]/"
            "best[ext=mp4][filesize<30M]/best[filesize<30M]/best"
        )
    )

    with tempfile.TemporaryDirectory(prefix="octa_soc_", dir="/tmp") as tmpdir:
        opts = {
            "quiet": True,
            "no_warnings": True,
            "noplaylist": True,
            "socket_timeout": 15,
            "retries": 2,
            "max_filesize": MAX_SOCIAL_MEDIA_BYTES,
            "format": fmt,
            "merge_output_format": "mp4",
            "outtmpl": os.path.join(tmpdir, "media.%(ext)s"),
            "http_headers": _BROWSER_HEADERS,
        }
        if cookie_file:
            opts["cookiefile"] = cookie_file

        meta_match: dict | None = None
        dur_hint = 0
        try:
            with yt_dlp.YoutubeDL(opts) as ydl:
                info = ydl.extract_info(url, download=True)
                if isinstance(info, dict):
                    dur_hint = int(info.get("duration") or 0)
                    track_name = str(info.get("track") or "").strip()
                    artist_name = str(info.get("artist") or info.get("creator") or "").strip()
                    if track_name and not _is_generic_audio_label(track_name):
                        meta_match = _build_music_req_from_match(
                            track_name, artist_name, engine="Platform Audio Meta"
                        )
        except Exception as exc:
            err_short = re.sub(r"\s+", " ", str(exc))[:90]
            logger.warning("yt-dlp social download failed (%s): %s", url[:60], err_short)
            return None, ".mp4", "video", None, 0, err_short

        for fname in os.listdir(tmpdir):
            fpath = os.path.join(tmpdir, fname)
            if os.path.isfile(fpath) and 8192 <= os.path.getsize(fpath) <= MAX_SOCIAL_MEDIA_BYTES:
                with open(fpath, "rb") as f:
                    data = f.read()
                ext = os.path.splitext(fname)[1].lower() or (".mp3" if prefer_audio else ".mp4")
                mtype, final_ext = _detect_media_kind_from_bytes(data, ext)
                return data, final_ext, mtype, meta_match, dur_hint, "ok"

    return None, ".mp4", "video", meta_match, dur_hint, "empty-file"


async def download_social_media_content(
    url: str,
    prefer_audio: bool = False,
) -> tuple[dict | None, str]:
    """
    دانلود محتوای اصلی (ویدیو یا عکس) از لینک شبکه‌های اجتماعی با ۵ لایه پشتیبان.
    خروجی: (دیکشنری محتوا یا None، وضعیت: 'ok' | 'access_blocked')
    """
    global _last_recognize_error
    resolved_url = await _resolve_short_social_url(url)
    media_bytes: bytes | None = None
    media_ext = ".mp4"
    media_type = "video"
    fallback_meta: dict | None = None
    duration_hint = 0
    source_name = ""
    trace: list[str] = []

    ig_match = _IG_SHORTCODE_RE.search(resolved_url)
    if ig_match:
        path_kind = ig_match.group(1).lower()
        shortcode = ig_match.group(2)
        allow_photo = not prefer_audio

        # لایه 1: سرویس‌های واسط پیش‌نمایش
        m_bytes, m_ext, m_type, m_err = await _fetch_instagram_via_mirrors(
            shortcode, path_kind=path_kind, allow_photo=allow_photo
        )
        if m_bytes:
            media_bytes, media_ext, media_type, source_name = m_bytes, m_ext, m_type, "IG Mirror"
        else:
            trace.append(f"Mirror({m_err})")

        # لایه 2: GraphQL عمومی اینستاگرام
        if media_bytes is None:
            g_bytes, g_ext, g_type, g_meta, g_err = await _fetch_instagram_via_graphql(
                shortcode, allow_photo=allow_photo
            )
            if g_meta and not fallback_meta:
                fallback_meta = g_meta
            if g_bytes:
                media_bytes, media_ext, media_type, source_name = g_bytes, g_ext, g_type, "IG GraphQL"
            else:
                trace.append(f"GQL({g_err})")

        # لایه 3: صفحه Embed مستقیم
        if media_bytes is None:
            e_bytes, e_ext, e_type, e_meta, e_err = await _fetch_instagram_embed_media(
                shortcode, allow_photo=allow_photo
            )
            if e_meta and not fallback_meta:
                fallback_meta = e_meta
            if e_bytes:
                media_bytes, media_ext, media_type, source_name = e_bytes, e_ext, e_type, "IG Embed"
            else:
                trace.append(f"Embed({e_err})")

    # لایه 4: Cobalt API (در صورت تنظیم COBALT_API_URL)
    if media_bytes is None and COBALT_API_URL:
        c_bytes, c_ext, c_type, c_err = await _fetch_via_cobalt(resolved_url, prefer_audio=prefer_audio)
        if c_bytes:
            media_bytes, media_ext, media_type, source_name = c_bytes, c_ext, c_type, "Cobalt"
        else:
            trace.append(f"Cobalt({c_err})")

    # لایه 5: yt-dlp (اصلی برای تیک‌تاک/شورتس/ایکس/آپارات + پشتیبان اینستاگرام)
    if media_bytes is None and yt_dlp is not None:
        yt_bytes, yt_ext, yt_type, yt_meta, yt_dur, yt_err = await asyncio.to_thread(
            _download_social_with_ytdlp_sync, resolved_url, prefer_audio
        )
        if yt_meta and not fallback_meta:
            fallback_meta = yt_meta
        if yt_bytes:
            media_bytes, media_ext, media_type = yt_bytes, yt_ext, yt_type
            duration_hint = yt_dur
            source_name = "yt-dlp"
        else:
            trace.append(f"yt-dlp({yt_err})")

    if media_bytes:
        _last_recognize_error = ""
        return {
            "bytes": media_bytes,
            "ext": media_ext,
            "media_type": media_type,
            "fallback_meta": fallback_meta,
            "duration": duration_hint,
            "source": source_name,
            "url": resolved_url,
        }, "ok"

    if fallback_meta and prefer_audio:
        return {
            "bytes": None,
            "ext": ".mp4",
            "media_type": "meta_only",
            "fallback_meta": fallback_meta,
            "duration": 0,
            "source": "Platform Meta",
            "url": resolved_url,
        }, "ok"

    _last_recognize_error = f"Social Link Blocked: {' | '.join(trace)[:220]}"
    return None, "access_blocked"


async def recognize_music_from_social_url(url: str) -> tuple[dict | None, str]:
    """
    شناسایی موزیک از لینک ریلز اینستاگرام، تیک‌تاک، یوتیوب شورتس یا ایکس (5 لایه).
    خروجی: (دیکشنری موزیک شناسایی‌شده یا None، وضعیت: 'ok' | 'access_blocked' | 'not_recognized')
    """
    global _last_recognize_error
    content, status_code = await download_social_media_content(url, prefer_audio=True)
    if not content:
        return None, status_code

    fallback_meta = content.get("fallback_meta")
    media_bytes = content.get("bytes")
    media_ext = content.get("ext") or ".mp4"
    dur_hint = int(content.get("duration") or 0)

    if media_bytes and content.get("media_type") != "photo":
        match = await recognize_music_from_media_bytes(
            media_bytes,
            ext=media_ext,
            allow_humming=True,
            duration_hint=dur_hint,
        )
        if match:
            return match, "ok"
        if fallback_meta:
            return fallback_meta, "ok"
        _last_recognize_error = "Social Link: ویدیو دانلود شد اما آهنگ توسط Shazam شناسایی نشد."
        return None, "not_recognized"

    if fallback_meta:
        return fallback_meta, "ok"

    _last_recognize_error = "Social Link: محتوا فاقد صدا یا موزیک قابل تشخیص بود."
    return None, "not_recognized"


# ==============================================================================
# 5. لایه 3: تشخیص آهنگ از روی خواندن یا گفتن چند کلمه از شعر (Whisper + Serper + LLM)
# ==============================================================================
async def recognize_music_from_lyrics(spoken_text: str) -> dict | None:
    clean = (spoken_text or "").replace("ي", "ی").replace("ك", "ک").strip()
    if is_meaningless_transcription(clean) or len(clean.split()) < 3:
        return None

    lyric_snippet = re.sub(
        r"(?:این\s*(?:چه|کدوم)\s*(?:آهنگ|اهنگ|موزیک)(?:ی|یه)?\s*(?:که\s*میگه)?|"
        r"(?:اسم|نام)\s*این\s*(?:آهنگ|اهنگ|موزیک)\s*چیه|"
        r"(?:این\s*)?(?:آهنگ|اهنگ|موزیک)(?:رو|و)?\s*(?:برام\s*)?(?:پیدا\s*کن|بفرست|دانلود\s*کن)|"
        r"آهنگه\s*که\s*میگه|موزیکه\s*که\s*میگه)",
        " ",
        clean,
        flags=re.IGNORECASE,
    )
    lyric_snippet = re.sub(r"\s+", " ", lyric_snippet).strip(" ،.؟?!")
    if len(lyric_snippet.split()) < 2:
        return None

    is_fa = bool(_PERSIAN_CHAR_RE.search(lyric_snippet))
    web_hints = ""
    organic = await _serper_web_search(
        f'متن آهنگ "{lyric_snippet[:70]}"' if is_fa else f'lyrics "{lyric_snippet[:70]}"',
        is_persian=is_fa,
    )
    if organic:
        lines = [
            f"- {str(it.get('title') or '')[:90]} | {str(it.get('snippet') or '')[:110]}"
            for it in organic[:4]
        ]
        web_hints = "\n".join(lines)

    sys_prompt = (
        "You identify real songs from spoken/sung lyrics (Persian or English) plus optional web search snippets.\n"
        "Return ONLY valid JSON:\n"
        "{\n"
        '  "found": true/false,\n'
        '  "confidence": "high" | "medium" | "low",\n'
        '  "is_persian": true/false,\n'
        '  "song_title_en": "Official English/Finglish title in Title Case (ASCII only)",\n'
        '  "artist_en": "Official English/Finglish artist name (ASCII only)",\n'
        '  "song_title_fa": "Persian title if Persian else empty",\n'
        '  "artist_fa": "Persian artist if Persian else empty",\n'
        '  "query_fa": "دانلود آهنگ ... if Persian else empty"\n'
        "}\n"
        "Only set found=true if the text clearly matches a real song's lyrics or title. Do NOT guess random songs."
    )
    user_msg = f"متن/شعر خوانده‌شده توسط کاربر:\n{lyric_snippet}"
    if web_hints:
        user_msg += f"\n\nنتایج جستجوی وب روی این شعر:\n{web_hints}"

    parsed = await _call_fast_json_llm(sys_prompt, user_msg)
    if not parsed or not parsed.get("found") or parsed.get("confidence") == "low":
        return None

    song_fa = str(parsed.get("song_title_fa") or "").strip()
    artist_fa = str(parsed.get("artist_fa") or "").strip()
    song_en = clean_english_title(str(parsed.get("song_title_en") or ""), song_fa)
    artist_en = clean_english_title(str(parsed.get("artist_en") or ""), artist_fa)
    if not song_en:
        return None

    is_persian = bool(parsed.get("is_persian")) or bool(_PERSIAN_CHAR_RE.search(song_fa + artist_fa))
    query_fa = str(parsed.get("query_fa") or "").strip()
    if is_persian and not query_fa:
        query_fa = f"دانلود آهنگ {song_fa or song_en} {artist_fa or artist_en}".strip()

    return {
        "is_ambiguous": parsed.get("confidence") != "high" and not artist_en,
        "is_persian": is_persian,
        "is_remix": False,
        "song_title_en": song_en,
        "artist_en": artist_en,
        "song_title_fa": song_fa,
        "artist_fa": artist_fa,
        "query_fa": query_fa,
        "raw_query": f"{artist_en} {song_en}".strip(),
        "recognized_by": "Lyrics Match",
    }

# END_OF_MUSIC_RECOGNIZE_FILE
