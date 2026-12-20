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

UPSTASH_REDIS_REST_URL = clean_env("UPSTASH_REDIS_REST_URL")
UPSTASH_REDIS_REST_TOKEN = clean_env("UPSTASH_REDIS_REST_TOKEN")
SETTINGS_REDIS_KEY = "octa:bot_settings"

# متغیرهای اختیاری ACRCloud (سوت و زمزمه)، کوکی‌ها و Cobalt API
ACRCLOUD_HOST = clean_env("ACRCLOUD_HOST")
ACRCLOUD_ACCESS_KEY = clean_env("ACRCLOUD_ACCESS_KEY")
ACRCLOUD_ACCESS_SECRET = clean_env("ACRCLOUD_ACCESS_SECRET")
IG_COOKIES_B64 = clean_env("IG_COOKIES_B64")
YT_COOKIES_B64 = clean_env("YT_COOKIES_B64")
COBALT_API_URL = clean_env("COBALT_API_URL")

MAX_SOCIAL_MEDIA_BYTES = 25 * 1024 * 1024

_redis_http: httpx.AsyncClient | None = None
_acr_http: httpx.AsyncClient | None = None
_social_http: httpx.AsyncClient | None = None
_bg_music_detect_enabled: bool = True
_settings_loaded: bool = False
_last_recognize_error: str = ""

_PERSIAN_CHAR_RE = re.compile(r"[\u0600-\u06FF]")

_BROWSER_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "en-US,en;q=0.9,fa;q=0.8",
}

_BOT_PREVIEW_HEADERS = {
    "User-Agent": "TelegramBot (like TwitterBot)",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
}

# استخراج لینک شبکه‌های اجتماعی پشتیبانی‌شده (ریلز، پست، استوری، تیک‌تاک، شورتس، ایکس)
_SOCIAL_URL_RE = re.compile(
    r"https?://(?:www\.|m\.|vm\.|vt\.)?"
    r"(?:instagram\.com/(?:reel|reels|p|tv|stories)/[^\s]+|"
    r"instagr\.am/(?:reel|reels|p|tv|stories)/[^\s]+|"
    r"tiktok\.com/[^\s]+|"
    r"youtube\.com/(?:shorts|watch)[^\s]+|"
    r"youtu\.be/[^\s]+|"
    r"(?:x\.com|twitter\.com)/[^\s]+/status/\d+[^\s]*)",
    re.IGNORECASE,
)

_IG_POST_RE = re.compile(
    r"(?:instagram\.com|instagr\.am)/(reel|reels|p|tv)/([A-Za-z0-9_-]+)",
    re.IGNORECASE,
)
_IG_STORY_RE = re.compile(
    r"(?:instagram\.com|instagr\.am)/stories/([A-Za-z0-9_.-]+)(?:/(\d+))?",
    re.IGNORECASE,
)

# تشخیص درخواست صریح پیدا کردن موزیک (پشتیبانی از تمام ترکیب‌های محاوره‌ای فارسی و انگلیسی)
_EXPLICIT_FIND_MUSIC_RE = re.compile(
    r"(?:"
    r"(?:اسم|نام)\s*(?:این\s*)?(?:آهنگ|اهنگ|موزیک|موسیقی|ترانه)(?:ش|اش)?"
    r"|(?:این\s*)?(?:آهنگ|اهنگ|موزیک|موسیقی|ترانه)(?:ش|اش|\s*این(?:\s*(?:ریلز|ریل|ویدیو|ویدئو|کلیپ|پست|لینک|ویس|استوری))?)?\s*(?:اسم|نام)(?:ش|اش)?\s*(?:چیه|چیست|کدومه)"
    r"|(?:این\s*)?(?:چه|کدوم|کدام)\s*(?:آهنگ|اهنگ|موزیک|موسیقی|ترانه)(?:ی|یه|ی‌یه|است|هست)?"
    r"|(?:آهنگ|اهنگ|موزیک|موسیقی|ترانه)(?:ش|شو|ش\s*رو|اش|اش\s*رو|\s*این(?:\s*(?:ریلز|ریل|ویدیو|ویدئو|کلیپ|پست|لینک|ویس|استوری))?|\s*رو|\s*پس[\s\u200c]*زمینه)?\s*(?:رو\s*)?(?:برام\s*)?(?:پیدا\s*کن|بفرست|دانلود|بده|چیه|چیست|کدومه)"
    r"|(?:پیدا\s*کن|بفرست|دانلود\s*کن)\s*(?:این\s*)?(?:آهنگ|اهنگ|موزیک|موسیقی|ترانه)(?:ش|شو|اش)?"
    r"|(?:شزم|شازم|shazam)"
    r"|(?:what|which)\s+(?:song|track|music)\s+is\s+(?:this|playing)"
    r"|(?:find|identify|recognize|detect)\s+(?:this\s+|the\s+)?(?:song|track|music)"
    r")",
    re.IGNORECASE,
)

