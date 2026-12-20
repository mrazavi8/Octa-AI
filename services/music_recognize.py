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

# متغیرهای اختیاری ACRCloud (برای سوت زدن و زمزمه بی‌کلام) و کوکی‌ها
ACRCLOUD_HOST = clean_env("ACRCLOUD_HOST")
ACRCLOUD_ACCESS_KEY = clean_env("ACRCLOUD_ACCESS_KEY")
ACRCLOUD_ACCESS_SECRET = clean_env("ACRCLOUD_ACCESS_SECRET")
IG_COOKIES_B64 = clean_env("IG_COOKIES_B64")
YT_COOKIES_B64 = clean_env("YT_COOKIES_B64")

MAX_SOCIAL_MEDIA_BYTES = 20 * 1024 * 1024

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

# استخراج لینک شبکه‌های اجتماعی پشتیبانی‌شده (اینستاگرام، تیک‌تاک، یوتیوب، ایکس)
_SOCIAL_URL_RE = re.compile(
    r"https?://(?:www\.|m\.|vm\.|vt\.)?"
    r"(?:instagram\.com/(?:reel|reels|p|tv)/[^\s]+|"
    r"instagr\.am/(?:reel|reels|p|tv)/[^\s]+|"
    r"tiktok\.com/[^\s]+|"
    r"youtube\.com/(?:shorts|watch)[^\s]+|"
    r"youtu\.be/[^\s]+|"
    r"(?:x\.com|twitter\.com)/[^\s]+/status/\d+[^\s]*)",
    re.IGNORECASE,
)

_IG_SHORTCODE_RE = re.compile(
    r"(?:instagram\.com|instagr\.am)/(?:reel|reels|p|tv)/([A-Za-z0-9_-]+)",
    re.IGNORECASE,
)

