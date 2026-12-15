import asyncio
import json
import logging
import re
from config import GROQ_ROUTER_MODEL, PROVIDERS, groq_client

logger = logging.getLogger(__name__)

IMG_NOUN_RE = re.compile(
    r"(عکس|عکسی|تصویر|تصویری|پوستر|لوگو|نقاشی|طرح|کاور|بنر|والپیپر|آواتار|موکاپ|مکاپ|تصویرسازی|image|photo|picture|poster|logo)",
    re.IGNORECASE,
)
IMG_VERB_RE = re.compile(
    r"(بساز|بکش|درست\s*کن|طراحی\s*کن|جنریت|تولید\s*کن|خلق\s*کن|ایجاد\s*کن|بزن|بده|generate|create|draw|make|design)",
    re.IGNORECASE,
)
PROMPT_ASK_RE = re.compile(r"(پرامپت|prompt|چطور|چجوری|آموزش|معرفی\s*سایت)", re.IGNORECASE)
EDIT_RE = re.compile(
    r"(ادیت|ویرایش|تغییر|عوض\s*کن|حذف\s*کن|پاک\s*کن|اضافه\s*کن|تبدیل\s*کن|واقعی\s*کن|باکیفیت\s*کن|روتوش|پس[\s‌]*زمینه|بک[\s‌]*گراند|رنگش|نورش|لباسش|realistic|edit|remove|replace|change)",
    re.IGNORECASE,
)
MUSIC_RE = re.compile(r"(موزیک|آهنگ|موسیقی|ملودی|بیت\s*بساز|music|song)", re.IGNORECASE)
TTS_RE = re.compile(r"(ویسش\s*کن|برام\s*بخون|به\s*ویس|تبدیل\s*به\s*ویس|با\s*صدا\s*بگو|پیام\s*صوتی\s*بساز)", re.IGNORECASE)

ROUTER_PROMPT = """
تو مسیریاب دقیق (Intent Router) ربات تلگرام هستی. فقط یک JSON معتبر برگردان:
- "generate_image": کاربر می‌خواهد عکس/تصویر/پوستر/لوگو بسازی (has_image=false).
- "edit_image": کاربر عکس پیوست کرده (has_image=true) و تغییر روی آن می‌خواهد. اگر فقط سوال درباره عکس می‌پرسد باید "chat" باشد.
- "tts": کاربر می‌خواهد متنی را با صدا/ویس بخوانی.
- "music": کاربر درخواست ساخت موزیک یا آهنگ دارد.
- "chat": گفت‌وگو، تحلیل عکس، نوشتن پرامپت، سوال عمومی یا تخصصی.

قالب دقیق JSON:
{"intent":"chat|generate_image|edit_image|tts|music","payload":"متن تمیزشده","voice_gender":"female|male","music_style":"تگ انگلیسی سبک موزیک","lyrics":"متن ترانه یا [instrumental]"}
"""


def _extract_json(raw: str) -> dict:
    cleaned = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw.strip(), flags=re.DOTALL)
    m = re.search(r"\{.*\}", cleaned, flags=re.DOTALL)
    return json.loads(m.group(0) if m else cleaned)


async def route_intent(text: str, has_image: bool = False) -> dict:
    base = {
        "intent": "chat",
        "payload": text.strip(),
        "voice_gender": "female",
        "music_style": "",
        "lyrics": "",
    }
    clean = text.strip()
    if not clean:
        return base

    # ۱. تشخیص قطعی و فوری فارسی (بدون خطا روی جملات بلند و ویس‌ها)
    if TTS_RE.search(clean):
        base["intent"] = "tts"
        if any(w in clean for w in ("آقا", "مرد", "پسر")):
            base["voice_gender"] = "male"
        return base

    if has_image and EDIT_RE.search(clean) and not PROMPT_ASK_RE.search(clean):
        base["intent"] = "edit_image"
        return base

    if not has_image and IMG_NOUN_RE.search(clean) and IMG_VERB_RE.search(clean) and not PROMPT_ASK_RE.search(clean):
        base["intent"] = "generate_image"
        return base

    if MUSIC_RE.search(clean) and IMG_VERB_RE.search(clean) and not PROMPT_ASK_RE.search(clean):
        base["intent"] = "music"
        return base

    # ۲. مسیریابی هوشمند با LLM (اولویت Tooken / Gemini / Groq)
    user_payload = json.dumps({"has_image": has_image, "user_message": clean}, ensure_ascii=False)
    routers = [(p["client"], p["models"][0], p["name"]) for p in PROVIDERS if p["models"]]
    if groq_client and not any(r[2] == "Groq" for r in routers):
        routers.append((groq_client, GROQ_ROUTER_MODEL, "Groq"))

    for client, model, name in routers:
        try:
            resp = await asyncio.wait_for(
                client.chat.completions.create(
                    model=model,
                    messages=[
                        {"role": "system", "content": ROUTER_PROMPT},
                        {"role": "user", "content": user_payload},
                    ],
                    temperature=0.0,
                ),
                timeout=12.0,
            )
            parsed = _extract_json(resp.choices[0].message.content or "{}")
            return _validate_route(parsed, has_image, clean)
        except Exception as exc:
            logger.warning("Router %s failed: %s", name, exc)

    return base


def _validate_route(data: dict, has_image: bool, original_text: str) -> dict:
    intent = data.get("intent", "chat")
    if intent not in {"chat", "generate_image", "edit_image", "tts", "music"}:
        intent = "chat"
    if intent == "edit_image" and not has_image:
        intent = "generate_image"
    return {
        "intent": intent,
        "payload": (data.get("payload") or original_text).strip(),
        "voice_gender": "male" if data.get("voice_gender") == "male" else "female",
        "music_style": (data.get("music_style") or "").strip(),
        "lyrics": (data.get("lyrics") or "").strip(),
    }

# END_OF_ROUTER_FILE
