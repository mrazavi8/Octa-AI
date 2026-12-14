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
    """ترجمه و ارتقای دقیق و کنترل‌شده پرامپت فارسی به انگلیسی برای عکاسی محصول"""
    if not groq_client:
        return user_prompt

    lower_p = user_prompt.lower()
    subject_lock = ""

    # قفل کردن موضوع برای جلوگیری از انحراف مدل به سمت مناظر یا متن‌های عجیب
    if any(k in lower_p for k in ["کفش", "کتونی", "کتانی", "پاافزار", "shoe", "sneaker", "footwear"]):
        subject_lock = (
            "CRITICAL REQUIREMENT: This is a footwear/shoe product. The image MUST depict physical shoes, "
            "sneakers, or footwear as the prominent central subject in a professional commercial studio photography shot. "
            "DO NOT generate landscapes, scenery, text, mountains, or anything other than a pair of shoes/sneakers. "
            "Treat 'کفش شهپر' as 'Shahpar brand comfortable casual sneakers/shoes, Iranian footwear'."
        )
    elif any(k in lower_p for k in ["ماشین", "خودرو", "اتومبیل", "car", "vehicle"]):
        subject_lock = "CRITICAL REQUIREMENT: This is a car/vehicle. The image MUST prominently feature a real automobile/car. Do NOT generate landscapes without the vehicle."
    elif any(k in lower_p for k in ["لباس", "تیشرت", "پیراهن", "clothing", "shirt", "apparel"]):
        subject_lock = "CRITICAL REQUIREMENT: This is apparel/clothing. The image MUST prominently show clothing/attire."

    sys_msg = (
        "You are an expert prompt translator and prompt engineer for FLUX image generation.\n"
        "Translate the user's Persian request into a detailed, high-quality, photorealistic English prompt.\n\n"
        "STRICT INSTRUCTIONS:\n"
        "1. Strictly preserve the requested subject. Never hallucinate mountains, fantasy cities, or outdoor landscapes unless explicitly requested.\n"
        "2. For commercial products (like shoes, sneakers, objects), generate a clean, professional studio product photograph with realistic textures, materials, cinematic lighting, and sharp focus.\n"
        "3. NEVER add random written text, typography, labels, or watermarks.\n"
        f"{subject_lock}\n\n"
        "Return ONLY the English prompt. No conversation, no quotes."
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
        logger.warning("خطا در بهبود پرامپت: %s", exc)
        return user_prompt


def _parse_cf_image(resp: httpx.Response) -> bytes:
    ctype = resp.headers.get("content-type", "").lower()
    if ctype.startswith("image/"):
        return resp.content

    data = resp.json()
    b64_img = (data.get("result") or {}).get("image")
    if not b64_img:
        raise RuntimeError(f"پاسخ نامعتبر Cloudflare: {str(data)[:180]}")
    return base64.b64decode(b64_img)


def _prepare_png(raw_bytes: bytes, max_side: int = 1024) -> bytes:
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

    detail = " | ".join(errors) if errors else "سرویس‌های عکاسی غیرفعال هستند."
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

    detail = " | ".join(errors) if errors else "سرویس‌های ویر