# تشخیص درخواست صریح پیدا کردن موزیک روی ویس، ویدیو یا لینک شبکه اجتماعی
_EXPLICIT_FIND_MUSIC_RE = re.compile(
    r"(?:"
    r"(?:اسم|نام)\s*(?:این\s*)?(?:آهنگ|اهنگ|موزیک|موسیقی|ترانه)"
    r"|(?:این\s*)?(?:چه|کدوم|کدام)\s*(?:آهنگ|اهنگ|موزیک|ترانه)(?:ی|یه|ی‌یه|است|هست)?"
    r"|(?:آهنگ|اهنگ|موزیک|موسیقی|ترانه)(?:ش|شو|ش\s*رو|اش|اش\s*رو|\s*این(?:\s*(?:ریلز|ریل|ویدیو|ویدئو|کلیپ|پست|لینک|ویس))?|\s*رو|\s*پس[\s\u200c]*زمینه)?\s*(?:رو\s*)?(?:برام\s*)?(?:پیدا\s*کن|بفرست|دانلود|بده|چیه|چیست|کدومه)"
    r"|(?:پیدا\s*کن|بفرست|دانلود\s*کن)\s*(?:این\s*)?(?:آهنگ|اهنگ|موزیک|ترانه)"
    r"|(?:شزم|شازم|shazam)"
    r"|(?:what|which)\s+(?:song|track|music)\s+is\s+this"
    r"|(?:find|identify|recognize|detect)\s+(?:this\s+)?(?:song|track|music)"
    r")",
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
    ig_c = "IG Cookies ✅" if IG_COOKIES_B64 else "IG Embed"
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


def is_meaningless_transcription(text: str) -> bool:
    clean = (text or "").strip()
    if not clean or len(clean) < 3:
        return True
    return bool(_WHISPER_NOISE_RE.fullmatch(clean))


# ==============================================================================
# 1. استخراج برش صوتی تمیز با ffmpeg (ویس، موزیک و ویدیو/ریلز)
# ==============================================================================
async def _extract_recognition_clip(
    raw_bytes: bytes,
    ext: str = ".ogg",
    duration_hint: int = 0,
) -> tuple[bytes, str]:
    """برش 13 ثانیه‌ای استاندارد MP3 از فایل صوتی یا ویدیویی برای تشخیص دقیق"""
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
# 2. لایه 1: تشخیص با shazamio (رایگان، سریع و دقیق)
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
    """
    شناسایی آهنگ از بایت‌های صوتی/ویدیویی:
    - حالت پس‌زمینه (allow_humming=False): فقط shazamio سبک و رایگان
    - حالت صریح (allow_humming=True): shazamio + پشتیبان اختیاری ACRCloud Humming
    """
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
# 4. تشخیص موزیک از لینک ریلز اینستاگرام، تیک‌تاک، یوتیوب شورتس و ایکس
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


async def _fetch_instagram_embed_media(url: str) -> tuple[bytes | None, str, dict | None]:
    """
    لایه 1 برای ریلزهای عمومی اینستاگرام: خواندن صفحه Embed بدون نیاز به لاگین.
    خروجی: (بایت ویدیو, پسوند, متادیتای اختیاری موزیک در صورت وجود)
    """
    m = _IG_SHORTCODE_RE.search(url)
    if not m:
        return None, ".mp4", None

    shortcode = m.group(1)
    embed_urls = (
        f"https://www.instagram.com/reel/{shortcode}/embed/captioned/",
        f"https://www.instagram.com/p/{shortcode}/embed/captioned/",
    )
    meta_match: dict | None = None

    for eurl in embed_urls:
        try:
            resp = await _get_social_http().get(eurl, timeout=12.0)
            if resp.status_code != 200 or not resp.text:
                continue
            body = resp.text

            # بررسی وجود نام آهنگ رسمی در داده‌های صفحه Embed (پشتیبان)
            m_title = re.search(r'"(?:song_title|audio_title|music_title)"\s*:\s*"([^"]+)"', body)
            m_artist = re.search(r'"(?:artist_name|display_artist|music_artist)"\s*:\s*"([^"]+)"', body)
            if m_title:
                raw_t = bytes(m_title.group(1), "utf-8").decode("unicode_escape", errors="ignore").strip()
                raw_a = (
                    bytes(m_artist.group(1), "utf-8").decode("unicode_escape", errors="ignore").strip()
                    if m_artist
                    else ""
                )
                if not _is_generic_audio_label(raw_t):
                    meta_match = _build_music_req_from_match(raw_t, raw_a, engine="Instagram Audio Meta")

            # استخراج لینک مستقیم ویدیو MP4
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

            if not video_url:
                continue

            async with _get_social_http().stream(
                "GET",
                video_url,
                headers={**_BROWSER_HEADERS, "Referer": "https://www.instagram.com/"},
                timeout=22.0,
            ) as vr:
                if vr.status_code != 200:
                    continue
                clen = int(vr.headers.get("content-length") or 0)
                if clen > MAX_SOCIAL_MEDIA_BYTES:
                    continue
                buf = bytearray()
                too_big = False
                async for chunk in vr.aiter_bytes(chunk_size=65536):
                    buf.extend(chunk)
                    if len(buf) > MAX_SOCIAL_MEDIA_BYTES:
                        too_big = True
                        break
                if not too_big and len(buf) > 16384:
                    logger.info("Instagram Embed video downloaded (%d KB)", len(buf) // 1024)
                    return bytes(buf), ".mp4", meta_match
        except Exception as exc:
            logger.warning("Instagram embed fetch failed (%s): %s", eurl, exc)

    return None, ".mp4", meta_match


def _download_social_with_ytdlp_sync(url: str) -> tuple[bytes | None, str, dict | None]:
    """لایه 2: استخراج صدا/ویدیو با yt-dlp (پشتیبانی از تیک‌تاک، شورتس، ایکس و اینستاگرام با کوکی اختیاری)"""
    if yt_dlp is None:
        return None, ".mp4", None

    low_url = url.lower()
    cookie_file = None
    if "instagram.com" in low_url or "instagr.am" in low_url:
        cookie_file = _prepare_cookie_file(IG_COOKIES_B64, "octa_ig_cookies.txt")
    elif "youtube.com" in low_url or "youtu.be" in low_url:
        cookie_file = _prepare_cookie_file(YT_COOKIES_B64, "octa_yt_cookies.txt")

    with tempfile.TemporaryDirectory(prefix="octa_soc_", dir="/tmp") as tmpdir:
        opts = {
            "quiet": True,
            "no_warnings": True,
            "noplaylist": True,
            "socket_timeout": 15,
            "retries": 2,
            "max_filesize": MAX_SOCIAL_MEDIA_BYTES,
            "format": "bestaudio[filesize<20M]/best[filesize<20M]/bestaudio/best",
            "outtmpl": os.path.join(tmpdir, "media.%(ext)s"),
            "http_headers": _BROWSER_HEADERS,
        }
        if cookie_file:
            opts["cookiefile"] = cookie_file

        meta_match: dict | None = None
        try:
            with yt_dlp.YoutubeDL(opts) as ydl:
                info = ydl.extract_info(url, download=True)
                if isinstance(info, dict):
                    track_name = str(info.get("track") or "").strip()
                    artist_name = str(info.get("artist") or info.get("creator") or "").strip()
                    if track_name and not _is_generic_audio_label(track_name):
                        meta_match = _build_music_req_from_match(
                            track_name, artist_name, engine="Platform Audio Meta"
                        )
        except Exception as exc:
            logger.warning("yt-dlp social download failed (%s): %s", url[:60], exc)
            return None, ".mp4", None

        for fname in os.listdir(tmpdir):
            fpath = os.path.join(tmpdir, fname)
            if os.path.isfile(fpath) and 8192 <= os.path.getsize(fpath) <= MAX_SOCIAL_MEDIA_BYTES:
                with open(fpath, "rb") as f:
                    data = f.read()
                ext = os.path.splitext(fname)[1].lower() or ".mp4"
                return data, ext, meta_match

    return None, ".mp4", meta_match


async def recognize_music_from_social_url(url: str) -> tuple[dict | None, str]:
    """
    شناسایی موزیک از لینک ریلز اینستاگرام، تیک‌تاک، یوتیوب شورتس یا ایکس.
    خروجی: (دیکشنری موزیک شناسایی‌شده یا None، وضعیت: 'ok' | 'access_blocked' | 'not_recognized')
    """
    global _last_recognize_error
    low = (url or "").lower()
    media_bytes: bytes | None = None
    media_ext = ".mp4"
    fallback_meta: dict | None = None

    # لایه 1: صفحه Embed اینستاگرام (بدون نیاز به لاگین)
    if "instagram.com" in low or "instagr.am" in low:
        media_bytes, media_ext, fallback_meta = await _fetch_instagram_embed_media(url)

    # لایه 2: yt-dlp (اصلی برای تیک‌تاک/شورتس/ایکس + پشتیبان برای اینستاگرام)
    if media_bytes is None and yt_dlp is not None:
        yt_bytes, yt_ext, yt_meta = await asyncio.to_thread(_download_social_with_ytdlp_sync, url)
        if yt_bytes:
            media_bytes, media_ext = yt_bytes, yt_ext
        if not fallback_meta and yt_meta:
            fallback_meta = yt_meta

    # اگر ویدیو/صدا با موفقیت دریافت شد، اولویت با تشخیص دقیق Shazam روی خود صداست
    if media_bytes:
        match = await recognize_music_from_media_bytes(
            media_bytes, ext=media_ext, allow_humming=True
        )
        if match:
            return match, "ok"
        if fallback_meta:
            return fallback_meta, "ok"
        _last_recognize_error = "Social Link: ویدیو بررسی شد اما آهنگ توسط Shazam شناسایی نشد."
        return None, "not_recognized"

    # اگر فایل ویدیو دانلود نشد ولی متادیتای رسمی آهنگ از Embed استخراج شده بود
    if fallback_meta:
        return fallback_meta, "ok"

    _last_recognize_error = f"Social Link Blocked: امکان باز کردن مستقیم لینک ({url[:50]}) فراهم نشد."
    return None, "access_blocked"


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
