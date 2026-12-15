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
    HF_MUSIC_SPACE, HF_TOKEN, PROVIDERS, TOOKEN_IMAGE_MODEL,
    blaze_client, groq_client, tooken_client,
)

logger = logging.getLogger(__name__)


async def enhance_prompt_to_english(prompt: str, is_edit: bool = False) -> str:
    sys_msg = (
        "Translate and rewrite this image-editing instruction into a detailed, natural English prompt. "
        "If user asks to 'make it realistic', describe authentic real-world textures, natural lighting, real fur/skin/materials, 85mm DSLR photography, removing any statue or 3D-render look. "
        "Return ONLY the English prompt."
        if is_edit else
        "Translate this Persian/text request into a precise, photorealistic commercial English image prompt. "
        "Understand Persian accurately (e.g. 'کفش شهپر' = Shahpar brand Iranian casual/sport shoes). "
        "Describe subject, studio lighting, materials, and camera angle cleanly. Never add random text. Return ONLY the English prompt."
    )

    translators = [(p["client"], p["models"][0], p["name"]) for p in PROVIDERS if p["models"]]
    if groq_client and not any(t[2] == "Groq" for t in translators):
        translators.append((groq_client, GROQ_ROUTER_MODEL, "Groq"))

    for client, model, name in translators:
        try:
            resp = await asyncio.wait_for(
                client.chat.completions.create(
                    model=model,
                    messages=[
                        {"role": "system", "content": sys_msg},
                        {"role": "user", "content": prompt},
                    ],
                    temperature=0.3,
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


async def generate_image(user_prompt: str) -> tuple[bytes, str, str]:
    en = await enhance_prompt_to_english(user_prompt, is_edit=False)
    errs: list[str] = []

    if tooken_client and TOOKEN_IMAGE_MODEL:
        try:
            res = await tooken_client.images.generate(
                model=TOOKEN_IMAGE_MODEL, prompt=en, size="1024x1024"
            )
            return await _extract_openai_img(res), en, f"Tooken ({TOOKEN_IMAGE_MODEL})"
        except Exception as e:
            errs.append(f"Tooken: {str(e)[:110]}")

    if blaze_client:
        try:
            res = await blaze_client.images.generate(
                model=BLAZE_IMAGE_MODEL, prompt=en, size="1024x1024"
            )
            return await _extract_openai_img(res), en, "BlazeAPI"
        except Exception as e:
            errs.append(f"Blaze: {str(e)[:110]}")

    if CLOUDFLARE_ACCOUNT_ID and CLOUDFLARE_API_TOKEN:
        url = f"https://api.cloudflare.com/client/v4/accounts/{CLOUDFLARE_ACCOUNT_ID}/ai/run/{CF_TXT2IMG_MODEL}"
        try:
            async with httpx.AsyncClient(timeout=60.0) as c:
                r = await c.post(
                    url,
                    headers={"Authorization": f"Bearer {CLOUDFLARE_API_TOKEN}"},
                    json={"prompt": en, "steps": 6},
                )
                r.raise_for_status()
                return _parse_cf(r), en, "Cloudflare FLUX"
        except Exception as e:
            errs.append(f"CF: {str(e)[:110]}")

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
            res = await tooken_client.images.edit(
                model=TOOKEN_IMAGE_MODEL, image=buf, prompt=en
            )
            return await _extract_openai_img(res), en, f"Tooken ({TOOKEN_IMAGE_MODEL})"
        except Exception as e:
            errs.append(f"Tooken: {str(e)[:110]}")

    if blaze_client:
        try:
            buf = io.BytesIO(pngs[0])
            buf.name = "image.png"
            res = await blaze_client.images.edit(
                model=BLAZE_IMAGE_MODEL, image=buf, prompt=en
            )
            return await _extract_openai_img(res), en, "BlazeAPI"
        except Exception as e:
            errs.append(f"Blaze: {str(e)[:110]}")

    if CLOUDFLARE_ACCOUNT_ID and CLOUDFLARE_API_TOKEN:
        url = f"https://api.cloudflare.com/client/v4/accounts/{CLOUDFLARE_ACCOUNT_ID}/ai/run/{CF_IMG2IMG_MODEL}"
        files = [("prompt", (None, en))] + [
            (f"input_image_{i}", (f"in_{i}.png", b, "image/png")) for i, b in enumerate(pngs)
        ]
        try:
            async with httpx.AsyncClient(timeout=90.0) as c:
                r = await c.post(
                    url, headers={"Authorization": f"Bearer {CLOUDFLARE_API_TOKEN}"}, files=files
                )
                r.raise_for_status()
                return _parse_cf(r), en, "Cloudflare FLUX.2"
        except Exception as e:
            errs.append(f"CF: {str(e)[:110]}")

    raise RuntimeError(f"Image edit failed ({' | '.join(errs)[:170]})")


def _sync_music_gradio(tags: str, lyrics: str) -> bytes:
    spaces = [s for s in (HF_MUSIC_SPACE, "ACE-Music/Ace-Step-v1.5", "ACE-Music/ACE-Step") if s]
    last_err = None
    for sp in dict.fromkeys(spaces):
        for use_tok in ([True, False] if HF_TOKEN else [False]):
            try:
                if use_tok:
                    try:
                        client = Client(sp, token=HF_TOKEN)
                    except TypeError:
                        client = Client(sp, hf_token=HF_TOKEN)
                else:
                    client = Client(sp)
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
    raise RuntimeError(f"Gradio spaces unavailable: {last_err}")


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
        audio = await asyncio.wait_for(
            asyncio.to_thread(_sync_music_gradio, style_tags, lyrics), timeout=90.0
        )
        return audio, style_tags
    except Exception as exc:
        logger.warning("Gradio music failed (%s), switching to HF Inference...", exc)
        audio = await _hf_inference_music(style_tags)
        return audio, style_tags

# END_OF_MEDIA_FILE
