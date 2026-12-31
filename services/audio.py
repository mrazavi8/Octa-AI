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

FISH_QUOTA_COOLDOWN = 6 * 3600   # ۶ ساعت استراحت برای اتمام اعتبار یا خطای کلید
FISH_RATE_COOLDOWN = 300         # ۵ دقیقه استراحت برای محدودیت نرخ درخواست (429)
FISH_TEMP_COOLDOWN = 120         # ۲ دقیقه استراحت برای خطای موقت سرور
MAX_READ_TIMEOUT_RETRIES = 3     # سقف تکرار تایم‌اوت برای هر تکه

# تنظیمات تکه‌بندی موازی برای افزایش سرعت تحویل ویس‌های متوسط و بلند
TTS_CHUNK_THRESHOLD = 280        # متن‌های کوتاه‌تر در یک درخواست تکی ارسال می‌شوند
TTS_CHUNK_TARGET = 240           # اندازه هدف هر تکه در پردازش موازی
TTS_MAX_PARALLEL_CHUNKS = 5      # هماهنگ با سقف ۵ درخواست همزمان اکانت رایگان Fish Audio

_PERSIAN_CHAR_RE = re.compile(r"[\u0600-\u06FF]")
_LATIN_CHAR_RE = re.compile(r"[A-Za-z]")
_CJK_CHAR_RE = re.compile(r"[\u4e00-\u9fff\u3040-\u30ff\uac00-\ud7af]")
_BIDI_RE = re.compile(r"[\u200e\u200f\u202a-\u202e\u2066-\u2069\ufeff]+")
_EMOJI_STRIP_RE = re.compile(r"[\U0001F1E0-\U0001FAFF\u2600-\u27BF\uFE0F\u200D]+")
_TR_HEADER_RE = re.compile(r"^\s*ترجمه\s*\([^)\n]{1,60}\)\s*:?\s*", re.UNICODE)
_TR_NOTE_RE = re.compile(r"^\s*متن\s+مبدأ\s+[^\n]{1,80}ترجمه\s+شد\.?\s*", re.UNICODE)
_SENTENCE_SPLIT_RE = re.compile(r"(?<=[.!؟?؛\n])\s+")

_fish_rr: int = 0
_fish_cooldowns: dict[str, float] = {}
_last_tts_error: str = ""


class _FishAudioError(RuntimeError):
    def __init__(self, status_code: int, detail: str):
        super().__init__(f"HTTP {status_code}: {detail}")
        self.status_code = status_code
        self.detail = detail


def _resolve_latency(latency: str | None = None) -> str:
    mode = (latency if latency is not None else (get_tts_latency() or "balanced")).strip().lower()
    return mode if mode in VALID_TTS_LATENCIES else "balanced"


def _get_fish_http() -> httpx.AsyncClient:
    global _fish_http, _fish_http_loop_id
    loop_id = id(asyncio.get_running_loop())
    if _fish_http is None or _fish_http.is_closed or _fish_http_loop_id != loop_id:
        _fish_http = httpx.AsyncClient(
            timeout=httpx.Timeout(60.0, connect=8.0),
            limits=httpx.Limits(max_keepalive_connections=15, max_connections=30),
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
    if not FISH_AUDIO_API_KEYS:
        return "❌ هیچ کلیدی در FISH_AUDIO_API_KEYS تعریف نشده"
    now = time.monotonic()
    ready = sum(1 for k in FISH_AUDIO_API_KEYS if _fish_cooldowns.get(k, 0) <= now)
    cooling = len(FISH_AUDIO_API_KEYS) - ready
    lat = _resolve_latency()
    voice_info = "صدای فارسی اختصاصی" if (FISH_VOICE_FEMALE or FISH_VOICE_MALE) else "صدای پیش‌فرض"
    lat_note = "balanced(auto)" if FISH_AUDIO_MODEL.lower() == "s3-pro-free" else lat
    return (
        f"✅ Fish Audio [{FISH_AUDIO_MODEL} | opus | {lat_note} | {voice_info}] "
        f"({ready} اکانت آماده | ⏳ {cooling} در استراحت | کل: {len(FISH_AUDIO_API_KEYS)})"
    )


def get_last_tts_error() -> str:
    return _last_tts_error


def _clean_text_for_tts(text: str) -> str:
    """پاک‌سازی مارک‌داون، لینک، کاراکترهای نامرئی BiDi، اموجی‌ها و هدر کارت ترجمه"""
    cleaned = text or ""
    cleaned = _BIDI_RE.sub("", cleaned)
    cleaned = re.sub(r"\[([^\]]+)\]\(https?://[^\s)]+\)", r"\1", cleaned)
    cleaned = re.sub(r"https?://\S+", "", cleaned)
    for ch in ("**", "###", "##", "`", "```"):
        cleaned = cleaned.replace(ch, "")
    cleaned = _EMOJI_STRIP_RE.sub(" ", cleaned)
    cleaned = _TR_HEADER_RE.sub("", cleaned)
    cleaned = _TR_NOTE_RE.sub("", cleaned)
    cleaned = re.sub(r"[ \t]+", " ", cleaned)
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned)
    return cleaned.strip()[:2000]


