import asyncio
import io
import logging
import os
import re
import tempfile
import time
import edge_tts
import httpx
from google import genai
from google.genai import types

from config import (
    ELEVENLABS_API_KEYS,
    ELEVENLABS_MODEL_ID,
    ELEVENLABS_VOICE_FEMALE,
    ELEVENLABS_VOICE_MALE,
    GEMINI_API_KEY,
    GEMINI_AUDIO_MODEL,
    GEMINI_TTS_MODEL,
    GROQ_STT_MODEL,
    groq_client,
)

logger = logging.getLogger(__name__)
_genai = genai.Client(api_key=GEMINI_API_KEY) if GEMINI_API_KEY else None
_eleven_http: httpx.AsyncClient | None = None

# مدیریت استخر اکانت‌های چرخشی ElevenLabs
ELEVEN_QUOTA_COOLDOWN = 6 * 3600   # ۶ ساعت استراحت برای اتمام کردیت یا خطای احراز هویت
ELEVEN_RATE_COOLDOWN = 300         # ۵ دقیقه استراحت برای شلوغی/محدودیت هم‌زمانی (429)
ELEVEN_TEMP_COOLDOWN = 120         # ۲ دقیقه استراحت برای خطای موقت شبکه یا سرور
_eleven_rr: int = 0
_eleven_cooldowns: dict[str, float] = {}


class _ElevenLabsError(RuntimeError):
    def __init__(self, status_code: int, detail: str):
        super().__init__(f"HTTP {status_code}: {detail}")
        self.status_code = status_code
        self.detail = detail


def _get_eleven_http() -> httpx.AsyncClient:
    global _eleven_http
    if _eleven_http is None or _eleven_http.is_closed:
        _eleven_http = httpx.AsyncClient(
            timeout=httpx.Timeout(45.0, connect=10.0),
            limits=httpx.Limits(max_keepalive_connections=10, max_connections=20),
        )
    return _eleven_http


def _get_ordered_eleven_keys() -> list[tuple[int, str]]:
    """انتخاب چرخشی (Round-Robin) اکانت‌های آماده ElevenLabs"""
    global _eleven_rr
    if not ELEVENLABS_API_KEYS:
        return []
    now = time.monotonic()
    n = len(ELEVENLABS_API_KEYS)
    start = _eleven_rr % n
    _eleven_rr = (_eleven_rr + 1) % n
    return [
        (((start + i) % n) + 1, ELEVENLABS_API_KEYS[(start + i) % n])
        for i in range(n)
        if _eleven_cooldowns.get(ELEVENLABS_API_KEYS[(start + i) % n], 0) <= now
    ]


def get_tts_pool_status() -> str:
    """نمایش وضعیت لحظه‌ای اکانت‌های ElevenLabs برای دستور /debug"""
    if not ELEVENLABS_API_KEYS:
        return "⚪ تنظیم نشده (استفاده از Gemini / Edge-TTS)"
    now = time.monotonic()
    ready = sum(1 for k in ELEVENLABS_API_KEYS if _eleven_cooldowns.get(k, 0) <= now)
    cooling = len(ELEVENLABS_API_KEYS) - ready
    return (
        f"✅ ElevenLabs {ELEVENLABS_MODEL_ID} "
        f"({ready} اکانت آماده | ⏳ {cooling} در استراحت | کل: {len(ELEVENLABS_API_KEYS)})"
    )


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


async def _to_telegram_ogg(raw: bytes, ext: str = ".mp3", pcm_rate: int = 0) -> bytes:
    in_path, out_path = "", ""
    try:
        with tempfile.NamedTemporaryFile(suffix=ext, dir="/tmp", delete=False) as f:
            f.write(raw)
            in_path = f.name
        out_path = f"{in_path}.ogg"

        if pcm_rate > 0:
            cmd = [
                "ffmpeg", "-y", "-f", "s16le", "-ar", str(pcm_rate), "-ac", "1",
                "-i", in_path, "-c:a", "libopus", "-b:a", "48k", "-vbr", "on",
                "-application", "voip", out_path,
            ]
        else:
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


async def _elevenlabs_tts(api_key: str, text: str, gender: str) -> bytes:
    voice_id = ELEVENLABS_VOICE_MALE if gender == "male" else ELEVENLABS_VOICE_FEMALE
    url = f"https://api.elevenlabs.io/v1/text-to-speech/{voice_id}"
    headers = {
        "xi-api-key": api_key,
        "Content-Type": "application/json",
        "Accept": "audio/mpeg",
    }
    payload = {
        "text": text,
        "model_id": ELEVENLABS_MODEL_ID,
        "voice_settings": {
            "stability": 0.5,
            "similarity_boost": 0.75,
        },
    }
    resp = await _get_eleven_http().post(
        url,
        headers=headers,
        params={"output_format": "mp3_44100_128"},
        json=payload,
    )
    if resp.status_code != 200:
        raise _ElevenLabsError(resp.status_code, resp.text[:220])
    if len(resp.content) < 1024:
        raise _ElevenLabsError(500, "Empty audio returned from ElevenLabs")
    return resp.content


