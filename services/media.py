import asyncio
import base64
import io
import logging

import httpx
from google import genai
from google.genai import types
from PIL import Image, ImageOps

from config import (
    BLAZE_IMAGE_MODEL,
    CF_IMG2IMG_MODEL,
    CF_TXT2IMG_MODEL,
    CLOUDFLARE_ACCOUNT_ID,
    CLOUDFLARE_API_TOKEN,
    GEMINI_API_KEY,
    GROQ_ROUTER_MODEL,
    PROVIDERS,
    TOOKEN_IMAGE_MODEL,
    blaze_client,
    clean_env,
    groq_client,
    tooken_client,
)

logger = logging.getLogger(__name__)
GEMINI_IMAGE_MODEL = clean_env("GEMINI_IMAGE_MODEL")
_genai = genai.Client(api_key=GEMINI_API_KEY) if GEMINI_API_KEY else None

MAX_REMOTE_IMAGE_BYTES = 20 * 1024 * 1024

_media_http: httpx.AsyncClient | None = None
_media_http_loop_id: int | None = None


def _get_media_http() -> httpx.AsyncClient:
    """کلاینت اشتراکی Keep-Alive برای دانلود و ارسال تصاویر بدون باز/بسته کردن مکرر کانکشن"""
    global _media_http, _media_http_loop_id
    loop_id = id(asyncio.get_running_loop())
    if _media_http is None or _media_http.is_closed or _media_http_loop_id != loop_id:
        _media_http = httpx.AsyncClient(
            timeout=httpx.Timeout(90.0, connect=10.0),
            follow_redirects=True,
            limits=httpx.Limits(max_keepalive_connections=10, max_connections=20),
        )
        _media_http_loop_id = loop_id
    return _media_http


async def close_media_http() -> None:
    global _media_http, _media_http_loop_id
    if _media_http and not _media_http.is_closed:
        try:
            await _media_http.aclose()
        except Exception:
            pass
    _media_http = None
    _media_http_loop_id = None
    if _genai is not None:
        aio_client = getattr(_genai, "aio", None)
        aclose_fn = getattr(aio_client, "aclose", None)
        if callable(aclose_fn):
            try:
                await aclose_fn()
            except Exception:
                pass


def _detect_dimensions(prompt: str) -> tuple[str, int, int]:
    """تشخیص خودکار نسبت تصویر (عمودی، افقی یا مربعی) از متن کاربر"""
    lp = (prompt or "").lower()
    if any(k in lp for k in ("عمودی", "استوری", "ریلز", "پوستر", "والپیپر گوشی", "9:16", "portrait", "vertical")):
        return "1024x1536", 896, 1344
    if any(k in lp for k in ("افقی", "بنر", "کاور یوتیوب", "والپیپر دسکتاپ", "16:9", "landscape", "wide")):
        return "1536x1024", 1344, 896
    return "1024x1024", 1024, 1024


async def enhance_prompt_to_english(prompt: str, is_edit: bool = False) -> str:
    sys_msg = (
        "Rewrite this image-editing instruction into a crisp, high-end photorealistic English prompt. "
        "Preserve subject identity while applying exact lighting, texture, and realism upgrades. Return ONLY the English prompt."
        if is_edit
        else (
            "Translate this Persian/text request into an award-winning, ultra-detailed commercial photography English prompt. "
            "Accurately translate Persian subjects (e.g. 'کفش در حال پرواز' = dynamic sneaker flying mid-air). "
            "Include lens, studio/cinematic lighting, realistic materials, and depth of field. No random text. Return ONLY the English prompt."
        )
    )
    # اولویت با مدل‌های سریع (Groq -> Gemini) تا هم تأخیر کم شود و هم سقف توکن توسط مدل‌های استدلالی مصرف نشود
    translators: list[tuple] = []
    if groq_client:
        translators.append((groq_client, GROQ_ROUTER_MODEL, "Groq"))
    for p in PROVIDERS:
        if p["models"] and p["name"] != "Groq" and "gemini" in p["name"].lower():
            translators.append((p["client"], p["models"][0], p["name"]))
    for p in PROVIDERS:
        if p["models"] and all(t[2] != p["name"] for t in translators):
            translators.append((p["client"], p["models"][0], p["name"]))

    for client, model, name in translators:
        try:
            resp = await asyncio.wait_for(
                client.chat.completions.create(
                    model=model,
                    messages=[{"role": "system", "content": sys_msg}, {"role": "user", "content": prompt}],
                    temperature=0.35,
                    max_tokens=450,
                ),
                timeout=15.0,
            )
            if resp.choices and resp.choices[0].message:
                out = (resp.choices[0].message.content or "").strip().strip('"')
                if out:
                    return out
        except Exception as exc:
            logger.warning("Translator %s failed: %s", name, exc)
    return prompt