def _split_text_for_parallel_tts(text: str) -> list[str]:
    """تقسیم هوشمند متن بلند به حداکثر ۵ تکه روی مرز جملات و پاراگراف‌ها"""
    if len(text) <= TTS_CHUNK_THRESHOLD:
        return [text]

    # اندازه هدف داینامیک تا تعداد کل تکه‌ها از TTS_MAX_PARALLEL_CHUNKS بیشتر نشود
    target = max(TTS_CHUNK_TARGET, (len(text) + TTS_MAX_PARALLEL_CHUNKS - 1) // TTS_MAX_PARALLEL_CHUNKS)
    raw_parts = [p.strip() for p in _SENTENCE_SPLIT_RE.split(text) if p.strip()]

    # اگر جمله‌ای به تنهایی خیلی بلند بود، روی ویرگول یا فاصله بشکند
    units: list[str] = []
    for part in raw_parts:
        if len(part) <= target + 80:
            units.append(part)
            continue
        words = part.split(" ")
        cur = ""
        for w in words:
            cand = f"{cur} {w}".strip() if cur else w
            if len(cand) > target and cur:
                units.append(cur)
                cur = w
            else:
                cur = cand
        if cur:
            units.append(cur)

    chunks: list[str] = []
    buf = ""
    for u in units:
        cand = f"{buf} {u}".strip() if buf else u
        if len(cand) > target and buf and len(chunks) < TTS_MAX_PARALLEL_CHUNKS - 1:
            chunks.append(buf)
            buf = u
        else:
            buf = cand
    if buf:
        chunks.append(buf)

    return chunks or [text]


def _is_predominantly_persian(clean_text: str) -> bool:
    fa_cnt = len(_PERSIAN_CHAR_RE.findall(clean_text))
    other_cnt = len(_CJK_CHAR_RE.findall(clean_text)) + len(_LATIN_CHAR_RE.findall(clean_text))
    return fa_cnt > 0 and fa_cnt >= other_cnt


def _pick_voice_id(gender: str) -> str:
    if gender == "male":
        return FISH_VOICE_MALE or FISH_VOICE_FEMALE
    return FISH_VOICE_FEMALE or FISH_VOICE_MALE


def _read_timeout_for_chunk(chunk_text: str, is_fa: bool) -> float:
    if not is_fa:
        return 42.0 if len(chunk_text) < 280 else 55.0
    return 50.0 if len(chunk_text) >= 320 else 40.0


def build_tts_cache_key(
    text: str,
    gender: str = "female",
    voice_id: str = "",
    latency: str | None = None,
) -> str:
    clean = _clean_text_for_tts(text)
    if not clean:
        return ""
    norm = re.sub(r"\s+", " ", clean.replace("ي", "ی").replace("ك", "ک")).strip()
    is_fa = _is_predominantly_persian(clean)
    resolved_vid = (
        ((voice_id or "").strip() or _pick_voice_id(gender) or gender)
        if is_fa
        else "default-intl"
    )
    lat = "auto" if FISH_AUDIO_MODEL.lower() == "s3-pro-free" else _resolve_latency(latency)
    seed = f"{FISH_AUDIO_MODEL}|opus-{lat}|{resolved_vid}|{norm}"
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


async def _to_telegram_ogg(raw: bytes, ext: str = ".opus") -> bytes:
    """تبدیل صوت به OGG/Opus استاندارد تلگرام (فقط در صورت نیاز)"""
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


async def _concat_audio_chunks_to_ogg(chunks: list[bytes]) -> bytes:
    """اتصال تمیز چند تکه صوتی به یک ویس OGG/Opus یکپارچه با مدت‌زمان و ویوفرم دقیق تلگرام"""
    if len(chunks) == 1:
        # اگر خروجی مستقیم Fish Audio از قبل کانتینر OGG/Opus باشد، بدون FFmpeg برمی‌گردد
        if chunks[0].startswith(b"OggS"):
            return chunks[0]
        is_mp3 = chunks[0][:3] == b"ID3" or (
            len(chunks[0]) > 1 and chunks[0][0] == 0xFF and (chunks[0][1] & 0xE0) == 0xE0
        )
        return await _to_telegram_ogg(chunks[0], ext=".mp3" if is_mp3 else ".opus")

    temp_files: list[str] = []
    out_path = ""
    try:
        cmd = ["ffmpeg", "-y"]
        for raw in chunks:
            ext = ".ogg" if raw.startswith(b"OggS") else ".mp3"
            with tempfile.NamedTemporaryFile(suffix=ext, dir="/tmp", delete=False) as f:
                f.write(raw)
                temp_files.append(f.name)
                cmd.extend(["-i", f.name])

        with tempfile.NamedTemporaryFile(suffix=".ogg", dir="/tmp", delete=False) as f_out:
            out_path = f_out.name

        filter_inputs = "".join(f"[{i}:a]" for i in range(len(temp_files)))
        cmd.extend([
            "-filter_complex", f"{filter_inputs}concat=n={len(temp_files)}:v=0:a=1[outa]",
            "-map", "[outa]",
            "-c:a", "libopus", "-b:a", "48k", "-vbr", "on", "-application", "voip",
            out_path,
        ])

        proc = await asyncio.create_subprocess_exec(
            *cmd, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE
        )
        _, err = await asyncio.wait_for(proc.communicate(), timeout=35.0)
        if proc.returncode != 0:
            raise RuntimeError(f"ffmpeg concat error: {err.decode(errors='ignore')[:180]}")
        with open(out_path, "rb") as f_res:
            return f_res.read()
    finally:
        for p in (*temp_files, out_path):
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
    use_reference: bool = True,
    read_timeout: float = 40.0,
    audio_format: str = "opus",
) -> bytes:
    lat = _resolve_latency(latency)
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
        "model": FISH_AUDIO_MODEL,
    }
    payload: dict[str, object] = {
        "text": text,
        "format": audio_format,
    }
    # روی مدل s3-pro-free حالت پیش‌فرض خودکار balanced است
    if FISH_AUDIO_MODEL.lower() != "s3-pro-free":
        payload["latency"] = lat

    if use_reference:
        resolved_voice_id = (voice_id or "").strip() or _pick_voice_id(gender)
        if resolved_voice_id:
            payload["reference_id"] = resolved_voice_id

    resp = await _get_fish_http().post(
        FISH_TTS_URL,
        headers=headers,
        json=payload,
        timeout=httpx.Timeout(read=read_timeout, connect=8.0, write=10.0, pool=10.0),
    )
    if resp.status_code != 200:
        raise _FishAudioError(resp.status_code, resp.text[:240])
    if len(resp.content) < 512:
        raise _FishAudioError(500, "Empty audio returned from Fish Audio")
    return resp.content


