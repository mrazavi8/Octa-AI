import asyncio
import base64
import io
import logging
import os
import httpx
from gradio_client import Client
from PIL import Image

from config import (
    BLAZE_IMAGE_MODEL, CF_IMG2IMG_MODEL, CF_TXT2IMG_MODEL,
    CLOUDFLARE_ACCOUNT_ID, CLOUDFLARE_API_TOKEN, GROQ_ROUTER_MODEL,
    HF_MUSIC_SPACE, HF_TOKEN, blaze_client, groq_client,
)

logger = logging.getLogger(__name__)


async def enhance_prompt_to_english(prompt: str, is_edit: bool = False) -> str:
    if not groq_client:
        return prompt
    lp = prompt.lower()
    lock = ""
    if any(k in lp for k in ("کفش", "کتونی", "کتانی", "shoe", "sneaker")):
        lock = "MUST depict physical shoes/sneakers in a clean commercial studio photo. NO landscapes, NO text. 'شهپر' is Shahpar footwear brand."
    elif any(k in lp for k in ("ماشین", "خودرو", "car")):
        lock = "MUST prominently depict a real car/vehicle. NO random text."
    elif any(k in lp for k in ("لباس", "تیشرت", "پیراهن", "shirt", "clothing")):
        lock = "MUST prominently depict clothing/apparel. NO random text."

    sys_msg = (
        "Rewrite this image-editing request into a concise English prompt for FLUX. Return ONLY the prompt."
        if is_edit else
        f"Translate this request into a photorealistic English FLUX prompt with studio lighting and sharp focus. Never add text or watermarks. {lock} Return ONLY the English prompt."
    )
    try:
        resp = await asyncio.wait_for(
            groq_client.chat.completions.create(
                model=GROQ_ROUTER_MODEL,
                messages=[{"role": "system", "content": sys_msg}, {"role": "user", "content": prompt}],
                temperature=0.3,
            ),
            timeout=12.0,
        )
        return (resp.choices[0].message.content or "").strip().strip('"') or prompt
    except Exception as exc:
        logger.warning("Prompt enhance failed: %s", exc)
        return prompt


def _parse_cf(resp: httpx.Response) -> bytes:
    if resp.headers.get("content-type", "").lower().startswith("image/"):
        return resp.content
    b64 = (resp.json().get("result") or {}).get("image")
    if not b64:
        raise RuntimeError(f"Bad CF response: {resp.text[:150]}")
    return base64.b64decode(b64)


def _to_png(raw: bytes, max_side: int = 1024) -> bytes:
    img = Image.open(io.BytesIO(raw)).convert("RGB")
    img.thumbnail((max_side, max_side), Image.Resampling.LANCZOS)
    out = io.BytesIO()
    img.save(out, format="PNG")
    return out.getvalue()


async def _extract_blaze_img(res) -> bytes:
    item = res.data[0]
    if getattr(item, "b64_json", None):
        return base64.b64decode(item.b64_json)
    if getattr(item, "url", None):
        async with httpx.AsyncClient(timeout=45.0) as c:
            r = await c.get(item.url)
            r.raise_for_status()
            return r.content
    raise RuntimeError("Empty BlazeAPI image")


async def generate_image(user_prompt: str) -> tuple[bytes, str, str]:
    en = await enhance_prompt_to_english(user_prompt, is_edit=False)
    errs: list[str] = []
    if CLOUDFLARE_ACCOUNT_ID and CLOUDFLARE_API_TOKEN:
        url = f"https://api.cloudflare.com/client/v4/accounts/{CLOUDFLARE_ACCOUNT_ID}/ai/run/{CF_TXT2IMG_MODEL}"
        hdrs = {"Authorization": f"Bearer {CLOUDFLARE_API_TOKEN}"}
        try:
            async with httpx.AsyncClient(timeout=60.0) as c:
                r = await c.post(url, headers=hdrs, json={"prompt": en, "steps": 4})
                if r.status_code >= 400:
                    raise RuntimeError(f"HTTP {r.status_code}: {r.text[:120]}")
                return _parse_cf(r), en, "Cloudflare FLUX.1-schnell"
        except Exception as e:
            errs.append(f"CF: {e}")
    if blaze_client:
        try:
            res = await blaze_client.images.generate(
                model=BLAZE_IMAGE_MODEL, prompt=en, size="1024x1024", response_format="b64_json"
            )
            return await _extract_blaze_img(res), en, "BlazeAPI"
        except Exception as e:
            errs.append(f"Blaze: {e}")
    raise RuntimeError(f"Image gen failed ({' | '.join(errs)[:160]})")