_SOCIAL_DL_ONLY_RE = re.compile(
    r"^(?:دانلود(?:\s*کن)?|بفرست(?:ی|ید)?|برام\s*بفرست|ذخیره(?:\s*کن)?|"
    r"اینو\s*(?:دانلود\s*کن|بفرست)|لطف[ااً]?\s*(?:دانلود\s*کن|بفرست)|"
    r"download|dl|save|send|get)?$",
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


def _get_redis_http() -> httpx.AsyncClient:
    global _redis_http
    if _redis_http is None or _redis_http.is_closed:
        _redis_http = httpx.AsyncClient(timeout=httpx.Timeout(8.0, connect=4.0))
    return _redis_http


def _get_acr_http() -> httpx.AsyncClient:
    global _acr_http
    if _acr_http is None or _acr_http.is_closed:
        _acr_http = httpx.AsyncClient(timeout=httpx.Timeout(12.0, connect=5.0))
    return _acr_http


def _get_social_http() -> httpx.AsyncClient:
    global _social_http
    if _social_http is None or _social_http.is_closed:
        _social_http = httpx.AsyncClient(
            timeout=httpx.Timeout(22.0, connect=8.0),
            follow_redirects=True,
            headers=_BROWSER_HEADERS,
            limits=httpx.Limits(max_keepalive_connections=10, max_connections=20),
        )
    return _social_http


async def _redis_cmd(*args: str) -> tuple[bool, object]:
    if not UPSTASH_REDIS_REST_URL or not UPSTASH_REDIS_REST_TOKEN:
        return False, None
    try:
        resp = await _get_redis_http().post(
            UPSTASH_REDIS_REST_URL,
            headers={"Authorization": f"Bearer {UPSTASH_REDIS_REST_TOKEN}"},
            json=list(args),
        )
        if resp.status_code == 200:
            return True, resp.json().get("result")
    except Exception as exc:
        logger.warning("MusicRecognize Redis error (%s): %s", args[0], exc)
    return False, None


async def ensure_music_detect_settings_loaded() -> None:
    global _settings_loaded, _bg_music_detect_enabled
    if _settings_loaded:
        return
    if not UPSTASH_REDIS_REST_URL or not UPSTASH_REDIS_REST_TOKEN:
        _settings_loaded = True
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
    norm = (text or "").replace("ي", "ی").replace("ك", "ک").strip()
    no_urls = re.sub(r"https?://\S+", " ", norm).strip()
    if not no_urls or len(no_urls) > 220:
        return False
    return bool(_EXPLICIT_FIND_MUSIC_RE.search(no_urls))


def is_social_download_only_request(text: str) -> bool:
    """تشخیص اینکه کاربر فقط لینک را فرستاده (یا همراه با کلمه دانلود/بفرست)"""
    norm = (text or "").replace("ي", "ی").replace("ك", "ک").strip()
    no_urls = re.sub(r"https?://\S+", " ", norm)
    no_urls = re.sub(r"[؟?!.,،؛:…\-_()\[\]«»]+", " ", no_urls)
    no_urls = re.sub(r"\s+", " ", no_urls).strip()
    return not no_urls or bool(_SOCIAL_DL_ONLY_RE.fullmatch(no_urls))


def is_meaningless_transcription(text: str) -> bool:
    clean = (text or "").strip()
    if not clean or len(clean) < 3:
        return True
    return bool(_WHISPER_NOISE_RE.fullmatch(clean))


# ==============================================================================
# 1. ابزارهای ffmpeg (برش صوتی Shazam، ابعاد ویدیو، و استخراج فریم + صدا برای چت AI)
# ==============================================================================
async def _extract_recognition_clip(
    raw_bytes: bytes,
    ext: str = ".ogg",
    duration_hint: int = 0,
) -> tuple[bytes, str]:
    in_path, out_path = "", ""
    try:
        safe_ext = ext if (ext and ext.startswith(".")) else ".ogg"
        with tempfile.NamedTemporaryFile(suffix=safe_ext, dir="/tmp", delete=False) as f:
            f.write(raw_bytes)
            in_path = f.name
        out_path = f"{in_path}_clip.mp3"

        start_offsets = [3, 0] if duration_hint >= 18 else [0]
        for ss in start_offsets:
            cmd = ["ffmpeg", "-y"]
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
            _, err = await asyncio.wait_for(proc.communicate(), timeout=25.0)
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


async def probe_video_metadata(video_bytes: bytes, ext: str = ".mp4") -> dict:
    """استخراج دقیق عرض، ارتفاع و مدت‌زمان ویدیو با ffprobe برای نمایش بی‌نقص ریلز در تلگرام"""
    in_path = ""
    try:
        with tempfile.NamedTemporaryFile(suffix=ext or ".mp4", dir="/tmp", delete=False) as f:
            f.write(video_bytes)
            in_path = f.name
        proc = await asyncio.create_subprocess_exec(
            "ffprobe",
            "-v", "error",
            "-select_streams", "v:0",
            "-show_entries", "stream=width,height,rotation:format=duration",
            "-of", "json",
            in_path,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
        out, _ = await asyncio.wait_for(proc.communicate(), timeout=12.0)
        data = json.loads(out.decode(errors="ignore") or "{}")
        streams = data.get("streams") or []
        w = int(streams[0].get("width") or 0) if streams else 0
        h = int(streams[0].get("height") or 0) if streams else 0
        rot = abs(int(streams[0].get("rotation") or 0)) if streams else 0
        if rot in (90, 270) and w and h:
            w, h = h, w
        dur_raw = (data.get("format") or {}).get("duration")
        dur = int(float(dur_raw)) if dur_raw else 0
        return {"width": w or None, "height": h or None, "duration": dur or None}
    except Exception:
        return {"width": None, "height": None, "duration": None}
    finally:
        if in_path and os.path.exists(in_path):
            try:
                os.remove(in_path)
            except OSError:
                pass


async def extract_video_frame_and_audio(
    video_bytes: bytes, ext: str = ".mp4"
) -> tuple[bytes | None, bytes | None]:
    """استخراج یک فریم تصویری + صدای فشرده (تا 90 ثانیه) از ویدیو برای پاسخ‌گویی دقیق هوش مصنوعی"""
    in_path, frame_path, audio_path = "", "", ""
    try:
        with tempfile.NamedTemporaryFile(suffix=ext or ".mp4", dir="/tmp", delete=False) as f:
            f.write(video_bytes)
            in_path = f.name
        frame_path = f"{in_path}_frame.jpg"
        audio_path = f"{in_path}_speech.mp3"

        p_frame = await asyncio.create_subprocess_exec(
            "ffmpeg", "-y", "-ss", "1", "-i", in_path,
            "-frames:v", "1", "-q:v", "4",
            "-vf", "scale='min(1024,iw)':-2",
            frame_path,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )
        p_audio = await asyncio.create_subprocess_exec(
            "ffmpeg", "-y", "-i", in_path,
            "-vn", "-t", "90", "-ac", "1", "-ar", "16000",
            "-c:a", "libmp3lame", "-b:a", "48k",
            audio_path,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )
        await asyncio.wait_for(
            asyncio.gather(p_frame.communicate(), p_audio.communicate()),
            timeout=30.0,
        )

        # اگر ویدیو زیر 1 ثانیه بود و فریم ثانیه 1 خالی ماند، فریم اول را بگیر
        if not (os.path.exists(frame_path) and os.path.getsize(frame_path) > 1024):
            p_f0 = await asyncio.create_subprocess_exec(
                "ffmpeg", "-y", "-i", in_path, "-frames:v", "1", "-q:v", "4", frame_path,
                stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
            )
            await asyncio.wait_for(p_f0.communicate(), timeout=15.0)

        frame_bytes = None
        if os.path.exists(frame_path) and os.path.getsize(frame_path) > 1024:
            with open(frame_path, "rb") as ff:
                frame_bytes = ff.read()

        audio_bytes = None
        if os.path.exists(audio_path) and os.path.getsize(audio_path) > 2048:
            with open(audio_path, "rb") as af:
                audio_bytes = af.read()

        return frame_bytes, audio_bytes
    except Exception as exc:
        logger.warning("extract_video_frame_and_audio failed: %s", exc)
        return None, None
    finally:
        for p in (in_path, frame_path, audio_path):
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
) -> dict:
    title_fa = raw_title if _PERSIAN_CHAR_RE.search(raw_title) else ""
    artist_fa = raw_artist if _PERSIAN_CHAR_RE.search(raw_artist) else ""
    title_en = clean_english_title(raw_title, title_fa)
    artist_en = clean_english_title(raw_artist, artist_fa)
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
        "raw_query": f"{raw_artist} {raw_title}".strip(),
        "recognized_by": engine,
    }


