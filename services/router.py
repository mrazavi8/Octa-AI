import asyncio
import json
import logging
import re
from config import GROQ_ROUTER_MODEL, MAX_HISTORY, PROVIDERS, groq_client

logger = logging.getLogger(__name__)

IMG_NOUN_RE = re.compile(
    r"(عکس|عکسی|عکسش|عکسشو|عکساش|عکسهاش|تصویر|تصویری|تصویرش|تصویرشو|پوستر|لوگو|نقاشی|طرح|کاور|بنر|والپیپر|آواتار|موکاپ|مکاپ|تصویرسازی|image|photo|picture|poster|logo)",
    re.IGNORECASE,
)
# فقط افعال صریحِ خلق و طراحی (حذف افعال مبهم مثل «بده» و «بزن» برای جلوگیری از تولید عکس تصادفی)
IMG_CREATE_VERB_RE = re.compile(
    r"(بساز|بکش|درست\s*کن|طراحی\s*کن|جنریت|تولید\s*کن|خلق\s*کن|ایجاد\s*کن|generate|create|draw|design)",
    re.IGNORECASE,
)
PROMPT_ASK_RE = re.compile(r"(پرامپت|prompt|چطور|چجوری|آموزش|معرفی\s*سایت)", re.IGNORECASE)
EDIT_RE = re.compile(
    r"(ادیت|ویرایش|تغییر|عوض\s*کن|حذف\s*کن|پاک\s*کن|اضافه\s*کن|تبدیل\s*کن|واقعی\s*کن|باکیفیت\s*کن|روتوش|پس[\s‌]*زمینه|بک[\s‌]*گراند|رنگش|نورش|لباسش|realistic|edit|remove|replace|change)",
    re.IGNORECASE,
)
MUSIC_RE = re.compile(r"(موزیک|آهنگ|موسیقی|ملودی|بیت\s*بساز|music|song)", re.IGNORECASE)
TTS_RE = re.compile(r"(ویسش\s*کن|برام\s*بخون|به\s*ویس|تبدیل\s*به\s*ویس|با\s*صدا\s*بگو|پیام\s*صوتی\s*بساز)", re.IGNORECASE)

# ضمایر اشاره‌ای که بدون خواندن تاریخچه چت نباید میانبر Regex بخورند
PRONOUN_REF_RE = re.compile(
    r"(عکسش|عکسشو|عکساش|عکسهاش|تصویرش|تصویرشو|پوسترش|لوگوش|براش|ازش|روش|توش|باهاش|اینو|اونو|همین|همون|قبلی|بالایی|موردش|دربارش)",
    re.IGNORECASE,
)

# تشخیص درخواست ارسال عکس واقعی از اینترنت/لینک (نباید عکس تخیلی ساخته شود)
IMG_PRONOUN_RE = re.compile(r"(عکسش|عکسشو|عکساش|عکسهاش|عکس[\s‌]*هاش|تصویرش|تصویرشو)", re.IGNORECASE)
FETCH_VERB_RE = re.compile(r"(بفرست|می[\s‌]*فرست|نشون\s*بده|نشان\s*بده|بده|داری\b|پیدا\s*کن)", re.IGNORECASE)
LINK_OR_REAL_RE = re.compile(r"(لینک|سایت|گوگل|اینترنت|واقعی|اصلی|اورجینال|از\s*همون)", re.IGNORECASE)

MEDIA_HINT_RE = re.compile(
    r"(عکس|تصویر|پوستر|لوگو|نقاشی|طرح|کاور|بنر|والپیپر|آواتار|موکاپ|موزیک|آهنگ|موسیقی|ملودی|ویس|صدا|برام\s*بخون|ادیت|ویرایش|image|photo|picture|poster|logo|music|song|voice|audio|draw|generate)",
    re.IGNORECASE,
)

