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

logger = logging.getLogger(__name__)

UPSTASH_REDIS_REST_URL = clean_env("UPSTASH_REDIS_REST_URL")
UPSTASH_REDIS_REST_TOKEN = clean_env("UPSTASH_REDIS_REST_TOKEN")
SETTINGS_REDIS_KEY = "octa:bot_settings"

# متغیرهای اختیاری ACRCloud برای تشخیص سوت زدن و زمزمه بی‌کلام (Query-by-Humming)
ACRCLOUD_HOST = clean_env("ACRCLOUD_HOST")
ACRCLOUD_ACCESS_KEY = clean_env("ACRCLOUD_ACCESS_KEY")
ACRCLOUD_ACCESS_SECRET = clean_env("ACRCLOUD_ACCESS_SECRET")

_redis_http: httpx.AsyncClient | None = None
_acr_http: httpx.AsyncClient | None = None
_bg_music_detect_enabled: bool = True
_settings_loaded: bool = False
_last_recognize_error: str = ""

_PERSIAN_CHAR_RE = re.compile(r"[\u0600-\u06FF]")

# تشخیص درخواست صریح پیدا کردن موزیک روی ویس یا ویدیو
_EXPLICIT_FIND_MUSIC_RE = re.compile(
    r"(?:"
    r"(?:اسم|نام)\s*(?:این\s*)?(?:آهنگ|اهنگ|موزیک|موسیقی|ترانه)"
    r"|(?:این\s*)?(?:چه|کدوم|کدام)\s*(?:آهنگ|اهنگ|موزیک|ترانه)(?:ی|یه|ی‌یه|است|هست)"
    r"|(?:آهنگ|اهنگ|موزیک|موسیقی|ترانه)(?:ش|شو|ش\s*رو|اش|اش\s*رو|\s*این|\s*رو|\s*پس[\s\u200c]*زمینه)?\s*(?:پیدا\s*کن|بفرست|دانلود|بده|چیه|چیست|کدومه)"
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
    shz = "shazamio ✅" if Shazam else "shazamio ❌ (در requirements.txt نصب نشده)"
    acr = "ACRCloud Humming ✅" if (ACRCLOUD_HOST and ACRCLOUD_ACCESS_KEY and ACRCLOUD_ACCESS_SECRET) else "ACRCloud ⚪"
    bg = "پس‌زمینه: روشن" if _bg_music_detect_enabled else "پس‌زمینه: خاموش"
    return f"{shz} | {acr} | {bg}"


def get_last_music_recognize_error() -> str:
    return _last_recognize_error


def is_explicit_voice_music_find_request(text: str) -> bool:
    norm = (text or "").replace("ي", "ی").replace("ك", "ک").strip()
    if not norm or len(norm) > 200:
        return False
    return bool(_EXPLICIT_FIND_MUSIC_RE.search(norm))


def is_meaningless_transcription(text: str) -> bool:
    clean = (text or "").strip()
    if not clean or len(clean) < 3:
        return True
    return bool(_WHISPER_NOISE_RE.fullmatch(clean))


# ==============================================================================
# ۱. استخراج برش صوتی تمیز با ffmpeg (پشتیبانی از ویس، موزیک و ویدیو/ریلز)
# ==============================================================================
async def _extract_recognition_clip(
    raw_bytes: bytes,
    ext: str = ".ogg",
    duration_hint: int = 0,
) -> tuple[bytes, str]:
    """برش ۱۲ ثانیه‌ای استاندارد MP3 از فایل صوتی یا ویدیویی برای تشخیص سریع و دقیق"""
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


# ==============================================================================
# ۲. لایه ۱: تشخیص با shazamio (رایگان، سریع و بسیار دقیق برای آهنگ در حال پخش)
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
# ۳. لایه ۲ (اختیاری): تشخیص سوت و زمزمه بی‌کلام با ACRCloud Humming API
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
    - در حالت پس‌زمینه (allow_humming=False): فقط shazamio سبک و رایگان
    - در حالت صریح (allow_humming=True): shazamio + پشتیبان اختیاری ACRCloud Humming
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
# ۴. لایه ۳: تشخیص آهنگ از روی خواندن یا گفتن چند کلمه از شعر (Whisper + Serper + LLM)
# ==============================================================================
async def recognize_music_from_lyrics(spoken_text: str) -> dict | None:
    """
    وقتی کاربر چند خط از شعر یک آهنگ را می‌خواند یا نقل می‌کند و Shazam جوابی نداده،
    از روی متن پیاده‌شده با کمک Serper و LLM اسم واقعی آهنگ و خواننده را پیدا می‌کند.
    """
    clean = (spoken_text or "").replace("ي", "ی").replace("ك", "ک").strip()
    if is_meaningless_transcription(clean) or len(clean.split()) < 3:
        return None

    # حذف عبارت‌های دستوری از ابتدای متن تا خود شعر باقی بماند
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