def _is_generic_audio_label(name: str) -> bool:
    low = (name or "").strip().lower()
    return not low or any(g in low for g in _GENERIC_AUDIO_NAMES)


# ==============================================================================
# 2. لایه‌های تشخیص موزیک (Shazam + ACRCloud Humming)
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
        if not title:
            return None

        images = track.get("images") or {}
        cover_url = str(images.get("coverarthq") or images.get("coverart") or "").strip()
        logger.info("Shazam matched: %s - %s", artist, title)
        _last_recognize_error = ""
        return _build_music_req_from_match(title, artist, cover_url=cover_url, engine="Shazam")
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

    if allow_humming:
        match = await _recognize_via_acrcloud(clip_bytes)
        if match:
            return match

    return None


# ==============================================================================
# 3. دانلود کامل محتوای لینک‌های شبکه‌های اجتماعی (ریلز، پست، اسلاید، استوری)
# ==============================================================================
def _prepare_cookie_file(b64_data: str, filename: str) -> str | None:
    if not b64_data:
        return None
    path = os.path.join("/tmp", filename)
    try:
        with open(path, "wb") as f:
            f.write(base64.b64decode(b64_data))
        return path
    except Exception as exc:
        logger.warning("Invalid cookies (%s): %s", filename, exc)
        return None


