import asyncio
import base64
import io
import logging
import os
import httpx
from gradio_client import Client
from PIL import Image

from config import (
    BLAZE_IMAGE_MODEL,
    CF_IMG2IMG_MODEL,
    CF_TXT2IMG_MODEL,
    CLOUDFLARE_ACCOUNT_ID,
    CLOUDFLARE_API_TOKEN,
    GROQ_ROUTER_MODEL,
    HF_MUSIC_SPACE,
    HF_TOKEN,
    blaze_client,
    groq_client,
)

logger = logging.getLogger(__name__)


async def enhance_prompt_to_english(user_prompt: str, is_edit: bool = False) -> str:
    """ترجمه و ارتقای پرامپت فارسی به انگلیسی توسط Groq"""
    if not groq_client:
        return user_prompt

    sys_msg = (
        "Rewrite this image-editing instruction into a concise, precise English prompt for FLUX image editing. Return ONLY the English prompt."
        if is_edit
        else "Translate and expand this request into a rich, high-quality English prompt for FLUX image generation (lighting, style, composition). Return ONLY the English prompt."
    )

    try:
        resp = await asyncio.wait_for(
            groq_client.chat.completions.create(
                model=GROQ_ROUTER_MODEL,
                messages=[
                    {"role": "system", "content": sys_msg},
                    {"role": "user", "content": user_prompt},
                ],
                temperature=0.4,
            ),
            timeout=12.0,
        )
        enhanced = (resp.choices[0].message.content or "").strip().strip('"')
        return enhanced or user_prompt
    except Exception as exc:
        logger.warning("خطا در بهبود پرامپت (%s)؛ استفاده از متن اصلی.", exc)
        return user_prompt


def _parse_cf_image(resp: httpx.Response) -> bytes:
    """استخراج بایت‌های عکس از پاسخ Cloudflare"""
    ctype = resp.headers.get("content-type", "").lower()
    if ctype.startswith("image/"):
        return resp.content

    data = resp.json()
    b64_img = (data.get("result") or {}).get("image")
    if not b64_img:
        raise RuntimeError(f"پاسخ نامعتبر Cloudflare: {str(data)[:180]}")
    return base64.b64decode(b64_img)


def _prepare_png(raw_bytes: bytes, max_side: int = 1024) -> bytes:
    """آماده‌سازی تصویر به فرمت PNG با ابعاد بهینه"""
    img = Image.open(io.BytesIO(raw_bytes)).convert("RGB")
    img.thumbnail((max_side, max_side), Image.Resampling.LANCZOS)
    out = io.BytesIO()
    img.save(out, format="PNG")
    return out.getvalue()


async def generate_image(user_prompt: str) -> tuple[bytes, str, str]:
    """تولید عکس: مسیر اصلی Cloudflare FLUX.1-schnell، پشتیبان BlazeAPI"""
    en_prompt = await enhance_prompt_to_english(user_prompt, is_edit=False)
    errors: list[str] = []

    if CLOUDFLARE_ACCOUNT_ID and CLOUDFLARE_API_TOKEN:
        url = f"https://api.cloudflare.com/client/v4/accounts/{CLOUDFLARE_ACCOUNT_ID}/ai/run/{CF_TXT2IMG_MODEL}"
        headers = {"Authorization": f"Bearer {CLOUDFLARE_API_TOKEN}"}
        try:
            async with httpx.AsyncClient(timeout=60.0) as client:
                resp = await client.post(url, headers=headers, json={"prompt": en_prompt, "steps": 4})
                if resp.status_code >= 400:
                    raise RuntimeError(f"HTTP {resp.status_code}: {resp.text[:150]}")
                return _parse_cf_image(resp), en_prompt, "Cloudflare FLUX.1-schnell"
        except Exception as exc:
            errors.append(f"CF: {exc}")
            logger.warning("خطا در تولید عکس Cloudflare: %s", exc)

    if blaze_client:
        try:
            res = await blaze_client.images.generate(
                model=BLAZE_IMAGE_MODEL,
                prompt=en_prompt,
                size="1024x1024",
                response_format="b64_json",
            )
            item = res.data[0]
            if getattr(item, "b64_json", None):
                return base64.b64decode(item.b64_json), en_prompt, "BlazeAPI"
            if getattr(item, "url", None):
                async with httpx.AsyncClient(timeout=45.0) as client:
                    img_resp = await client.get(item.url)
                    img_resp.raise_for_status()
                    return img_resp.content, en_prompt, "BlazeAPI"
        except Exception as exc:
            errors.append(f"Blaze: {exc}")
            logger.error("خطا در پشتیبان BlazeAPI: %s", exc)

    detail = " | ".join(errors) if errors else "هیچ سرویس عکسی فعال نیست."
    raise RuntimeError(f"تولید تصویر ناموفق بود ({detail[:180]})")