async def _synthesize_single_chunk(
    chunk_text: str,
    gender: str,
    voice_id: str,
    lat: str,
    has_cjk: bool,
    is_fa: bool,
) -> tuple[bytes, int, bool]:
    """تولید یک تکه صوتی با چرخش خودکار روی اکانت‌های آماده"""
    ordered_keys = _get_ordered_fish_keys()
    if not ordered_keys:
        raise RuntimeError("تمام اکانت‌های Fish Audio موقتاً در استراحت (Cooldown) هستند.")

    read_timeout = _read_timeout_for_chunk(chunk_text, is_fa=is_fa)
    errors: list[str] = []
    timeout_hits = 0

    for acc_num, api_key in ordered_keys:
        # برای زبان‌های غیرفارسی (روسی، انگلیسی، عربی، چینی و...) مستقیم صدای چندزبانه پیش‌فرض Fish Audio استفاده می‌شود
        use_ref = is_fa and (not has_cjk)
        fmt = "mp3" if timeout_hits > 0 else "opus"
        try:
            audio_bytes = await _fish_audio_tts(
                api_key,
                chunk_text,
                gender,
                voice_id=voice_id,
                latency=lat,
                use_reference=use_ref,
                read_timeout=read_timeout,
                audio_format=fmt,
            )
            _fish_cooldowns.pop(api_key, None)
            return audio_bytes, acc_num, use_ref
        except _FishAudioError as exc:
            err_msg = f"Acc#{acc_num} -> {str(exc)[:180]}"
            errors.append(err_msg)
            logger.warning("Fish Audio %s", err_msg)
            low_detail = exc.detail.lower()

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
        except httpx.ReadTimeout:
            timeout_hits += 1
            mode_note = f"{'ref' if use_ref else 'default-voice'}/{fmt}"
            preview = chunk_text[:30].replace("\n", " ")
            err_msg = (
                f"Acc#{acc_num} -> ReadTimeout "
                f"({read_timeout:.0f}s, {mode_note}, len={len(chunk_text)}, txt={preview!r})"
            )
            errors.append(err_msg)
            logger.warning("Fish Audio %s", err_msg)
            if timeout_hits >= MAX_READ_TIMEOUT_RETRIES:
                break
        except Exception as exc:
            err_msg = f"Acc#{acc_num} -> {type(exc).__name__}: {str(exc)[:150]}"
            errors.append(err_msg)
            logger.warning("Fish Audio %s", err_msg)
            _fish_cooldowns[api_key] = time.monotonic() + FISH_TEMP_COOLDOWN

    raise RuntimeError(" | ".join(errors[-2:]) if errors else "خطای ناشناخته در Fish Audio")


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

    if not _get_ordered_fish_keys():
        _last_tts_error = "تمام اکانت‌های Fish Audio موقتاً در استراحت (Cooldown) هستند."
        raise RuntimeError(_last_tts_error)

    if latency is None:
        await ensure_tts_latency_loaded()
    lat = _resolve_latency(latency)
    has_cjk = bool(_CJK_CHAR_RE.search(clean))
    is_fa = _is_predominantly_persian(clean)
    chunks = _split_text_for_parallel_tts(clean)

    t0 = time.monotonic()
    try:
        results = await asyncio.gather(
            *[
                _synthesize_single_chunk(
                    chunk,
                    gender=gender,
                    voice_id=voice_id,
                    lat=lat,
                    has_cjk=has_cjk,
                    is_fa=is_fa,
                )
                for chunk in chunks
            ]
        )
    except Exception as exc:
        _last_tts_error = str(exc)[:220]
        raise RuntimeError(f"تولید ویس با Fish Audio ناموفق بود ({_last_tts_error})") from exc
    api_s = time.monotonic() - t0

    audio_parts = [r[0] for r in results]
    used_accs = sorted({r[1] for r in results})
    all_used_ref = all(r[2] for r in results)

    t1 = time.monotonic()
    ogg = await _concat_audio_chunks_to_ogg(audio_parts)
    conv_s = time.monotonic() - t1

    _last_tts_error = ""
    acc_label = f"#Acc{used_accs[0]}" if len(used_accs) == 1 else f"#Accs{','.join(map(str, used_accs))}"
    ref_tag = "" if all_used_ref else " | default-voice"
    chunk_tag = f" | {len(chunks)}chunks" if len(chunks) > 1 else " | direct-opus"
    timing = f"api:{api_s:.2f}s, ffmpeg:{conv_s:.2f}s"
    logger.info(
        "TTS موفق با Fish Audio %s (%s | %s%s%s | %s)",
        acc_label,
        FISH_AUDIO_MODEL,
        lat,
        ref_tag,
        chunk_tag,
        timing,
    )
    return ogg, f"Fish Audio {acc_label} ({FISH_AUDIO_MODEL} | {lat}{ref_tag}{chunk_tag} | {timing})"

# END_OF_AUDIO_FILE
