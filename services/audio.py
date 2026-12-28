import asyncio
import hashlib
import io
import logging
import re
import time
import httpx
from google import genai
from google.genai import types

from config import (
    FISH_AUDIO_API_KEYS,
    FISH_AUDIO_MODEL,
    FISH_VOICE_FEMALE,
    FISH_VOICE_MALE,
    GEMINI_API_KEY,
    GEMINI_AUDIO_MODEL,
    GROQ_STT_MODEL,
    clean_env,
    groq_client,
)
from services.storage import ensure_tts_latency_loaded, get_tts_latency

logger = logging.getLogger(__name__)
_genai = genai.Client(api_key=GEMINI_API_KEY) if GEMINI_API_KEY else None
_fish_http: httpx.AsyncClient | None = None
_fish_http_loop_id: int | None = None

try:
    import h2  # noqa: F401
    _HTTP2_AVAILABLE = True
except ImportError:
    _HTTP2_AVAILABLE = False

FISH_TTS_URL = "https://api.fish.audio/v1/tts"
FISH_AUDIO_FORMAT = clean_env("FISH_AUDIO_FORMAT", "opus").lower()
try:
    FISH_OPUS_BITRATE = int(clean_env("FISH_OPUS_BITRATE", "64000"))
except ValueError:
    FISH_OPUS_BITRATE = 64000
if FISH_OPUS_BITRATE not in (-1000, 24000, 32000, 48000, 64000):
    FISH_OPUS_BITRATE = 64000

# مدیریت استخر اکانت‌های چرخشی Fish Audio
FISH_QUOTA_COOLDOWN = 6 * 3600   # ۶ ساعت استراحت برای اتمام اعتبار یا خطای کلید
FISH_RATE_COOLDOWN = 300         # ۵ دقیقه استراحت برای محدودیت نرخ درخواست (429)
FISH_TEMP_COOLDOWN = 120         # ۲ دقیقه استراحت برای خطای موقت شبکه یا سرور
_fish_rr: int = 0
_fish_cooldowns: dict[str, float] = {}
_last_tts_error: str = ""
_force_mp3_fallback: bool = False


class _FishAudioError(RuntimeError):
    def __init__(self, status_code: int, detail: str):
        super().__init__(f"HTTP {status_code}: {detail}")
        self.status_code = status_code
        self.detail = detail


def _get_fish_http() -> httpx.AsyncClient:
    global _fish_http, _fish_http_loop_id
    loop_id = id(asyncio.get_running_loop())
    if _fish_http is None or _fish_http.is_closed or _fish_http_loop_id != loop_id:
        transport = httpx.AsyncHTTPTransport(
            local_address="0.0.0.0",
            http2=_HTTP2_AVAILABLE,
            retries=1,
            limits=httpx.Limits(max_keepalive_connections=10, max_connections=20),
        )
        _fish_http = httpx.AsyncClient(
            transport=transport,
            timeout=httpx.Timeout(45.0, connect=5.0),
        )
        _fish_http_loop_id = loop_id
    return _fish_http


async def close_audio_http() -> None:
    global _fish_http, _fish_http_loop_id
    if _fish_http and not _fish_http.is_closed:
        try:
            await _fish_http.aclose()
        except Exception:
            pass
    _fish_http = None
    _fish_http_loop_id = None


def _get_ordered_fish_keys() -> list[tuple[int, str]]:
    """انتخاب چرخشی (Round-Robin) اکانت‌های آماده Fish Audio"""
    global _fish_rr
    if not FISH_AUDIO_API_KEYS:
        return []
    now = time.monotonic()
    n = len(FISH_AUDIO_API_KEYS)
    start = _fish_rr % n
    _fish_rr = (_fish_rr + 1) % n
    return [
        (((start + i) % n) + 1, FISH_AUDIO_API_KEYS[(start + i) % n])
        for i in range(n)
        if _fish_cooldowns.get(FISH_AUDIO_API_KEYS[(start + i) % n], 0) <= now
    ]


def get_tts_pool_status() -> str:
    """نمایش وضعیت لحظه‌ای اکانت‌های Fish Audio برای دستور /debug"""
    if not FISH_AUDIO_API_KEYS:
        return "❌ هیچ کلیدی در FISH_AUDIO_API_KEYS تعریف نشده"
    now = time.monotonic()
    ready = sum(1 for k in FISH_AUDIO_API_KEYS if _fish_cooldowns.get(k, 0) <= now)
    cooling = len(FISH_AUDIO_API_KEYS) - ready
    fmt_lbl = "mp3-fallback" if _force_mp3_fallback else f"{FISH_AUDIO_FORMAT}@{FISH_OPUS_BITRATE}"
    return (
        f"✅ Fish Audio [{FISH_AUDIO_MODEL} | {fmt_lbl} | {get_tts_latency()}] "
        f"({ready} اکانت آماده | ⏳ {cooling} در استراحت | کل: {len(FISH_AUDIO_API_KEYS)})"
    )