async def edit_image(user_prompt: str, source_images: list[bytes]) -> tuple[bytes, str, str]:
    """ادیت عکس: مسیر اصلی Cloudflare FLUX.2-dev، پشتیبان BlazeAPI"""
    if not source_images:
        raise ValueError("تصویری برای ویرایش یافت نشد.")

    en_prompt = await enhance_prompt_to_english(user_prompt, is_edit=True)
    prepared_imgs = [await asyncio.to_thread(_prepare_png, raw) for raw in source_images[:4]]
    errors: list[str] = []

    if CLOUDFLARE_ACCOUNT_ID and CLOUDFLARE_API_TOKEN:
        url = f"https://api.cloudflare.com/client/v4/accounts/{CLOUDFLARE_ACCOUNT_ID}/ai/run/{CF_IMG2IMG_MODEL}"
        headers = {"Authorization": f"Bearer {CLOUDFLARE_API_TOKEN}"}
        files = [("prompt", (None, en_prompt))]
        for idx, png_bytes in enumerate(prepared_imgs):
            files.append((f"input_image_{idx}", (f"input_{idx}.png", png_bytes, "image/png")))

        try:
            async with httpx.AsyncClient(timeout=90.0) as client:
                resp = await client.post(url, headers=headers, files=files)
                if resp.status_code >= 400:
                    raise RuntimeError(f"HTTP {resp.status_code}: {resp.text[:150]}")
                return _parse_cf_image(resp), en_prompt, "Cloudflare FLUX.2-dev"
        except Exception as exc:
            errors.append(f"CF: {exc}")
            logger.warning("خطا در ادیت عکس Cloudflare: %s", exc)

    if blaze_client:
        try:
            buf = io.BytesIO(prepared_imgs[0])
            buf.name = "image.png"
            res = await blaze_client.images.edit(
                model=BLAZE_IMAGE_MODEL,
                image=buf,
                prompt=en_prompt,
                response_format="b64_json",
            )
            item = res.data[0]
            if getattr(item, "b64_json", None):
                return base64.b64decode(item.b64_json), en_prompt, "BlazeAPI"
            if getattr(item, "url", None):
                async with httpx.AsyncClient(timeout=45.0) as client:
                    img_resp = await client.get(item.url)
                    img_resp.raise_for_status()
                    return img_resp.content, en_prompt, "BlazeAPI"
        except Exception as exc:
            errors.append(f"Blaze: {exc}")
            logger.error("خطا در ادیت عکس BlazeAPI: %s", exc)

    detail = " | ".join(errors) if errors else "هیچ سرویس ادیت عکسی فعال نیست."
    raise RuntimeError(f"ویرایش تصویر ناموفق بود ({detail[:180]})")


def _sync_generate_music_hf(prompt_tags: str, lyrics: str, duration: float = 30.0) -> bytes:
    """اجرای کلاینت Gradio برای ACE-Step روی Hugging Face Space"""
    if not HF_TOKEN:
        raise RuntimeError("متغیر HF_TOKEN تنظیم نشده است.")

    client = Client(HF_MUSIC_SPACE, hf_token=HF_TOKEN)
    result = client.predict(
        audio_duration=duration,
        prompt=prompt_tags,
        lyrics=lyrics or "[instrumental]",
        infer_step=27,
        guidance_scale=15.0,
        scheduler_type="euler",
        cfg_type="apg",
        omega_scale=10.0,
        api_name="/__call__",
    )

    audio_path = result[0] if isinstance(result, (list, tuple)) else result
    if isinstance(audio_path, dict):
        audio_path = audio_path.get("path") or audio_path.get("url")

    if not audio_path or not os.path.exists(audio_path):
        raise RuntimeError("فایل صوتی از Hugging Face دریافت نشد.")

    try:
        with open(audio_path, "rb") as f:
            return f.read()
    finally:
        try:
            os.remove(audio_path)
        except OSError:
            pass


async def generate_music(user_prompt: str, style_tags: str = "", lyrics: str = "") -> tuple[bytes, str]:
    """تولید موزیک بدون مسدود کردن Event Loop"""
    if not style_tags:
        style_tags = await enhance_prompt_to_english(
            f"Create comma-separated English music genre, mood, tempo, and instrument tags for: {user_prompt}"
        )
    audio_bytes = await asyncio.wait_for(
        asyncio.to_thread(_sync_generate_music_hf, style_tags, lyrics, 30.0),
        timeout=180.0,
    )
    return audio_bytes, style_tags

# END_OF_MEDIA_FILE
