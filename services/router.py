import asyncio
import json
import logging
import re
from config import GROQ_ROUTER_MODEL, MAX_HISTORY, PROVIDERS, groq_client

logger = logging.getLogger(__name__)

IMG_NOUN_RE = re.compile(
    r"(عکس|عکسی|عکسش|عکسشو|عکساش|عکسهاش|عکسشون|عکساشون|تصویر|تصویری|تصویرش|تصویرشو|تصاویر|پوستر|لوگو|نقاشی|طرح|کاور|بنر|والپیپر|آواتار|موکاپ|مکاپ|تصویرسازی|image|photo|picture|poster|logo)",
    re.IGNORECASE,
)
# افعال صریحِ خلق و طراحی با هوش مصنوعی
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
    r"(عکسش|عکسشو|عکساش|عکسهاش|عکسشون|عکساشون|تصویرش|تصویرشو|پوسترش|لوگوش|براش|ازش|روش|توش|باهاش|اینو|اونو|همین|همون|قبلی|بالایی|موردش|دربارش|مشابهش)",
    re.IGNORECASE,
)

MEDIA_HINT_RE = re.compile(
    r"(عکس|تصویر|تصاویر|پوستر|لوگو|نقاشی|طرح|کاور|بنر|والپیپر|آواتار|موکاپ|موزیک|آهنگ|موسیقی|ملودی|ویس|صدا|برام\s*بخون|ادیت|ویرایش|image|photo|picture|poster|logo|music|song|voice|audio|draw|generate)",
    re.IGNORECASE,
)

_VAGUE_FILLER_RE = re.compile(
    r"\b(?:عکس|عکسی|عکسش|عکسشو|عکساش|عکسهاش|عکسشون|عکساشون|تصویر|تصویری|تصویرش|تصویرشو|تصاویر|پوستر|لوگو|"
    r"بساز|بکش|طراحی|درست|تولید|جنریت|کن|بفرست|بفرس|بفرستی|میفرستی|میتونی|می[\s‌]*تونی|نشون|"
    r"برام|برایم|بهم|بده|یه|یک|ازش|براش|اینو|اونو|همین|همون|لطفا|لطفاً|رو|را|از|و|"
    r"send|photo|image|picture|pic|of|it|me|a|an|the|please|generate|create|make|show)\b",
    re.IGNORECASE,
)