def get_last_tts_error() -> str:
    return _last_tts_error


def _clean_text_for_tts(text: str) -> str:
    """پاک‌سازی نشانه‌های مارک‌داون و لینک‌ها برای خوانش روان فارسی"""
    cleaned = re.sub(r"\[([^\]]+)\]\(https?://[^\s)]+\)", r"\1", text)
    cleaned = re.sub(r"https?://\S+", "", cleaned)
    for ch in ("**", "###", "##", "`", "```"):
        cleaned = cleaned.replace(ch, "")
    cleaned = re.sub(r"[ \t]+", " ", cleaned)
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned)
    return cleaned.strip()[:2000]


def _pick_voice_id(gender: str) -> str:
    if gender == "male":
        return FISH_VOICE_MALE or FISH_VOICE_FEMALE
    return FISH_VOICE_FEMALE or FISH_VOICE_MALE


def build_tts_cache_key(text: str, gender: str = "female", voice_id: str = "") -> str:
    """ساخت کلید یکتای کش بر اساس متن تمیزشده + مدل + حالت latency فعال + شناسه گوینده"""
    clean = _clean_text_for_tts(text)
    if not clean:
        return ""
    norm = re.sub(r"\s+", " ", clean.replace("ي", "ی").replace("ك", "ک")).strip()
    resolved_vid = (voice_id or "").strip() or _pick_voice_id(gender) or gender
    seed = f"{FISH_AUDIO_MODEL}|{get_tts_latency()}|{resolved_vid}|{norm}"
    return hashlib.sha256(seed.encode("utf-8")).hexdigest()[:24]


async def transcribe_voice(
    audio_bytes: bytes, filename: str = "voice.ogg", mime_type: str = "audio/ogg"
) -> str:
    if groq_client:
        try:
            buf = io.BytesIO(audio_bytes)
            buf.name = filename
            res = await asyncio.wait_for(
                groq_client.audio.transcriptions.create(
                    model=GROQ_STT_MODEL, file=buf, response_format="text"
                ),
                timeout=25.0,
            )
            txt = (res if isinstance(res, str) else getattr(res, "text", "")).strip()
            if txt:
                return txt
        except Exception as exc:
            logger.warning("Groq STT failed: %s", exc)

    if _genai:
        try:
            res = await asyncio.wait_for(
                _genai.aio.models.generate_content(
                    model=GEMINI_AUDIO_MODEL,
                    contents=[
                        "متن دقیق این ویس را بدون هیچ توضیح اضافه‌ای پیاده‌سازی کن.",
                        types.Part.from_bytes(data=audio_bytes, mime_type=mime_type),
                    ],
                ),
                timeout=35.0,
            )
            if res.text and res.text.strip():
                return res.text.strip()
        except Exception as exc:
            logger.error("Gemini STT failed: %s", exc)

    raise RuntimeError("امکان پردازش فایل صوتی در حال حاضر فراهم نشد.")


async def _to_telegram_ogg_memory(raw: bytes) -> bytes:
    """تبدیل سریع درون‌حافظه‌ای (Pipe) بدون نوشتن فایل موقت روی دیسک"""
    cmd = [
        "ffmpeg", "-hide_banner", "-loglevel", "error",
        "-i", "pipe:0",
        "-c:a", "libopus", "-b:a", "48k",
        "-vbr", "on", "-application", "voip",
        "-f", "ogg", "pipe:1",
    ]
    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        out, err = await asyncio.wait_for(proc.communicate(input=raw), timeout=25.0)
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
    if proc.returncode != 0 or len(out) < 512:
        raise RuntimeError(f"ffmpeg error: {err.decode(errors='ignore')[:180]}")
    return out


