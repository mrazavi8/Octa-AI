import asyncio
import io
import logging
import os
import re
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
_genai = genai.Client(api_key=GEMINI_API_KEY) if GEMINI_API_KEY else None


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
    clean = text.replace("**", "").replace("###", "").replace("`", "").strip()[:2000]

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

    mp3 = await _edge_tts(clean, gender)
    ogg = await _to_telegram_ogg(mp3, ext=".mp3", pcm_rate=0)
    logger.info("TTS با Edge-TTS انجام شد")
    return ogg, "Edge-TTS"

# END_OF_AUDIO_FILE
