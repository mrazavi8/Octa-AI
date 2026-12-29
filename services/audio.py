import asyncio
import hashlib
import io
import logging
import os
import re
import tempfile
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
    groq_client,
)
from services.storage import (
    VALID_TTS_LATENCIES,
    ensure_tts_latency_loaded,
    get_tts_latency,
)

logger = logging.getLogger(__name__)
_genai = genai.Client(api_key=GEMINI_API_KEY) if GEMINI_API_KEY else None
_fish_http: httpx.AsyncClient | None = None
_fish_http_loop_id: int | None = None

FISH_TTS_URL = "https://api.fish.audio/v1/tts"

# مدیریت استخر اکانت‌های چرخشی Fish Audio
FISH_QUOTA_COOLDOWN = 6 * 3600   # ۶ ساعت استراحت برای اتمام اعتبار یا خطای کلید
FISH_RATE_COOLDOWN = 300         # ۵ دقیقه استراحت برای محدودیت نرخ درخواست (429)
FISH_TEMP_COOLDOWN = 120         # ۲ دقیقه استراحت برای خطای موقت شبکه یا سرور
_fish_rr: int = 0
_fish_cooldowns: dict[str, float] = {}
_last_tts_error: str = ""


class _FishAudioError(RuntimeError):
    def __init__(self, status_code: int, detail: str):
        super().__init__(f"HTTP {status_code}: {detail}")
        self.status_code = status_code
        self.detail = detail


def _resolve_latency(latency: str | None = None) -> str:
    mode = (latency if latency is not None else (get_tts_latency() or "normal")).strip().lower()
    return mode if mode in VALID_TTS_LATENCIES else "normal"


def _get_fish_http() -> httpx.AsyncClient:
    global _fish_http, _fish_http_loop_id
    loop_id = id(asyncio.get_running_loop())
    if _fish_http is None or _fish_http.is_closed or _fish_http_loop_id != loop_id:
        _fish_http = httpx.AsyncClient(
            timeout=httpx.Timeout(60.0, connect=10.0),
            limits=httpx.Limits(max_keepalive_connections=10, max_connections=20),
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
    lat = _resolve_latency()
    voice_info = "صدای فارسی اختصاصی" if (FISH_VOICE_FEMALE or FISH_VOICE_MALE) else "صدای پیش‌فرض"
    return (
        f"✅ Fish Audio [{FISH_AUDIO_MODEL} | mp3 | {lat} | {voice_info}] "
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


def build_tts_cache_key(
    text: str,
    gender: str = "female",
    voice_id: str = "",
    latency: str | None = None,
) -> str:
    """ساخت کلید یکتای کش بر اساس متن تمیزشده + مدل + فرمت + latency + شناسه گوینده"""
    clean = _clean_text_for_tts(text)
    if not clean:
        return ""
    norm = re.sub(r"\s+", " ", clean.replace("ي", "ی").replace("ك", "ک")).strip()
    resolved_vid = (voice_id or "").strip() or _pick_voice_id(gender) or gender
    lat = _resolve_latency(latency)
    seed = f"{FISH_AUDIO_MODEL}|mp3-{lat}|{resolved_vid}|{norm}"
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


async def _to_telegram_ogg(raw: bytes, ext: str = ".mp3") -> bytes:
    in_path, out_path = "", ""
    try:
        with tempfile.NamedTemporaryFile(suffix=ext, dir="/tmp", delete=False) as f:
            f.write(raw)
            in_path = f.name
        out_path = f"{in_path}.ogg"

        cmd = [
            "ffmpeg", "-y", "-i", in_path, "-c:a", "libopus", "-b:a", "48k",
            "-vbr", "on", "-application", "voip", out_path,
        ]

        proc = await asyncio.create_subprocess_exec(
            *cmd, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE
        )
        _, err = await asyncio.wait_for(proc.communicate(), timeout=30.0)
        if proc.returncode != 0:
            raise RuntimeError(f"ffmpeg error: {err.decode(errors='ignore')[:180]}")
        with open(out_path, "rb") as f_out:
            return f_out.read()
    finally:
        for p in (in_path, out_path):
            if p and os.path.exists(p):
                try:
                    os.remove(p)
                except OSError:
                    pass


async def _fish_audio_tts(
    api_key: str,
    text: str,
    gender: str,
    voice_id: str = "",
    latency: str | None = None,
) -> bytes:
    lat = _resolve_latency(latency)
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
        "model": FISH_AUDIO_MODEL,
    }
    payload: dict[str, object] = {
        "text": text,
        "format": "mp3",
        "mp3_bitrate": 128,
        "latency": lat,
    }
    resolved_voice_id = (voice_id or "").strip() or _pick_voice_id(gender)
    if resolved_voice_id:
        payload["reference_id"] = resolved_voice_id

    resp = await _get_fish_http().post(
        FISH_TTS_URL,
        headers=headers,
        json=payload,
    )
    if resp.status_code != 200:
        raise _FishAudioError(resp.status_code, resp.text[:240])
    if len(resp.content) < 1024:
        raise _FishAudioError(500, "Empty audio returned from Fish Audio")
    return resp.content


async def generate_persian_voice(
    text: str,
    gender: str = "female",
    voice_id: str = "",
    latency: str | None = None,
) -> tuple[bytes, str]:
    global _last_tts_error
    clean = _clean_text_for_tts(text)
    if not clean:
        raise RuntimeError("متن معتبری برای تبدیل به صدا وجود ندارد.")

    if not FISH_AUDIO_API_KEYS:
        _last_tts_error = "FISH_AUDIO_API_KEYS در Railway تنظیم نشده است."
        raise RuntimeError(_last_tts_error)

    ordered_keys = _get_ordered_fish_keys()
    if not ordered_keys:
        _last_tts_error = "تمام اکانت‌های Fish Audio موقتاً در استراحت (Cooldown) هستند."
        raise RuntimeError(_last_tts_error)

    if latency is None:
        await ensure_tts_latency_loaded()
    lat = _resolve_latency(latency)

    errors: list[str] = []
    for acc_num, api_key in ordered_keys:
        try:
            t0 = time.monotonic()
            mp3 = await _fish_audio_tts(api_key, clean, gender, voice_id=voice_id, latency=lat)
            api_s = time.monotonic() - t0

            t1 = time.monotonic()
            ogg = await _to_telegram_ogg(mp3, ext=".mp3")
            conv_s = time.monotonic() - t1

            _fish_cooldowns.pop(api_key, None)
            _last_tts_error = ""
            timing = f"api:{api_s:.2f}s, ffmpeg:{conv_s:.2f}s"
            logger.info(
                "TTS موفق با Fish Audio Acc#%d (%s | %s | %s)",
                acc_num,
                FISH_AUDIO_MODEL,
                lat,
                timing,
            )
            return ogg, f"Fish Audio #Acc{acc_num} ({FISH_AUDIO_MODEL} | {lat} | {timing})"
        except _FishAudioError as exc:
            err_msg = f"Acc#{acc_num} -> {str(exc)[:180]}"
            errors.append(err_msg)
            logger.warning("Fish Audio %s", err_msg)
            low_detail = exc.detail.lower()

            # اگر شناسه صدا، مدل یا مقدار latency اشتباه باشد، کلیدهای بعدی را بی‌جهت وارد استراحت نکن
            if exc.status_code == 404 or any(
                w in low_detail for w in ("reference", "model not found", "invalid model", "latency")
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