def _to_png(raw: bytes, max_side: int = 1024) -> bytes:
    """تبدیل ایمن به PNG با اصلاح چرخش EXIF تصاویر موبایل"""
    with Image.open(io.BytesIO(raw)) as im:
        im = ImageOps.exif_transpose(im).convert("RGB")
        im.thumbnail((max_side, max_side), Image.Resampling.LANCZOS)
        out = io.BytesIO()
        im.save(out, format="PNG")
        return out.getvalue()


async def _extract_openai_img(res) -> bytes:
    items = getattr(res, "data", None) or []
    if not items:
        raise RuntimeError("Empty image response")
    item = items[0]
    b64_data = getattr(item, "b64_json", None)
    if b64_data:
        raw = base64.b64decode(b64_data)
        if len(raw) < 512:
            raise RuntimeError("Corrupted base64 image response")
        return raw

    img_url = getattr(item, "url", None)
    if img_url:
        async with _get_media_http().stream("GET", img_url, timeout=45.0) as r:
            r.raise_for_status()
            cl_raw = (r.headers.get("content-length") or "").strip()
            if cl_raw.isdigit() and int(cl_raw) > MAX_REMOTE_IMAGE_BYTES:
                raise RuntimeError("Generated image too large")
            buf = bytearray()
            async for chunk in r.aiter_bytes(chunk_size=65536):
                buf.extend(chunk)
                if len(buf) > MAX_REMOTE_IMAGE_BYTES:
                    raise RuntimeError("Generated image too large")
        if len(buf) < 512:
            raise RuntimeError("Empty downloaded image")
        return bytes(buf)

    raise RuntimeError("Empty image response")


def _parse_cf(resp: httpx.Response) -> bytes:
    if resp.headers.get("content-type", "").lower().startswith("image/"):
        if len(resp.content) < 512:
            raise RuntimeError("Empty CF image bytes")
        return resp.content
    try:
        payload = resp.json()
    except Exception as exc:
        raise RuntimeError(f"Non-JSON CF response: {resp.text[:120]}") from exc
    b64 = ((payload or {}).get("result") or {}).get("image") if isinstance(payload, dict) else None
    if not b64:
        raise RuntimeError(f"Bad CF response: {resp.text[:120]}")
    raw = base64.b64decode(b64)
    if len(raw) < 512:
        raise RuntimeError("Corrupted CF image payload")
    return raw


def _is_size_or_quality_param_error(exc: Exception) -> bool:
    low = str(exc).lower()
    if any(code in low for code in ("401", "402", "403", "429", "timeout", "timed out", "connection")):
        return False
    return any(w in low for w in ("size", "quality", "400", "invalid", "unsupported", "dimension"))