def _parse_og_tags(html_text: str, base_url: str) -> dict:
    videos: list[str] = []
    images: list[str] = []
    caption = ""
    title = ""

    for tag in re.findall(r"<meta\b[^>]+>", html_text, flags=re.IGNORECASE):
        prop_m = re.search(r'(?:property|name)\s*=\s*["\']([^"\']+)["\']', tag, flags=re.IGNORECASE)
        cont_m = re.search(r'content\s*=\s*["\']([^"\']+)["\']', tag, flags=re.IGNORECASE)
        if not prop_m or not cont_m:
            continue
        prop = prop_m.group(1).strip().lower()
        val = html_unescape(cont_m.group(1)).strip()
        if not val:
            continue

        if prop in ("og:video", "og:video:url", "og:video:secure_url", "twitter:player:stream"):
            full = urljoin(base_url, val)
            if full.startswith("http") and full not in videos:
                videos.append(full)
        elif prop in ("og:image", "og:image:secure_url", "twitter:image"):
            full = urljoin(base_url, val)
            if full.startswith("http") and full not in images:
                images.append(full)
        elif prop in ("og:description", "twitter:description", "description") and len(val) > len(caption):
            caption = val
        elif prop in ("og:title", "twitter:title") and not title:
            title = val

    for vm in re.findall(r'<video[^>]+src\s*=\s*["\']([^"\']+)["\']', html_text, flags=re.IGNORECASE):
        full = urljoin(base_url, html_unescape(vm).strip())
        if full.startswith("http") and full not in videos:
            videos.append(full)

    return {"videos": videos, "images": images, "caption": caption, "title": title}


async def _download_media_stream(
    media_url: str,
    headers: dict | None = None,
    min_bytes: int = 4096,
) -> tuple[bytes | None, str, str]:
    """خروجی: (بایت فایل، نوع media: 'video'|'photo'، وضعیت)"""
    try:
        async with _get_social_http().stream(
            "GET",
            media_url,
            headers=headers or _BROWSER_HEADERS,
            timeout=25.0,
        ) as resp:
            if resp.status_code != 200:
                return None, "", f"HTTP {resp.status_code}"
            ctype = (resp.headers.get("content-type") or "").lower()
            if "text/html" in ctype or "application/json" in ctype:
                return None, "", f"non-media ({ctype[:25]})"
            clen = int(resp.headers.get("content-length") or 0)
            if clen > MAX_SOCIAL_MEDIA_BYTES:
                return None, "", "too-large"

            buf = bytearray()
            async for chunk in resp.aiter_bytes(chunk_size=65536):
                buf.extend(chunk)
                if len(buf) > MAX_SOCIAL_MEDIA_BYTES:
                    return None, "", "too-large"
            if len(buf) < min_bytes:
                return None, "", f"too-small ({len(buf)}B)"

            data = bytes(buf)
            is_img = (
                "image/" in ctype
                or data[:3] == b"\xff\xd8\xff"
                or data[:8] == b"\x89PNG\r\n\x1a\n"
                or (data[:4] == b"RIFF" and data[8:12] == b"WEBP")
            )
            mtype = "photo" if is_img else "video"
            return data, mtype, "ok"
    except Exception as exc:
        return None, "", type(exc).__name__