ROUTER_PROMPT = """
تو مسیریاب دقیق (Intent Router) ربات تلگرام هستی. فقط یک JSON معتبر برگردان.

قوانین حیاتی برای تشخیص نیت (intent):
1. "search_image" (جستجو و دانلود عکس واقعی از گوگل):
   - هر زمان کاربر می‌خواهد عکس واقعی یک محصول موجود (مثل عطر، گوشی، ماشین، کفش، لباس)، برند، مکان، شخص واقعی یا مدل‌های مشابه مورد بحث در چت را ببیند یا برایش بفرستی (مثل: «عکسشو بفرست»، «عکسشون و بفرس»، «میتونی عکسشو بفرستی؟»، «عکس مدلای مشابهش رو بفرست»، «عکس آیفون ۱۶ پرو مکس بفرست»).
   - در آرایه "search_queries" بین ۱ تا ۴ عبارت جستجوی دقیق و تمیز برای گوگل بنویس (برای برندها و محصولات بین‌المللی حتماً نام دقیق انگلیسی + نوع محصول بنویس، مثلاً ["Versace Bright Crystal perfume bottle"]؛ برای موارد ایرانی و محلی به فارسی بنویس).
   - اگر کاربر از ضمیر («عکسشو»، «عکسشون»، «مدلای مشابهش») استفاده کرده، حتماً موضوع یا فهرست مدل‌ها را از recent_chat استخراج کن. اگر کاربر گفت «عکس مدلای مشابهش رو بفرست» و هنوز لیست مدل‌های مشابه در recent_chat نبود، خودت ۳ مدل واقعی و معروفِ مشابه همان محصول را در search_queries بنویس!
   - هرگز ضمیر مبهم مثل «عکسش» در search_queries نگذار؛ اگر حتی با خواندن recent_chat هم سوژه مشخص نبود، حتماً "chat" برگردان.
2. "generate_image" (خلق و طراحی تصویر جدید با هوش مصنوعی):
   - فقط زمانی انتخاب کن که کاربر به‌صراحت می‌خواهد تصویر جدید، پوستر، لوگو، نقاشی، کاراکتر یا طرح تخیلی با هوش مصنوعی بسازی یا طراحی کنی (has_image=false و با افعالی مثل بساز/بکش/طراحی کن).
   - در صورت وجود ضمیر، موضوع را از recent_chat تکمیل کن و در payload توصیف مستقل بنویس.
3. "edit_image":
   - فقط وقتی has_image=true است و کاربر تغییر/ویرایش روی همان عکس پیوست‌شده می‌خواهد. اگر فقط سؤالی درباره عکس می‌پرسد (مثل قیمت یا معرفی)، باید "chat" باشد.
4. "tts":
   - کاربر می‌خواهد متنی را با صدا/ویس بخوانی.
5. "music":
   - کاربر به‌صراحت درخواست ساخت موزیک یا آهنگ دارد.
6. "chat":
   - گفت‌وگو، تحلیل عکس، نوشتن پرامپت، سؤال عمومی یا تخصصی و موارد مبهم.

قالب دقیق JSON:
{"intent":"chat|search_image|generate_image|edit_image|tts|music","payload":"توضیح کامل و تمیزشده","search_queries":["عبارت جستجوی دقیق ۱"],"voice_gender":"female|male","music_style":"تگ انگلیسی سبک موزیک","lyrics":"متن ترانه یا [instrumental]"}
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
            compact.append({"role": role, "content": content.strip()[:300]})
    return compact


def _is_vague_image_payload(payload: str) -> bool:
    """جلوگیری قطعی از ارسال عبارت‌های بدون سوژه مشخص به جستجو یا تولید عکس"""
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
        "search_queries": [],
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

    # ۲. میانبر سریع Regex فقط برای درخواست‌های صریح و بدون ضمیر مبهم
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

    # ۳. مسیر فوق‌سریع برای چت معمولی بدون کلمات مدیا (تأخیر: ۰ میلی‌ثانیه)
    if not has_image and not MEDIA_HINT_RE.search(clean):
        return base

    # ۴. مسیریابی هوشمند همراه با کل تاریخچه فعال چت
    payload_obj = {
        "has_image": has_image,
        "recent_chat": _format_recent_history(recent_history),
        "user_message": clean,
    }
    user_payload = json.dumps(payload_obj, ensure_ascii=False)

    routers = []
    if groq_client:
        routers.append((groq_client, GROQ_ROUTER_MODEL, "Groq-Fast", 4.5))
        if GROQ_ROUTER_MODEL != "qwen/qwen3.8-27b":
            routers.append((groq_client, "qwen/qwen3.8-27b", "Groq-Qwen", 5.5))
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
    if intent not in {"chat", "search_image", "generate_image", "edit_image", "tts", "music"}:
        intent = "chat"
    if intent == "edit_image" and not has_image:
        intent = "generate_image"

    payload = (data.get("payload") or original_text).strip()

    raw_queries = data.get("search_queries") or []
    if isinstance(raw_queries, str):
        raw_queries = [raw_queries]
    clean_queries = [
        str(q).strip()
        for q in raw_queries
        if isinstance(q, str) and str(q).strip() and not _is_vague_image_payload(str(q).strip())
    ][:4]

    if intent == "search_image":
        if not clean_queries:
            if not _is_vague_image_payload(payload):
                clean_queries = [payload]
            else:
                intent = "chat"
                payload = original_text.strip()

    if intent == "generate_image" and _is_vague_image_payload(payload):
        intent = "chat"
        payload = original_text.strip()

    return {
        "intent": intent,
        "payload": payload,
        "search_queries": clean_queries,
        "voice_gender": "male" if data.get("voice_gender") == "male" else "female",
        "music_style": (data.get("music_style") or "").strip(),
        "lyrics": (data.get("lyrics") or "").strip(),
    }

# END_OF_ROUTER_FILE