async def edit_image(user_prompt: str, source_images: list[bytes]) -> tuple[bytes, str, str]:
    if not source_images:
        raise ValueError("No image provided")
    en = await enhance_prompt_to_english(user_prompt, is_edit=True)
    pngs = [await asyncio.to_thread(_to_png, b) for b in source_images[:4]]
    errs: list[str] = []
    if CLOUDFLARE_ACCOUNT_ID and CLOUDFLARE_API_TOKEN:
        url = f"https://api.cloudflare.com/client/v4/accounts/{CLOUDFLARE_ACCOUNT_ID}/ai/run/{CF_IMG2IMG_MODEL}"
        hdrs = {"Authorization": f"Bearer {CLOUDFLARE_API_TOKEN}"}
        files = [("prompt", (None, en))] + [
            (f"input_image_{i}", (f"in_{i}.png", b, "image/png")) for i, b in enumerate(pngs)
        ]
        try:
            async with httpx.AsyncClient(timeout=90.0) as c:
                r = await c.post(url, headers=hdrs, files=files)
                if r.status_code >= 400:
                    raise RuntimeError(f"HTTP {r.status_code}: {r.text[:120]}")
                return _parse_cf(r), en, "Cloudflare FLUX.2-dev"
        except Exception as e:
            errs.append(f"CF: {e}")
    if blaze_client:
        try:
            buf = io.BytesIO(pngs[0])
            buf.name = "image.png"
            res = await blaze_client.images.edit(
                model=BLAZE_IMAGE_MODEL, image=buf, prompt=en, response_format="b64_json"
            )
            return await _extract_blaze_img(res), en, "BlazeAPI"
        except Exception as e:
            errs.append(f"Blaze: {e}")
    raise RuntimeError(f"Image edit failed ({' | '.join(errs)[:160]})")


def _sync_music_hf(tags: str, lyrics: str, duration: float = 30.0) -> bytes:
    if not HF_TOKEN:
        raise RuntimeError("HF_TOKEN is missing")
    try:
        client = Client(HF_MUSIC_SPACE, token=HF_TOKEN)
    except TypeError:
        client = Client(HF_MUSIC_SPACE, hf_token=HF_TOKEN)
    res = client.predict(
        audio_duration=duration, prompt=tags, lyrics=lyrics or "[instrumental]",
        infer_step=27, guidance_scale=15.0, scheduler_type="euler",
        cfg_type="apg", omega_scale=10.0, api_name="/__call__",
    )
    path = res[0] if isinstance(res, (list, tuple)) else res
    if isinstance(path, dict):
        path = path.get("path") or path.get("url")
    if not path or not os.path.exists(path):
        raise RuntimeError("No audio file returned from HuggingFace")
    try:
        with open(path, "rb") as f:
            return f.read()
    finally:
        try:
            os.remove(path)
        except OSError:
            pass


async def generate_music(user_prompt: str, style_tags: str = "", lyrics: str = "") -> tuple[bytes, str]:
    if not style_tags:
        style_tags = await enhance_prompt_to_english(
            f"Comma-separated English music genre, mood, tempo, instruments for: {user_prompt}"
        )
    audio = await asyncio.wait_for(
        asyncio.to_thread(_sync_music_hf, style_tags, lyrics, 30.0), timeout=180.0
    )
    return audio, style_tags

# END_OF_MEDIA_FILE