async def _gemini_tts(model_name: str, text: str, gender: str) -> tuple[bytes, int, str]:
    voice = "Aoede" if gender == "female" else "Puck"
    res = await asyncio.wait_for(
        _genai.aio.models.generate_content(
            model=model_name,
            contents=f"Read the following Persian text warmly, naturally, and expressively:\n{text}",
            config=types.GenerateContentConfig(
                response_modalities=["AUDIO"],
                speech_config=types.SpeechConfig(
                    voice_config=types.VoiceConfig(
                        prebuilt_voice_config=types.PrebuiltVoiceConfig(voice_name=voice)
                    )
                ),
            ),
        ),
        timeout=35.0,
    )
    for part in res.candidates[0].content.parts:
        inline = getattr(part, "inline_data", None)
        if inline and inline.data:
            mime = (inline.mime_type or "").lower()
            if "pcm" in mime or "l16" in mime:
                m = re.search(r"rate=(\d+)", mime)
                rate = int(m.group(1)) if m else 24000
                return inline.data, rate, ".pcm"
            return inline.data, 0, ".wav" if "wav" in mime else ".mp3"
    raise RuntimeError("No audio returned from Gemini TTS")


async def _edge_tts(text: str, gender: str) -> bytes:
    voice = "fa-IR-FaridNeural" if gender == "male" else "fa-IR-DilaraNeural"
    comm = edge_tts.Communicate(text=text, voice=voice, rate="-2%")
    buf = bytearray()
    async for chunk in comm.stream():
        if chunk["type"] == "audio":
            buf.extend(chunk["data"])
    if not buf:
        raise RuntimeError("Empty edge-tts audio")
    return bytes(buf)


async def generate_persian_voice(
    text: str, gender: str = "female", prefer_gemini: bool = True
) -> tuple[bytes, str]:
    clean = (
        text.replace("**", "")
        .replace("###", "")
        .replace("##", "")
        .replace("`", "")
        .strip()[:2000]
    )

    # اولویت ۱: چرخش بین اکانت‌های ElevenLabs
    ordered_keys = _get_ordered_eleven_keys()
    for acc_num, api_key in ordered_keys:
        try:
            mp3 = await _elevenlabs_tts(api_key, clean, gender)
            ogg = await _to_telegram_ogg(mp3, ext=".mp3", pcm_rate=0)
            _eleven_cooldowns.pop(api_key, None)
            logger.info("TTS موفق با ElevenLabs Acc#%d (%s)", acc_num, ELEVENLABS_MODEL_ID)
            return ogg, f"ElevenLabs #Acc{acc_num} ({ELEVENLABS_MODEL_ID})"
        except _ElevenLabsError as exc:
            low_detail = exc.detail.lower()
            logger.warning("ElevenLabs Acc#%d ناموفق بود: %s", acc_num, str(exc)[:220])

            # اگر مشکل از Voice ID یا Model ID باشد، چرخش روی کلیدهای دیگر بی‌فایده است
            if exc.status_code == 404 or "voice_not_found" in low_detail or "model_not_found" in low_detail:
                break

            is_quota_or_auth = exc.status_code in (401, 402, 403) or any(
                w in low_detail
                for w in ("quota", "credit", "insufficient", "unusual", "disabled", "invalid_api_key", "paid")
            )
            if is_quota_or_auth:
                _eleven_cooldowns[api_key] = time.monotonic() + ELEVEN_QUOTA_COOLDOWN
            elif exc.status_code == 429:
                _eleven_cooldowns[api_key] = time.monotonic() + ELEVEN_RATE_COOLDOWN
            else:
                _eleven_cooldowns[api_key] = time.monotonic() + ELEVEN_TEMP_COOLDOWN
        except Exception as exc:
            logger.warning("ElevenLabs Acc#%d خطای شبکه/تایم‌اوت: %s", acc_num, str(exc)[:180])
            _eleven_cooldowns[api_key] = time.monotonic() + ELEVEN_TEMP_COOLDOWN

    # اولویت ۲ (پشتیبان): Gemini TTS
    if prefer_gemini and _genai:
        models = []
        for m in [GEMINI_TTS_MODEL, "gemini-2.5-flash-preview-tts", "gemini-2.5-pro-preview-tts"]:
            if m and m not in models:
                models.append(m)
        for model in models:
            try:
                raw, pcm_rate, ext = await _gemini_tts(model, clean, gender)
                ogg = await _to_telegram_ogg(raw, ext=ext, pcm_rate=pcm_rate)
                logger.info("TTS موفق با %s", model)
                return ogg, f"Gemini ({model})"
            except Exception as exc:
                logger.warning("Gemini TTS (%s) ناموفق بود: %s", model, str(exc)[:180])

    # اولویت ۳ (پشتیبان نهایی): Edge-TTS
    mp3 = await _edge_tts(clean, gender)
    ogg = await _to_telegram_ogg(mp3, ext=".mp3", pcm_rate=0)
    logger.info("TTS با Edge-TTS انجام شد")
    return ogg, "Edge-TTS"

# END_OF_AUDIO_FILE
