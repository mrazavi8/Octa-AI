import asyncio
import base64
import io
import logging
import os
import httpx
from google import genai
from google.genai import types
from gradio_client import Client
from PIL import Image

from config import (
    BLAZE_IMAGE_MODEL, CF_IMG2IMG_MODEL, CF_TXT2IMG_MODEL,
    CLOUDFLARE_ACCOUNT_ID, CLOUDFLARE_API_TOKEN, GEMINI_API_KEY,
    GROQ_ROUTER_MODEL, HF_MUSIC_SPACE, HF_TOKEN, PROVIDERS,
    TOOKEN_IMAGE_MODEL, blaze_client, groq_client, tooken_client,
)

logger = logging.getLogger(__name__)
GEMINI_IMAGE_MODEL = os.getenv("GEMINI_IMAGE_MODEL", "").strip()
_genai = genai.Client(api_key=GEMINI_API_KEY) if GEMINI_API_KEY else None


def _detect_dimensions(prompt: str) -> tuple[str, int, int]:
    """تشخیص خودکار نسبت تصویر (عمودی، افقی یا مربعی) از متن کاربر"""
    lp = prompt.lower()
    if any(k in lp for k in ("عمودی", "استوری", "ریلز", "پوستر", "والپیپر گوشی", "9:16", "portrait", "vertical")):
        return "1024x1536", 896, 1344
    if any(k in lp for k in ("افقی", "بنر", "کاور یوتیوب", "والپیپر دسکتاپ", "16:9", "landscape", "wide")):
        return "1536x1024", 1344, 896
    return "1024x1024", 1024, 1024


async def enhance_prompt_to_english(prompt: str, is_edit: bool = False) -> str:
    sys_msg = (
        "Rewrite this image-editing instruction into a crisp, high-end photorealistic English prompt. "
        "Preserve subject identity while applying exact lighting, texture, and realism upgrades. Return ONLY the English prompt."
        if is_edit else
        "Translate this Persian/text request into an award-winning, ultra-detailed commercial photography English prompt. "
        "Accurately translate Persian subjects (e.g. 'کفش در حال پرواز' = dynamic sneaker flying mid-air). "
        "Include lens, studio/cinematic lighting, realistic materials, and depth of field. No random text. Return ONLY the English prompt."
    )
    translators = [(p["client"], p["models"][0], p["name"]) for p in PROVIDERS if p["models"]]
    if groq_client and not any(t[2] == "Groq" for t in translators):
        translators.append((groq_client, GROQ_ROUTER_MODEL, "Groq"))

    for client, model, name in translators:
        try:
            resp = await asyncio.wait_for(
                client.chat.completions.create(
                    model=model,
                    messages=[{"role": "system", "content": sys_msg}, {"role": "user", "content": prompt}],
                    temperature=0.35,
                ),
                timeout=15.0,
            )
            out = (resp.choices[0].message.content or "").strip().strip('"')
            if out:
                return out
        except Exception as exc:
            logger.warning("Translator %s failed: %s", name, exc)
    return prompt


def _to_png(raw: bytes, max_side: int = 1024) -> bytes:
    img = Image.open(io.BytesIO(raw)).convert("RGB")
    img.thumbnail((max_side, max_side), Image.Resampling.LANCZOS)
    out = io.BytesIO()
    img.save(out, format="PNG")
    return out.getvalue()


async def _extract_openai_img(res) -> bytes:
    item = res.data[0]
    if getattr(item, "b64_json", None):
        return base64.b64decode(item.b64_json)
    if getattr(item, "url", None):
        async with httpx.AsyncClient(timeout=45.0) as c:
            r = await c.get(item.url)
            r.raise_for_status()
            return r.content
    raise RuntimeError("Empty image response")


def _parse_cf(resp: httpx.Response) -> bytes:
    if resp.headers.get("content-type", "").lower().startswith("image/"):
        return resp.content
    b64 = (resp.json().get("result") or {}).get("image")
    if not b64:
        raise RuntimeError(f"Bad CF response: {resp.text[:120]}")
    return base64.b64decode(b64)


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
    for part in res.candidates[0].content.parts:
        inline = getattr(part, "inline_data", None)
        if inline and inline.data:
            return inline.data
    raise RuntimeError("No image returned from Gemini Nano Banana")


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
                    res = await tooken_client.images.generate(
                        model=mdl, prompt=en, size=size_str, quality="high", timeout=90.0
                    )
                except Exception:
                    res = await tooken_client.images.generate(
                        model=mdl, prompt=en, size="1024x1024", timeout=90.0
                    )
                return await _extract_openai_img(res), en, f"Tooken ({mdl})"
            except Exception as e:
                errs.append(f"Tooken[{mdl}]: {str(e)[:80]}")

    # ۲. Google Gemini Nano Banana 3 (در صورت تنظیم متغیر GEMINI_IMAGE_MODEL)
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
            async with httpx.AsyncClient(timeout=75.0) as c:
                if "flux-2" in CF_TXT2IMG_MODEL:
                    r = await c.post(url, headers=hdrs, files=[("prompt", (None, en)), ("width", (None, str(w))), ("height", (None, str(h)))])
                elif "lucid-origin" in CF_TXT2IMG_MODEL:
                    r = await c.post(url, headers=hdrs, json={"prompt": en, "width": w, "height": h, "num_steps": 24, "guidance": 4.5})
                else:
                    r = await c.post(url, headers=hdrs, json={"prompt": en, "steps": 8})
                r.raise_for_status()
                return _parse_cf(r), en, f"Cloudflare ({CF_TXT2IMG_MODEL.split('/')[-1]})"
        except Exception as e:
            errs.append(f"CF: {str(e)[:80]}")

    # ۴. پشتیبان نهایی: BlazeAPI
    if blaze_client:
        try:
            res = await blaze_client.images.generate(model=BLAZE_IMAGE_MODEL, prompt=en, size="1024x1024")
            return await _extract_openai_img(res), en, "BlazeAPI"
        except Exception as e:
            errs.append(f"Blaze: {str(e)[:80]}")

    raise RuntimeError(f"Image gen failed ({' | '.join(errs)[:170]})")