async def _fetch_instagram_via_mirrors(
    path_segment: str,
    allow_photo: bool = True,
) -> tuple[dict | None, str]:
    """لایه Mirror برای ریلز، پست و استوری اینستاگرام بدون نیاز به لاگین"""
    clean_seg = path_segment.strip("/")
    mirror_urls = (
        f"https://kkinstagram.com/{clean_seg}/",
        f"https://d.ddinstagram.com/{clean_seg}/",
        f"https://ddinstagram.com/{clean_seg}/",
        f"https://eeinstagram.com/{clean_seg}/",
    )
    errs: list[str] = []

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

                if "video/" in ctype or "audio/" in ctype or "image/" in ctype or "octet-stream" in ctype:
                    buf = bytearray()
                    too_big = False
                    async for chunk in resp.aiter_bytes(chunk_size=65536):
                        buf.extend(chunk)
                        if len(buf) > MAX_SOCIAL_MEDIA_BYTES:
                            too_big = True
                            break
                    if not too_big and len(buf) >= 8192:
                        data = bytes(buf)
                        mtype = "photo" if ("image/" in ctype or data[:3] == b"\xff\xd8\xff") else "video"
                        if mtype == "photo" and not allow_photo:
                            errs.append(f"{host}:photo-only")
                            continue
                        return {
                            "items": [{"type": mtype, "bytes": data, "ext": ".jpg" if mtype == "photo" else ".mp4"}],
                            "caption": "",
                            "music_meta": None,
                            "source": f"IG Mirror ({host})",
                        }, "ok"
                    errs.append(f"{host}:bad-stream")
                    continue

                raw_html = await resp.aread()
                html_text = raw_html[:600_000].decode("utf-8", errors="ignore")
                og = _parse_og_tags(html_text, str(resp.url))

                items: list[dict] = []
                for vurl in og["videos"][:2]:
                    data, mtype, st = await _download_media_stream(
                        vurl, headers={**_BOT_PREVIEW_HEADERS, "Referer": murl}, min_bytes=16384
                    )
                    if data:
                        items.append({"type": "video", "bytes": data, "ext": ".mp4"})
                        break
                    errs.append(f"{host}:v-{st}")

                if not items and allow_photo:
                    for iurl in og["images"][:4]:
                        low_i = iurl.lower()
                        if any(skip in low_i for skip in ("favicon", "logo", "avatar", "static/icon")):
                            continue
                        data, mtype, st = await _download_media_stream(
                            iurl, headers={**_BOT_PREVIEW_HEADERS, "Referer": murl}, min_bytes=6000
                        )
                        if data and mtype == "photo":
                            items.append({"type": "photo", "bytes": data, "ext": ".jpg"})
                            break

                if items:
                    return {
                        "items": items,
                        "caption": og["caption"],
                        "music_meta": None,
                        "source": f"IG Mirror ({host})",
                    }, "ok"

                if not og["videos"] and not og["images"]:
                    errs.append(f"{host}:no-og-media")
        except Exception as exc:
            errs.append(f"{host}:{type(exc).__name__}")

    return None, ", ".join(errs[:3])