async def _fish_audio_tts(
    api_key: str, text: str, gender: str, voice_id: str = "", latency_mode: str = "normal"
) -> tuple[bytes, str]:
    global _force_mp3_fallback
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
        "model": FISH_AUDIO_MODEL,
    }
    resolved_voice_id = (voice_id or "").strip() or _pick_voice_id(gender)

    want_opus = (FISH_AUDIO_FORMAT == "opus") and not _force_mp3_fallback
    payload: dict[str, object] = {
        "text": text,
        "format": "opus" if want_opus else "mp3",
        "latency": latency_mode if latency_mode in ("normal", "balanced", "low") else "normal",
    }
    if want_opus:
        payload["opus_bitrate"] = FISH_OPUS_BITRATE
    else:
        payload["mp3_bitrate"] = 128

    if resolved_voice_id:
        payload["reference_id"] = resolved_voice_id

    resp = await _get_fish_http().post(
        FISH_TTS_URL,
        headers=headers,
        json=payload,
    )

    if resp.status_code in (400, 422) and want_opus:
        logger.warning("Fish Audio rejected opus (%s); switching to mp3 fallback", resp.text[:140])
        _force_mp3_fallback = True
        fallback_payload: dict[str, object] = {
            "text": text,
            "format": "mp3",
            "mp3_bitrate": 128,
            "latency": latency_mode if latency_mode in ("normal", "balanced", "low") else "normal",
        }
        if resolved_voice_id:
            fallback_payload["reference_id"] = resolved_voice_id
        resp = await _get_fish_http().post(
            FISH_TTS_URL,
            headers=headers,
            json=fallback_payload,
        )
        want_opus = False

    if resp.status_code != 200:
        raise _FishAudioError(resp.status_code, resp.text[:240])
    if len(resp.content) < 512:
        raise _FishAudioError(500, "Empty audio returned from Fish Audio")
    return resp.content, ("opus" if want_opus else "mp3")


async def generate_persian_voice(
    text: str, gender: str = "female", voice_id: str = ""
) -> tuple[bytes, str]:
    global _last_tts_error
    clean = _clean_text_for_tts(text)
    if not clean:
        raise RuntimeError("متن معتبری برای تبدیل به صدا وجود ندارد.")

    if not FISH_AUDIO_API_KEYS:
        _last_tts_error = "FISH_AUDIO_API_KEYS در Railway تنظیم نشده است."
        raise RuntimeError(_last_tts_error)

    latency_mode = await ensure_tts_latency_loaded()
    ordered_keys = _get_ordered_fish_keys()
    if not ordered_keys:
        _last_tts_error = "تمام اکانت‌های Fish Audio موقتاً در استراحت (Cooldown) هستند."
        raise RuntimeError(_last_tts_error)

    errors: list[str] = []
    for acc_num, api_key in ordered_keys:
        try:
            t0 = time.monotonic()
            raw_audio, fmt_used = await _fish_audio_tts(
                api_key, clean, gender, voice_id=voice_id, latency_mode=latency_mode
            )
            api_s = time.monotonic() - t0

            t1 = time.monotonic()
            if raw_audio[:4] == b"OggS":
                ogg = raw_audio
                conv_tag = "direct-ogg"
            else:
                ogg = await _to_telegram_ogg_memory(raw_audio)
                conv_s = time.monotonic() - t1
                conv_tag = f"ffmpeg:{conv_s:.2f}s"

            _fish_cooldowns.pop(api_key, None)
            _last_tts_error = ""
            timing = f"{latency_mode} | api:{api_s:.2f}s, {conv_tag}"
            logger.info(
                "TTS موفق با Fish Audio Acc#%d (%s | %s | %s)",
                acc_num, FISH_AUDIO_MODEL, fmt_used, timing,
            )
            return ogg, f"Fish #Acc{acc_num} ({FISH_AUDIO_MODEL} | {timing})"
        except _FishAudioError as exc:
            err_msg = f"Acc#{acc_num} -> {str(exc)[:180]}"
            errors.append(err_msg)
            logger.warning("Fish Audio %s", err_msg)
            low_detail = exc.detail.lower()

            if exc.status_code == 404 or any(
                w in low_detail for w in ("reference", "model not found", "invalid model")
            ):
                break

            is_quota_or_auth = exc.status_code in (401, 402, 403) or any(
                w in low_detail
                for w in ("balance", "credit", "quota", "insufficient", "payment", "invalid api", "unauthorized")
            )
            if is_quota_or_auth:
                _fish_cooldowns[api_key] = time.monotonic() + FISH_QUOTA_COOLDOWN
            elif exc.status_code == 429:
                _fish_cooldowns[api_key] = time.monotonic() + FISH_RATE_COOLDOWN
            else:
                _fish_cooldowns[api_key] = time.monotonic() + FISH_TEMP_COOLDOWN
        except Exception as exc:
            err_msg = f"Acc#{acc_num} -> {type(exc).__name__}: {str(exc)[:150]}"
            errors.append(err_msg)
            logger.warning("Fish Audio %s", err_msg)
            _fish_cooldowns[api_key] = time.monotonic() + FISH_TEMP_COOLDOWN

    _last_tts_error = " | ".join(errors[-2:])
    raise RuntimeError(f"تولید ویس با Fish Audio ناموفق بود ({_last_tts_error[:220]})")

# END_OF_AUDIO_FILE