async def edit_image(user_prompt: str, source_images: list[bytes]) -> tuple[bytes, str, str]:
    if not source_images:
        raise ValueError("No image provided")
    en = await enhance_prompt_to_english(user_prompt, is_edit=True)
    pngs = [await asyncio.to_thread(_to_png, b) for b in source_images[:4]]
    errs: list[str] = []

    if tooken_client and TOOKEN_IMAGE_MODEL:
        try:
            buf = io.BytesIO(pngs[0])
            buf.name = "image.png"
            res = await tooken_client.images.edit(model=TOOKEN_IMAGE_MODEL, image=buf, prompt=en, timeout=90.0)
            return await _extract_openai_img(res), en, f"Tooken ({TOOKEN_IMAGE_MODEL})"
        except Exception as e:
            errs.append(f"Tooken: {str(e)[:80]}")

    if _genai and GEMINI_IMAGE_MODEL:
        try:
            return await _gemini_nano_image(en, pngs), en, f"Gemini ({GEMINI_IMAGE_MODEL})"
        except Exception as e:
            errs.append(f"GeminiEdit: {str(e)[:80]}")

    if CLOUDFLARE_ACCOUNT_ID and CLOUDFLARE_API_TOKEN:
        url = f"https://api.cloudflare.com/client/v4/accounts/{CLOUDFLARE_ACCOUNT_ID}/ai/run/{CF_IMG2IMG_MODEL}"
        files = [("prompt", (None, en))] + [(f"input_image_{i}", (f"in_{i}.png", b, "image/png")) for i, b in enumerate(pngs)]
        try:
            async with httpx.AsyncClient(timeout=90.0) as c:
                r = await c.post(url, headers={"Authorization": f"Bearer {CLOUDFLARE_API_TOKEN}"}, files=files)
                r.raise_for_status()
                return _parse_cf(r), en, "Cloudflare FLUX.2"
        except Exception as e:
            errs.append(f"CF: {str(e)[:80]}")

    if blaze_client:
        try:
            buf = io.BytesIO(pngs[0])
            buf.name = "image.png"
            res = await blaze_client.images.edit(model=BLAZE_IMAGE_MODEL, image=buf, prompt=en)
            return await _extract_openai_img(res), en, "BlazeAPI"
        except Exception as e:
            errs.append(f"Blaze: {str(e)[:80]}")

    raise RuntimeError(f"Image edit failed ({' | '.join(errs)[:170]})")


def _sync_music_gradio(tags: str, lyrics: str) -> bytes:
    spaces = [s for s in (HF_MUSIC_SPACE, "ACE-Music/Ace-Step-v1.5", "ACE-Music/ACE-Step") if s]
    last_err = None
    for sp in dict.fromkeys(spaces):
        for use_tok in ([True, False] if HF_TOKEN else [False]):
            try:
                client = Client(sp, token=HF_TOKEN) if use_tok else Client(sp)
                res = client.predict(
                    audio_duration=30.0, prompt=tags, lyrics=lyrics or "[instrumental]",
                    infer_step=27, guidance_scale=15.0, scheduler_type="euler",
                    cfg_type="apg", omega_scale=10.0, api_name="/__call__",
                )
                path = res[0] if isinstance(res, (list, tuple)) else res
                if isinstance(path, dict):
                    path = path.get("path") or path.get("url")
                if path and os.path.exists(path):
                    try:
                        with open(path, "rb") as f:
                            return f.read()
                    finally:
                        try:
                            os.remove(path)
                        except OSError:
                            pass
            except Exception as e:
                last_err = e
    raise RuntimeError(f"Gradio unavailable: {last_err}")


async def _hf_inference_music(tags: str) -> bytes:
    if not HF_TOKEN:
        raise RuntimeError("HF_TOKEN missing")
    headers = {"Authorization": f"Bearer {HF_TOKEN}"}
    for model in ("facebook/musicgen-small", "facebook/musicgen-medium"):
        url = f"https://router.huggingface.co/hf-inference/models/{model}"
        try:
            async with httpx.AsyncClient(timeout=120.0) as c:
                r = await c.post(url, headers=headers, json={"inputs": tags})
                if r.status_code == 200 and len(r.content) > 1000:
                    return r.content
        except Exception as e:
            logger.warning("HF Inference %s failed: %s", model, e)
    raise RuntimeError("HF Inference music failed")


async def generate_music(user_prompt: str, style_tags: str = "", lyrics: str = "") -> tuple[bytes, str]:
    if not style_tags:
        style_tags = await enhance_prompt_to_english(
            f"Comma-separated English music genre, mood, tempo, instruments for: {user_prompt}"
        )
    try:
        audio = await asyncio.wait_for(asyncio.to_thread(_sync_music_gradio, style_tags, lyrics), timeout=90.0)
        return audio, style_tags
    except Exception as exc:
        logger.warning("Gradio music failed (%s), switching to HF Inference...", exc)
        return await _hf_inference_music(style_tags), style_tags

# END_OF_MEDIA_FILE