async def _fetch_instagram_via_graphql(
    shortcode: str,
    allow_photo: bool = True,
) -> tuple[dict | None, dict | None, str]:
    """استعلام GraphQL عمومی اینستاگرام (پشتیبانی کامل از اسلایدها/آلبوم، عکس، ویدیو، کپشن و متادیتای موزیک)"""
    gql_headers = {
        **_BROWSER_HEADERS,
        "Content-Type": "application/x-www-form-urlencoded",
        "X-IG-App-ID": "936619743392459",
        "X-FB-LSD": "AVqbxe3J_YA",
        "X-ASBD-ID": "129477",
        "Origin": "https://www.instagram.com",
        "Referer": f"https://www.instagram.com/p/{shortcode}/",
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
                data={"lsd": "AVqbxe3J_YA", "variables": variables, "doc_id": doc_id},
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

            # استخراج کپشن پست/ریلز
            cap_edges = (media.get("edge_media_to_caption") or {}).get("edges") or []
            caption = str(((cap_edges[0].get("node") or {}).get("text") or "")).strip() if cap_edges else ""

            # استخراج متادیتای رسمی موزیک
            music_info = media.get("clips_music_attribution_info") or {}
            if isinstance(music_info, dict) and not music_info.get("uses_original_audio"):
                s_name = str(music_info.get("song_name") or "").strip()
                a_name = str(music_info.get("artist_name") or "").strip()
                if s_name and not _is_generic_audio_label(s_name):
                    meta_match = _build_music_req_from_match(s_name, a_name, engine="Instagram GraphQL Meta")

            # استخراج اسلایدها (آلبوم) یا رسانه تکی
            media_targets: list[tuple[str, str]] = []
            sidecar_edges = (media.get("edge_sidecar_to_children") or {}).get("edges") or []
            if sidecar_edges:
                for edge in sidecar_edges[:10]:
                    node = edge.get("node") or {}
                    if node.get("is_video") and node.get("video_url"):
                        media_targets.append(("video", str(node["video_url"])))
                    elif allow_photo and node.get("display_url"):
                        media_targets.append(("photo", str(node["display_url"])))
            else:
                if media.get("video_url"):
                    media_targets.append(("video", str(media["video_url"])))
                elif allow_photo and media.get("display_url"):
                    media_targets.append(("photo", str(media["display_url"])))

            if not media_targets:
                last_err = "no-media-urls"
                continue

            items: list[dict] = []
            for mkind, murl in media_targets:
                data, detected_kind, st = await _download_media_stream(
                    murl,
                    headers={**_BROWSER_HEADERS, "Referer": "https://www.instagram.com/"},
                    min_bytes=4096 if mkind == "photo" else 16384,
                )
                if data:
                    final_kind = detected_kind or mkind
                    items.append({
                        "type": final_kind,
                        "bytes": data,
                        "ext": ".jpg" if final_kind == "photo" else ".mp4",
                    })
                else:
                    last_err = f"dl-{st}"

            if items:
                return {
                    "items": items,
                    "caption": caption,
                    "music_meta": meta_match,
                    "source": "IG GraphQL",
                }, meta_match, "ok"
        except Exception as exc:
            last_err = type(exc).__name__

    return None, meta_match, last_err


async def _fetch_instagram_embed_media(
    shortcode: str,
    allow_photo: bool = True,
) -> tuple[dict | None, dict | None, str]:
    embed_urls = (
        f"https://www.instagram.com/reel/{shortcode}/embed/captioned/",
        f"https://www.instagram.com/p/{shortcode}/embed/captioned/",
    )
    meta_match: dict | None = None
    last_err = "no-media"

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
                raw_t = bytes(m_title.group(1), "utf-8").decode("unicode_escape", errors="ignore").strip()
                raw_a = (
                    bytes(m_artist.group(1), "utf-8").decode("unicode_escape", errors="ignore").strip()
                    if m_artist
                    else ""
                )
                if not _is_generic_audio_label(raw_t):
                    meta_match = _build_music_req_from_match(raw_t, raw_a, engine="Instagram Embed Meta")

            video_url = ""
            for pat in (
                r'"video_url"\s*:\s*"(https?:[^"]+)"',
                r'<video[^>]+src="(https?:[^"]+)"',
                r'(https?:\\/\\/[^"\'\\]+?\.mp4[^"\'\\]*)',
            ):
                vm = re.search(pat, body)
                if vm:
                    cand = html_unescape(vm.group(1).replace("\\u0026", "&").replace("\\/", "/")).strip()
                    if cand.startswith("http"):
                        video_url = cand
                        break

            if video_url:
                data, _, st = await _download_media_stream(
                    video_url, headers={**_BROWSER_HEADERS, "Referer": "https://www.instagram.com/"}, min_bytes=16384
                )
                if data:
                    return {
                        "items": [{"type": "video", "bytes": data, "ext": ".mp4"}],
                        "caption": "",
                        "music_meta": meta_match,
                        "source": "IG Embed",
                    }, meta_match, "ok"
                last_err = f"dl-{st}"
                continue

            if allow_photo:
                img_url = ""
                for pat in (
                    r'"display_url"\s*:\s*"(https?:[^"]+)"',
                    r'<img[^>]+class="[^"]*EmbeddedMediaImage[^"]*"[^>]+src="(https?:[^"]+)"',
                ):
                    im = re.search(pat, body)
                    if im:
                        cand = html_unescape(im.group(1).replace("\\u0026", "&").replace("\\/", "/")).strip()
                        if cand.startswith("http"):
                            img_url = cand
                            break
                if img_url:
                    data, mtype, st = await _download_media_stream(
                        img_url, headers={**_BROWSER_HEADERS, "Referer": "https://www.instagram.com/"}, min_bytes=5000
                    )
                    if data and mtype == "photo":
                        return {
                            "items": [{"type": "photo", "bytes": data, "ext": ".jpg"}],
                            "caption": "",
                            "music_meta": meta_match,
                            "source": "IG Embed",
                        }, meta_match, "ok"

            last_err = "login-wall-or-csr"
        except Exception as exc:
            last_err = type(exc).__name__

    return None, meta_match, last_err


async def _fetch_via_cobalt(url: str, audio_only: bool = False) -> tuple[dict | None, str]:
    if not COBALT_API_URL:
        return None, "disabled"
    try:
        payload = {"url": url}
        if audio_only:
            payload["downloadMode"] = "audio"
            payload["audioFormat"] = "mp3"
        resp = await _get_social_http().post(
            COBALT_API_URL.rstrip("/") + "/",
            headers={"Accept": "application/json", "Content-Type": "application/json"},
            json=payload,
            timeout=16.0,
        )
        if resp.status_code != 200:
            return None, f"HTTP {resp.status_code}"
        dj = resp.json()
        items: list[dict] = []

        if dj.get("status") == "picker" and isinstance(dj.get("picker"), list):
            for p_item in dj["picker"][:10]:
                pu = str(p_item.get("url") or "").strip()
                if not pu.startswith("http"):
                    continue
                data, mtype, _ = await _download_media_stream(pu, min_bytes=4096)
                if data:
                    kind = "photo" if (p_item.get("type") == "photo" or mtype == "photo") else "video"
                    items.append({"type": kind, "bytes": data, "ext": ".jpg" if kind == "photo" else ".mp4"})
        else:
            dl_url = str(dj.get("url") or "").strip()
            if dl_url.startswith("http"):
                data, mtype, st = await _download_media_stream(dl_url, min_bytes=4096)
                if data:
                    ext = ".mp3" if audio_only else (".jpg" if mtype == "photo" else ".mp4")
                    items.append({"type": mtype or "video", "bytes": data, "ext": ext})
                else:
                    return None, f"dl-{st}"

        if items:
            return {"items": items, "caption": "", "music_meta": None, "source": "Cobalt"}, "ok"
        return None, "no-url"
    except Exception as exc:
        return None, type(exc).__name__


def _download_social_with_ytdlp_sync(url: str, audio_only: bool = False) -> tuple[dict | None, dict | None, str]:
    if yt_dlp is None:
        return None, None, "not-installed"

    low_url = url.lower()
    cookie_file = None
    if "instagram.com" in low_url or "instagr.am" in low_url:
        cookie_file = _prepare_cookie_file(IG_COOKIES_B64, "octa_ig_cookies.txt")
    elif "youtube.com" in low_url or "youtu.be" in low_url:
        cookie_file = _prepare_cookie_file(YT_COOKIES_B64, "octa_yt_cookies.txt")

    fmt = (
        "bestaudio[filesize<25M]/best[filesize<25M]/bestaudio/best"
        if audio_only
        else "best[ext=mp4][filesize<25M]/bestvideo[ext=mp4][filesize<20M]+bestaudio[ext=m4a]/best[filesize<25M]/best"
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
        caption = ""
        try:
            with yt_dlp.YoutubeDL(opts) as ydl:
                info = ydl.extract_info(url, download=True)
                if isinstance(info, dict):
                    caption = str(info.get("description") or info.get("title") or "").strip()
                    track_name = str(info.get("track") or "").strip()
                    artist_name = str(info.get("artist") or info.get("creator") or "").strip()
                    if track_name and not _is_generic_audio_label(track_name):
                        meta_match = _build_music_req_from_match(
                            track_name, artist_name, engine="Platform Audio Meta"
                        )
        except Exception as exc:
            err_short = re.sub(r"\s+", " ", str(exc))[:90]
            logger.warning("yt-dlp social download failed (%s): %s", url[:60], err_short)
            return None, None, err_short

        for fname in os.listdir(tmpdir):
            fpath = os.path.join(tmpdir, fname)
            if os.path.isfile(fpath) and 4096 <= os.path.getsize(fpath) <= MAX_SOCIAL_MEDIA_BYTES:
                with open(fpath, "rb") as f:
                    data = f.read()
                ext = os.path.splitext(fname)[1].lower() or ".mp4"
                kind = "photo" if ext in (".jpg", ".jpeg", ".png", ".webp") else "video"
                return {
                    "items": [{"type": kind, "bytes": data, "ext": ext}],
                    "caption": caption,
                    "music_meta": meta_match,
                    "source": "yt-dlp",
                }, meta_match, "ok"

    return None, meta_match, "empty-file"


async def fetch_social_media_content(
    url: str,
    allow_photo: bool = True,
    audio_only: bool = False,
) -> tuple[dict | None, dict | None, str]:
    """
    دانلود چندلایه محتوای لینک شبکه اجتماعی (ریلز، پست عکسی/اسلایدی/ویدیویی، استوری، تیک‌تاک، شورتس، ایکس).
    خروجی: (دیکشنری محتوای دانلودشده یا None، متادیتای موزیک در صورت وجود، trace خطاها)
    """
    global _last_recognize_error
    fallback_meta: dict | None = None
    trace: list[str] = []

    ig_post = _IG_POST_RE.search(url)
    ig_story = _IG_STORY_RE.search(url)

    if ig_post:
        kind_seg = ig_post.group(1).lower()
        shortcode = ig_post.group(2)
        mirror_seg = f"{'reel' if kind_seg in ('reel', 'reels') else 'p'}/{shortcode}"

        # برای پست‌های /p/ (که ممکن است آلبوم چنداسلایدی باشند) اول GraphQL را چک کن
        if kind_seg == "p" and allow_photo:
            g_res, g_meta, g_err = await _fetch_instagram_via_graphql(shortcode, allow_photo=True)
            if g_meta and not fallback_meta:
                fallback_meta = g_meta
            if g_res:
                return g_res, fallback_meta, "ok"
            trace.append(f"GQL({g_err})")

        # لایه Mirror (سریع‌ترین مسیر عبور از بلاک IP دیتاسنتر بدون کوکی)
        m_res, m_err = await _fetch_instagram_via_mirrors(mirror_seg, allow_photo=allow_photo)
        if m_res:
            return m_res, fallback_meta, "ok"
        trace.append(f"Mirror({m_err})")

        # لایه GraphQL برای ریلز (اگر هنوز تست نشده)
        if not (kind_seg == "p" and allow_photo):
            g_res, g_meta, g_err = await _fetch_instagram_via_graphql(shortcode, allow_photo=allow_photo)
            if g_meta and not fallback_meta:
                fallback_meta = g_meta
            if g_res:
                return g_res, fallback_meta, "ok"
            trace.append(f"GQL({g_err})")

        # لایه Embed
        e_res, e_meta, e_err = await _fetch_instagram_embed_media(shortcode, allow_photo=allow_photo)
        if e_meta and not fallback_meta:
            fallback_meta = e_meta
        if e_res:
            return e_res, fallback_meta, "ok"
        trace.append(f"Embed({e_err})")

    elif ig_story:
        user_seg = ig_story.group(1)
        sid_seg = ig_story.group(2)
        story_path = f"stories/{user_seg}/{sid_seg}" if sid_seg else f"stories/{user_seg}"
        m_res, m_err = await _fetch_instagram_via_mirrors(story_path, allow_photo=allow_photo)
        if m_res:
            return m_res, fallback_meta, "ok"
        trace.append(f"StoryMirror({m_err})")

    # لایه Cobalt API (در صورت تنظیم)
    if COBALT_API_URL:
        c_res, c_err = await _fetch_via_cobalt(url, audio_only=audio_only)
        if c_res:
            return c_res, fallback_meta, "ok"
        trace.append(f"Cobalt({c_err})")

    # لایه yt-dlp (اصلی برای تیک‌تاک/شورتس/ایکس + استوری و ریلز با IG_COOKIES_B64)
    if yt_dlp is not None:
        yt_res, yt_meta, yt_err = await asyncio.to_thread(_download_social_with_ytdlp_sync, url, audio_only)
        if yt_meta and not fallback_meta:
            fallback_meta = yt_meta
        if yt_res:
            return yt_res, fallback_meta, "ok"
        trace.append(f"yt-dlp({yt_err})")

    err_summary = " | ".join(trace)[:220]
    _last_recognize_error = f"Social Link Blocked: {err_summary}"
    return None, fallback_meta, err_summary


async def recognize_music_from_social_url(url: str) -> tuple[dict | None, str]:
    """شناسایی موزیک از لینک ریلز/پست/استوری/تیک‌تاک/شورتس"""
    global _last_recognize_error
    content, fallback_meta, err_trace = await fetch_social_media_content(
        url, allow_photo=False, audio_only=True
    )

    if content and content.get("items"):
        video_item = next((it for it in content["items"] if it["type"] == "video"), content["items"][0])
        match = await recognize_music_from_media_bytes(
            video_item["bytes"], ext=video_item.get("ext", ".mp4"), allow_humming=True
        )
        if match:
            return match, "ok"
        if content.get("music_meta"):
            return content["music_meta"], "ok"
        if fallback_meta:
            return fallback_meta, "ok"
        _last_recognize_error = "Social Link: ویدیو دانلود شد اما آهنگ توسط Shazam شناسایی نشد."
        return None, "not_recognized"

    if fallback_meta:
        return fallback_meta, "ok"

    _last_recognize_error = f"Social Link Blocked: {err_trace[:220]}"
    return None, "access_blocked"


# ==============================================================================
# 4. تشخیص آهنگ از روی خواندن یا گفتن چند کلمه از شعر (Whisper + Serper + LLM)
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