_VAGUE_FILLER_RE = re.compile(
    r"\b(?:عکس|عکسی|عکسش|عکسشو|عکساش|عکسهاش|تصویر|تصویری|تصویرش|تصویرشو|پوستر|لوگو|"
    r"بساز|بکش|طراحی|درست|تولید|جنریت|کن|بفرست|بفرستی|میفرستی|میتونی|می[\s‌]*تونی|"
    r"برام|برایم|بهم|بده|یه|یک|ازش|براش|اینو|اونو|همین|همون|لطفا|لطفاً|رو|را|از|"
    r"send|photo|image|picture|pic|of|it|me|a|an|the|please|generate|create|make)\b",
    re.IGNORECASE,
)

ROUTER_PROMPT = """
تو مسیریاب دقیق (Intent Router) ربات تلگرام هستی. فقط یک JSON معتبر برگردان.

قوانین حیاتی برای تشخیص نیت (intent):
1. "chat" (اولویت پیش‌فرض در موارد مبهم):
   - گفت‌وگو، تحلیل عکس، نوشتن پرامپت، سؤال عمومی یا تخصصی.
   - بسیار مهم: اگر کاربر می‌خواهد «عکس واقعی یک محصول موجود (مثل عطر، گوشی، ماشین)، شخص واقعی، مکان یا عکس موجود در یک لینک/سایت» را برایش بفرستی یا نشان دهی (مثل: «عکسشو میفرستی»، «میتونی عکسشو بفرستی؟»، «از همون لینک عکسارو بفرست»، «عکس ورساچه بفرست») و به‌صراحت نخواسته با هوش مصنوعی تصویر جدیدی خلق/طراحی کنی، حتماً باید "chat" برگردانی!
2. "generate_image":
   - فقط زمانی انتخاب کن که کاربر به‌صراحت می‌خواهد تصویر، پوستر، لوگو، نقاشی یا طرح جدیدی با هوش مصنوعی بسازی یا طراحی کنی (has_image=false).
   - الزام مهم: اگر کاربر در پیامش از ضمیر اشاره («براش»، «ازش»، «همین»، «عکسشو») استفاده کرده، حتماً با کمک recent_chat موضوع دقیق را پیدا کن و در payload یک توصیف کامل و مستقل بنویس (هرگز ضمیر مبهم در payload نگذار).
   - اگر حتی با دیدن recent_chat هم سوژه تصویر مشخص و واضح نبود، حتماً "chat" برگردان.
3. "edit_image":
   - فقط وقتی has_image=true است و کاربر تغییر/ویرایش روی همان عکس پیوست‌شده می‌خواهد. اگر فقط سؤالی درباره عکس می‌پرسد باید "chat" باشد.
4. "tts":
   - کاربر می‌خواهد متنی را با صدا/ویس بخوانی.
5. "music":
   - کاربر به‌صراحت درخواست ساخت موزیک یا آهنگ دارد (در صورت وجود ضمیر، موضوع را از recent_chat تکمیل کن).

قالب دقیق JSON:
{"intent":"chat|generate_image|edit_image|tts|music","payload":"توضیح کامل و تمیزشده بدون ضمیر مبهم","voice_gender":"female|male","music_style":"تگ انگلیسی سبک موزیک","lyrics":"متن ترانه یا [instrumental]"}
"""


def _extract_json(raw: str) -> dict:
    cleaned = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw.strip(), flags=re.DOTALL)
    m = re.search(r"\{.*\}", cleaned, flags=re.DOTALL)
    return json.loads(m.group(0) if m else cleaned)


def _format_recent_history(recent_history: list[dict] | None) -> list[dict]:
    """خلاصه‌سازی تاریخچه فعال مطابق MAX_HISTORY برای درک دقیق ضمایر وسط چت"""
    if not recent_history:
        return []
    compact = []
    for item in recent_history[-MAX_HISTORY:]:
        role = item.get("role", "")
        content = item.get("content", "")
        if role in ("user", "assistant") and isinstance(content, str) and content.strip():
            compact.append({"role": role, "content": content.strip()[:260]})
    return compact