async def _gemini_nano_image(prompt: str, source_images: list[bytes] | None = None) -> bytes:
    contents: list = [prompt]
    for raw in (source_images or [])[:3]:
        contents.append(types.Part.from_bytes(data=raw, mime_type="image/png"))
    res = await asyncio.wait_for(
        _genai.aio.models.generate_content(
            model=GEMINI_IMAGE_MODEL,
            contents=contents,
            config=types.GenerateContentConfig(response_modalities=["IMAGE"]),
        ),
        timeout=75.0,
    )
    candidates = getattr(res, "candidates", None) or []
    for cand in candidates:
        content = getattr(cand, "content", None)
        parts = getattr(content, "parts", None) or []
        for part in parts:
            inline = getattr(part, "inline_data", None)
            data = getattr(inline, "data", None) if inline else None
            if isinstance(data, bytes) and len(data) >= 512:
                return data
            if isinstance(data, str) and data.strip():
                raw = base64.b64decode(data)
                if len(raw) >= 512:
                    return raw
    raise RuntimeError("No image returned from Gemini")


async def generate_image(user_prompt: str) -> tuple[bytes, str, str]:
    size_str, w, h = _detect_dimensions(user_prompt)
    en = await enhance_prompt_to_english(user_prompt, is_edit=False)
    errs: list[str] = []

    # ۱. Tooken Club (اولویت اول: gpt-image-2.5-sunburst و gpt-image-2.5 با کیفیت بالا)
    if tooken_client:
        for mdl in dict.fromkeys([TOOKEN_IMAGE_MODEL, "gpt-image-2.5-sunburst", "gpt-image-2.5"]):
            if not mdl:
                continue
            try:
                try:
                    res = await asyncio.wait_for(
                        tooken_client.images.generate(
                            model=mdl, prompt=en, size=size_str, quality="high", timeout=90.0
                        ),
                        timeout=95.0,
                    )
                except Exception as first_exc:
                    if not _is_size_or_quality_param_error(first_exc):
                        raise
                    res = await asyncio.wait_for(
                        tooken_client.images.generate(
                            model=mdl, prompt=en, size="1024x1024", timeout=90.0
                        ),
                        timeout=95.0,
                    )
                return await _extract_openai_img(res), en, f"Tooken ({mdl})"
            except Exception as e:
                errs.append(f"Tooken[{mdl}]: {str(e)[:80]}")

    # ۲. Google Gemini (در صورت تنظیم متغیر GEMINI_IMAGE_MODEL)
    if _genai and GEMINI_IMAGE_MODEL:
        try:
            return await _gemini_nano_image(en), en, f"Gemini ({GEMINI_IMAGE_MODEL})"
        except Exception as e:
            errs.append(f"GeminiImg: {str(e)[:80]}")

    # ۳. Cloudflare Workers AI ارتقایافته (Leonardo Lucid Origin / FLUX.2-dev)
    if CLOUDFLARE_ACCOUNT_ID and CLOUDFLARE_API_TOKEN:
        url = f"https://api.cloudflare.com/client/v4/accounts/{CLOUDFLARE_ACCOUNT_ID}/ai/run/{CF_TXT2IMG_MODEL}"
        hdrs = {"Authorization": f"Bearer {CLOUDFLARE_API_TOKEN}"}
        try:
            client = _get_media_http()
            if "flux-2" in CF_TXT2IMG_MODEL:
                r = await client.post(
                    url,
                    headers=hdrs,
                    files=[("prompt", (None, en)), ("width", (None, str(w))), ("height", (None, str(h)))],
                    timeout=75.0,
                )
            elif "lucid-origin" in CF_TXT2IMG_MODEL:
                r = await client.post(
                    url,
                    headers=hdrs,
                    json={"prompt": en, "width": w, "height": h, "num_steps": 24, "guidance": 4.5},
                    timeout=75.0,
                )
            else:
                r = await client.post(url, headers=hdrs, json={"prompt": en, "steps": 8}, timeout=75.0)
            r.raise_for_status()
            return _parse_cf(r), en, f"Cloudflare ({CF_TXT2IMG_MODEL.split('/')[-1]})"
        except Exception as e:
            errs.append(f"CF: {str(e)[:80]}")

    # ۴. پشتیبان نهایی: BlazeAPI
    if blaze_client:
        try:
            res = await asyncio.wait_for(
                blaze_client.images.generate(
                    model=BLAZE_IMAGE_MODEL, prompt=en, size="1024x1024", timeout=90.0
                ),
                timeout=95.0,
            )
            return await _extract_openai_img(res), en, "BlazeAPI"
        except Exception as e:
            errs.append(f"Blaze: {str(e)[:80]}")

    raise RuntimeError(f"Image gen failed ({' | '.join(errs)[:170]})")


