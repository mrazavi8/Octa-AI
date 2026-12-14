import asyncio
import io
import logging
import os
import tempfile
import edge_tts
from google import genai
from google.genai import types

from config import (
    GEMINI_API_KEY,
    GEMINI_AUDIO_MODEL,
    GEMINI_TTS_MODEL,
    GROQ_STT_MODEL,
    groq_client,
)

logger = logging.getLogger(__name__)

_genai_client = genai.Client(api_key=GEMINI_API_KEY) if GEMINI_API_KEY else None


async def transcribe_voice(
    audio_bytes: bytes,
    filename: str = "voice.ogg",
    mime_type: str = "audio/ogg",
) -> str:
    """تبدیل ویس به متن: مسیر اصلی Groq Whisper، پشتیبان Gemini Native Audio"""
    if groq_client:
        try:
            buf = io.BytesIO(audio_bytes)
            buf.name = filename
            transcript = await asyncio.wait_for(
                groq_client.audio.transcriptions.create(
                    model=GROQ_STT_MODEL,
                    file=buf,
                    response_format="text",
                ),
                timeout=25.0,
            )
            text = (
                transcript
                if isinstance(transcript, str)
                else getattr(transcript, "text", "")
            ).strip()
            if text:
                logger.info("STT موفق از طریق Groq Whisper")
                return text
        except Exception as exc:
            logger.warning("خطا در Groq STT (%s)؛ سوییچ به Gemini Native Audio...", exc)

    if _genai_client:
        try:
            response = await asyncio.wait_for(
                _genai_client.aio.models.generate_content(
                    model=GEMINI_AUDIO_MODEL,
                    contents=[
                        "متن دقیق صحبت‌های داخل این فایل صوتی را بدون هیچ توضیح اضافه‌ای پیاده‌سازی (Transcribe) کن.",
                        types.Part.from_bytes(data=audio_bytes, mime_type=mime_type),
                    ],
                ),
                timeout=35.0,
            )
            if response.text and response.text.strip():
                logger.info("STT موفق از طریق Gemini Native Audio")
                return response.text.strip()
        except Exception as exc:
            logger.error("خطا در Gemini STT: %s", exc)

    raise RuntimeError("امکان پردازش فایل صوتی در حال حاضر فراهم نشد.")


async def _convert_to_telegram_ogg(
    raw_bytes: bytes,
    input_ext: str = ".mp3",
    is_raw_pcm: bool = False,
) -> bytes:
    """تبدیل غیرهمزمان صوت به OGG/Opus استاندارد ویس تلگرام با پاک‌سازی قطعی /tmp"""
    in_path = ""
    out_path = ""
    try:
        with tempfile.NamedTemporaryFile(suffix=input_ext, dir="/tmp", delete=False) as f_in:
            f_in.write(raw_bytes)
            in_path = f_in.name

        out_path = f"{in_path}.ogg"

        if is_raw_pcm:
            cmd = [
                "ffmpeg", "-y",
                "-f", "s16le", "-ar", "24000", "-ac", "1",
                "-i", in_path,
                "-c:a", "libopus", "-b:a", "48k", "-vbr", "on", "-application", "voip",
                out_path,
            ]
        else:
            cmd = [
                "ffmpeg", "-y",
                "-i", in_path,
                "-c:a", "libopus", "-b:a", "48k", "-vbr", "on", "-application", "voip",
                out_path,
            ]

        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.PIPE,
        )
        _, stderr = await asyncio.wait_for(proc.communicate(), timeout=30.0)
        if proc.returncode != 0:
            raise RuntimeError(f"خطای ffmpeg: {stderr.decode(errors='ignore')[:200]}")

        with open(out_path, "rb") as f_out:
            return f_out.read()
    finally:
        for path in (in_path, out_path):
            if path and os.path.exists(path):
                try:
                    os.remove(path)
                except OSError:
                    pass


async def _tts_with_gemini(text: str, gender: str) -> tuple[bytes, bool, str]:
    """تولید ویس با Gemini TTS"""
    if not _genai_client:
        raise RuntimeError("کلید Gemini تعریف نشده است.")

    voice_name = "Kore" if gender == "female" else "Puck"
    response = await asyncio.wait_for(
        _genai_client.aio.models.generate_content(
            model=GEMINI_TTS_MODEL,
            contents=f"متن زیر را با لحن طبیعی و روان فارسی بخوان:\n{text}",
            config=types.GenerateContentConfig(
                response_modalities=["AUDIO"],
                speech_config=types.SpeechConfig(
                    voice_config=types.VoiceConfig(
                        prebuilt_voice_config=types.PrebuiltVoiceConfig(voice_name=voice_name)
                    )
                ),
            ),
        ),
        timeout=35.0,
    )

    for part in response.candidates[0].content.parts:
        if getattr(part, "inline_data", None) and part.inline_data.data:
            mime = (part.inline_data.mime_type or "").lower()
            is_pcm = "pcm" in mime or "l16" in mime
            ext = ".pcm" if is_pcm else ".wav"
            return part.inline_data.data, is_pcm, ext

    raise RuntimeError("داده صوتی از Gemini TTS دریافت نشد.")


async def _tts_with_edge(text: str, gender: str) -> bytes:
    """تولید ویس بسیار طبیعی فارسی با edge-tts مایکروسافت"""
    voice = "fa-IR-FaridNeural" if gender == "male" else "fa-IR-DilaraNeural"
    communicate = edge_tts.Communicate(text=text, voice=voice)
    chunks = bytearray()
    async for chunk in communicate.stream():
        if chunk["type"] == "audio":
            chunks.extend(chunk["data"])
    if not chunks:
        raise RuntimeError("خروجی edge-tts خالی بود.")
    return bytes(chunks)


async def generate_persian_voice(
    text: str,
    gender: str = "female",
    prefer_gemini: bool = False,  # Edge-TTS به صورت پیش‌فرض برای طبیعی بودن کامل صدای فارسی
) -> tuple[bytes, str]:
    """تولید فایل .ogg آماده ارسال به تلگرام با صدای طبیعی مایکروسافت"""
    clean_text = text.replace("**", "").replace("###", "").replace("`", "").strip()[:2000]

    # استفاده از صدای طبیعی مایکروسافت به عنوان پیش‌فرض اول
    if not prefer_gemini:
        try:
            mp3_bytes = await _tts_with_edge(clean_text, gender)
            ogg_bytes = await _convert_to_telegram_ogg(mp3_bytes, input_ext=".mp3", is_raw_pcm=False)
            return ogg_bytes, "Edge-TTS (طبیعی)"
        except Exception as exc:
            logger.warning("Edge-TTS ناموفق بود (%s)؛ تلاش با Gemini...", str(exc)[:150])

    if _genai_client and GEMINI_TTS_MODEL:
        try:
            raw_audio, is_pcm, ext = await _tts_with_gemini(clean_text, gender)
            ogg_bytes = await _convert_to_telegram_ogg(raw_audio, input_ext=ext, is_raw_pcm=is_pcm)
            return ogg_bytes, "Gemini TTS"
        except Exception as exc:
            logger.warning("Gemini TTS نیز ناموفق بود: %s", exc)

    # تلاش مجدد با Edge-TTS در صورت نیاز
    mp3_bytes = await _tts_with_edge(clean_text, gender)
    ogg_bytes = await _convert_to_telegram_ogg(mp3_bytes, input_ext=".mp3", is_raw_pcm=False)
    return ogg_bytes, "Edge-TTS"