def _is_vague_image_payload(payload: str) -> bool:
    """جلوگیری قطعی از ارسال پرامپت‌های بدون سوژه مثل «عکسشو میفرستی» به موتور ساخت عکس"""
    norm = payload.replace("ي", "ی").replace("ك", "ک").replace("\u200c", " ")
    cleaned = _VAGUE_FILLER_RE.sub(" ", norm)
    cleaned = re.sub(r"[^\w\u0600-\u06FF]+", "", cleaned)
    return len(cleaned) < 2


async def route_intent(
    text: str,
    has_image: bool = False,
    recent_history: list[dict] | None = None,
) -> dict:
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

    has_create_verb = bool(IMG_CREATE_VERB_RE.search(clean))
    has_pronoun = bool(PRONOUN_REF_RE.search(clean))

    # ۱. تشخیص فوری ویس فارسی (TTS)
    if TTS_RE.search(clean):
        base["intent"] = "tts"
        if any(w in clean for w in ("آقا", "مرد", "پسر")):
            base["voice_gender"] = "male"
        return base

    # ۲. محافظ قطعی در برابر تولید عکس بی‌ربط وقتی کاربر دنبال «ارسال عکس واقعی / عکس از لینک» است
    if not has_image and not has_create_verb and IMG_NOUN_RE.search(clean):
        if LINK_OR_REAL_RE.search(clean) or (IMG_PRONOUN_RE.search(clean) and FETCH_VERB_RE.search(clean)):
            return base

    # ۳. میانبر سریع Regex فقط برای درخواست‌های صریح و بدون ضمیر مبهم
    if has_image and EDIT_RE.search(clean) and not PROMPT_ASK_RE.search(clean) and not has_pronoun:
        base["intent"] = "edit_image"
        return base

    if (
        not has_image
        and IMG_NOUN_RE.search(clean)
        and has_create_verb
        and not PROMPT_ASK_RE.search(clean)
        and not has_pronoun
        and not _is_vague_image_payload(clean)
    ):
        base["intent"] = "generate_image"
        return base

    if MUSIC_RE.search(clean) and has_create_verb and not PROMPT_ASK_RE.search(clean) and not has_pronoun:
        base["intent"] = "music"
        return base

    # ۴. مسیر فوق‌سریع برای چت معمولی بدون کلمات مدیا (تأخیر: ۰ میلی‌ثانیه)
    if not has_image and not MEDIA_HINT_RE.search(clean):
        return base

    # ۵. مسیریابی هوشمند همراه با کل تاریخچه فعال چت
    payload_obj = {
        "has_image": has_image,
        "recent_chat": _format_recent_history(recent_history),
        "user_message": clean,
    }
    user_payload = json.dumps(payload_obj, ensure_ascii=False)

    routers = []
    if groq_client:
        routers.append((groq_client, GROQ_ROUTER_MODEL, "Groq-Fast", 4.0))
        if GROQ_ROUTER_MODEL != "qwen/qwen3.8-27b":
            routers.append((groq_client, "qwen/qwen3.8-27b", "Groq-Qwen", 5.0))
    for p in PROVIDERS:
        if p["models"] and p["name"] != "Groq":
            routers.append((p["client"], p["models"][0], p["name"], 8.0))

    for client, model, name, t_out in routers:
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
                timeout=t_out,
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

    payload = (data.get("payload") or original_text).strip()

    # سپر نهایی: اگر همچنان پرامپت ساخت عکس بدون سوژه مشخص بود، به چت برگردان
    if intent == "generate_image" and _is_vague_image_payload(payload):
        intent = "chat"
        payload = original_text.strip()

    return {
        "intent": intent,
        "payload": payload,
        "voice_gender": "male" if data.get("voice_gender") == "male" else "female",
        "music_style": (data.get("music_style") or "").strip(),
        "lyrics": (data.get("lyrics") or "").strip(),
    }

# END_OF_ROUTER_FILE