async def _try_tooken_edit(en: str, png0: bytes, errs: list[str]) -> tuple[bytes, str, str] | None:
    if not (tooken_client and TOOKEN_IMAGE_MODEL):
        return None
    try:
        buf = io.BytesIO(png0)
        buf.name = "image.png"
        res = await asyncio.wait_for(
            tooken_client.images.edit(
                model=TOOKEN_IMAGE_MODEL, image=buf, prompt=en, timeout=90.0
            ),
            timeout=95.0,
        )
        return await _extract_openai_img(res), en, f"Tooken ({TOOKEN_IMAGE_MODEL})"
    except Exception as e:
        errs.append(f"Tooken: {str(e)[:80]}")
        return None


async def edit_image(user_prompt: str, source_images: list[bytes]) -> tuple[bytes, str, str]:
    if not source_images:
        raise ValueError("No image provided")
    en = await enhance_prompt_to_english(user_prompt, is_edit=True)
    pngs = [await asyncio.to_thread(_to_png, b) for b in source_images[:4]]
    is_multi_image = len(pngs) > 1
    errs: list[str] = []

    # در ویرایش تک‌تصویری، Tooken در اولویت اول است؛ در ترکیب چند تصویر ابتدا موتورهای چندتصویری (Gemini/FLUX.2) اجرا می‌شوند
    if not is_multi_image:
        hit = await _try_tooken_edit(en, pngs[0], errs)
        if hit:
            return hit

    if _genai and GEMINI_IMAGE_MODEL:
        try:
            return await _gemini_nano_image(en, pngs), en, f"Gemini ({GEMINI_IMAGE_MODEL})"
        except Exception as e:
            errs.append(f"GeminiEdit: {str(e)[:80]}")

    if CLOUDFLARE_ACCOUNT_ID and CLOUDFLARE_API_TOKEN:
        url = f"https://api.cloudflare.com/client/v4/accounts/{CLOUDFLARE_ACCOUNT_ID}/ai/run/{CF_IMG2IMG_MODEL}"
        files = [("prompt", (None, en))] + [
            (f"input_image_{i}", (f"in_{i}.png", b, "image/png")) for i, b in enumerate(pngs)
        ]
        try:
            r = await _get_media_http().post(
                url,
                headers={"Authorization": f"Bearer {CLOUDFLARE_API_TOKEN}"},
                files=files,
                timeout=90.0,
            )
            r.raise_for_status()
            return _parse_cf(r), en, "Cloudflare FLUX.2"
        except Exception as e:
            errs.append(f"CF: {str(e)[:80]}")

    if is_multi_image:
        hit = await _try_tooken_edit(en, pngs[0], errs)
        if hit:
            return hit

    if blaze_client:
        try:
            buf = io.BytesIO(pngs[0])
            buf.name = "image.png"
            res = await asyncio.wait_for(
                blaze_client.images.edit(
                    model=BLAZE_IMAGE_MODEL, image=buf, prompt=en, timeout=90.0
                ),
                timeout=95.0,
            )
            return await _extract_openai_img(res), en, "BlazeAPI"
        except Exception as e:
            errs.append(f"Blaze: {str(e)[:80]}")

    raise RuntimeError(f"Image edit failed ({' | '.join(errs)[:170]})")

# END_OF_MEDIA_FILE
