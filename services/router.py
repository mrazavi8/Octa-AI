import asyncio
import json
import logging
import re

from config import GROQ_ROUTER_MODEL, MAX_HISTORY, PROVIDERS, groq_client

logger = logging.getLogger(__name__)

IMG_NOUN_RE = re.compile(
    r"(عکس|عکسی|عکسش|عکسشو|عکساش|عکسهاش|عکسای|عکسشون|عکساشون|تصویر|تصویری|تصویرش|تصویرشو|تصاویر|پوستر|لوگو|نقاشی|طرح|کاور|بنر|والپیپر|آواتار|موکاپ|مکاپ|تصویرسازی|image|photo|picture|poster|logo)",
    re.IGNORECASE,
)
IMG_CREATE_VERB_RE = re.compile(
    r"(بساز|بکش|درست\s*کن|طراحی\s*کن|جنریت|تولید\s*کن|خلق\s*کن|ایجاد\s*کن|generate|create|draw|design)",
    re.IGNORECASE,
)
PROMPT_ASK_RE = re.compile(
    r"(پرامپت|prompt|چطور|چجوری|چگونه|آموزش|معرفی\s*سایت|روش\s*ساخت)",
    re.IGNORECASE,
)
EDIT_RE = re.compile(
    r"(ادیت|ویرایش|تغییر|عوض\s*کن|حذف\s*کن|پاک\s*کن|اضافه\s*کن|تبدیل\s*کن|واقعی\s*کن|باکیفیت\s*کن|روتوش|پس\s*زمینه|بک\s*گراند|رنگش|نورش|لباسش|realistic|edit|remove|replace|change)",
    re.IGNORECASE,
)
MUSIC_RE = re.compile(
    r"(موزیک|آهنگ|اهنگ|موسیقی|ملودی|ترانه|بیت\s*بساز|music|song)",
    re.IGNORECASE,
)
TTS_RE = re.compile(
    r"(ویسش\s*کن|برام\s*بخون|به\s*ویس|تبدیل\s*به\s*ویس|با\s*صدا(?:ی)?\s*بگو|پیام\s*صوتی\s*بساز|برام\s*ویس\s*کن)",
    re.IGNORECASE,
)
TTS_MALE_HINT_RE = re.compile(
    r"(?:(?:با\s*)?صدای|گوینده)\s*(?:مرد(?:انه|ونه)?|آقا|پسر(?:انه|ونه)?)"
    r"|\b(?:مردانه|مردونه|پسرانه|پسرونه|آقا|male)\b",
    re.IGNORECASE,
)

PRONOUN_REF_RE = re.compile(
    r"(عکسش|عکسشو|عکساش|عکسهاش|عکسشون|عکساشون|واقعیش|واقعیشو|تصویرش|تصویرشو|پوسترش|لوگوش|براش|ازش|روش|توش|باهاش|اینو|اونو|همین|همون|قبلی|بالایی|موردش|دربارش|مشابهش)",
    re.IGNORECASE,
)

MEDIA_HINT_RE = re.compile(
    r"(عکس|تصویر|تصاویر|پوستر|لوگو|نقاشی|طرح|کاور|بنر|والپیپر|آواتار|موکاپ|مکاپ|موزیک|آهنگ|اهنگ|موسیقی|ملودی|ویس|صدا|برام\s*بخون|ادیت|ویرایش|image|photo|picture|poster|logo|music|song|voice|audio|draw|generate)",
    re.IGNORECASE,
)

_VAGUE_FILLER_RE = re.compile(
    r"\b(?:عکس|عکسی|عکسش|عکسشو|عکساش|عکسهاش|عکسای|عکسشون|عکساشون|تصویر|تصویری|تصویرش|تصویرشو|تصاویر|پوستر|لوگو|"
    r"واقعی|واقعیش|واقعیشو|دیگه|بیشتر|جدید|جدیدتر|"
    r"بساز|بکش|طراحی|درست|تولید|جنریت|کن|بفرست|بفرس|بفرستی|میفرستی|میتونی|می\s*تونی|نشون|"
    r"برام|برایم|بهم|بده|یه|یک|ازش|براش|اینو|اونو|همین|همون|لطفا|لطفاً|رو|را|از|و|"
    r"send|photo|image|picture|pic|of|it|me|a|an|the|please|generate|create|make|show|real|more|other)\b",
    re.IGNORECASE,
)

_CAPTION_SEO_STRIP_RE = re.compile(
    r"\b(?:عکس\s*جدید|عکس\s*واقعی|عکس\s*پرتره|عکس\s*چهره|پرتره\s*چهره|پرتره|چهره|عکس|تصویر|تصاویر|"
    r"باکیفیت|جدید|واقعی|مراسم|نوحه|پوستر|perfume\s*bottle|bottle|photo|image|picture|portrait|hd|high\s*quality)\b",
    re.IGNORECASE,
)

ROUTER_PROMPT = """
تو مسیریاب دقیق (Intent Router) ربات تلگرام هستی. فقط یک JSON معتبر برگردان.

قوانین حیاتی برای تشخیص نیت (intent):
1. "search_image" (جستجو و دانلود عکس واقعی از گوگل):
   - هر زمان کاربر می‌خواهد عکس واقعی یک محصول موجود (عطر، گوشی، ماشین، کفش، لباس)، برند، مکان، شخص واقعی یا مدل‌های مشابه مورد بحث در چت را ببیند یا برایش بفرستی (مثل: «عکسشو بفرست»، «عکسای بیشتر بده»، «عکسای واقعیشو بفرس»، «عکسشون و بفرس»، «عکس مدلای مشابهش رو بفرست»).
   - قانون طلایی تعداد کوئری در "search_queries":
     * اگر موضوع فقط **یک شخص، یک محصول یا یک چیز واحد** است (حتی اگر کاربر بگوید «عکسای بیشتر بده» یا «چند تا عکس بفرست»)، حتماً در "search_queries" **فقط ۱ عبارت جستجو** بگذار! (موتور جستجو خودش به‌طور خودکار ۳ عکس متفاوت و صفحات بعدی را دانلود می‌کند؛ هرگز برای یک موضوع واحد چند کوئری تکراری نساز).
     * فقط زمانی ۲ تا ۴ عبارت در "search_queries" بگذار که کاربر عکسِ **چند مدل یا چند مورد کاملاً مجزا** را خواسته باشد (مثل «عکس مدلای مشابهش رو بفرست» یا «عکس این ۳ تا عطر رو بفرست»).
   - تنظیمات کلیدواژه در "search_queries":
     * برای برندها و محصولات بین‌المللی نام دقیق انگلیسی + نوع محصول بنویس (مثلاً ["Versace Bright Crystal perfume bottle"]).
     * برای اشخاص واقعی از عبارت مناسب عکس چهره استفاده کن تا پوستر متنی نیاید (مثلاً ["وحید شکری عکس پرتره"]).
   - فیلد "display_titles" (عنوان کوتاه و شیک برای نمایش در کپشن به کاربر):
     * هم‌تعداد با "search_queries" باشد.
     * بسیار مهم: در "display_titles" فقط **نام خالص، کوتاه و شیک شخص یا محصول** را بنویس (مثلاً ["وحید شکری"] یا ["Versace Bright Crystal"]). هرگز کلمات جستجویی مثل «عکس جدید»، «پرتره چهره»، «عکس واقعی»، «نوحه»، «هیئت» یا «perfume bottle» را در display_titles نیاور!
   - هرگز ضمیر مبهم مثل «عکسش» در search_queries نگذار؛ اگر حتی با خواندن recent_chat هم سوژه مشخص نبود، "chat" برگردان.
2. "generate_image":
   - فقط زمانی انتخاب کن که کاربر به‌صراحت می‌خواهد تصویر جدید، پوستر، لوگو، نقاشی یا طرح تخیلی با هوش مصنوعی بسازی یا طراحی کنی (has_image=false و با افعالی مثل بساز/بکش/طراحی کن).
3. "edit_image":
   - فقط وقتی has_image=true است و کاربر تغییر/ویرایش روی همان عکس پیوست‌شده می‌خواهد. اگر فقط سؤالی درباره عکس می‌پرسد باید "chat" باشد.
4. "tts":
   - کاربر می‌خواهد متنی را با صدا/ویس بخوانی.
5. "music":
   - فقط وقتی کاربر به‌صراحت درخواست ساخت/تولید موزیک جدید با هوش مصنوعی دارد (نه دانلود آهنگ خواننده‌های واقعی).
6. "chat":
   - گفت‌وگو، تحلیل عکس، نوشتن پرامپت، سؤال عمومی یا تخصصی و موارد مبهم.

قالب دقیق JSON:
{"intent":"chat|search_image|generate_image|edit_image|tts|music","payload":"توضیح کامل و تمیزشده","search_queries":["عبارت جستجو"],"display_titles":["نام کوتاه و تمیز برای کپشن"],"voice_gender":"female|male","music_style":"تگ انگلیسی سبک موزیک","lyrics":"متن ترانه یا [instrumental]"}
"""


def _normalize_fa(text: str) -> str:
    return (
        (text or "")
        .replace("ي", "ی")
        .replace("ى", "ی")
        .replace("ك", "ک")
        .replace("ۀ", "ه")
        .replace("ة", "ه")
        .replace("\u200c", " ")
        .strip()
    )


def _extract_json(raw: str) -> dict:
    """استخراج ایمن اولین آبجکت JSON معتبر (مقاوم در برابر متن اضافه یا چند جفت آکولاد در خروجی LLM)."""
    cleaned = re.sub(r"^```(?:json)?\s*|\s*```$", "", (raw or "").strip(), flags=re.DOTALL)
    decoder = json.JSONDecoder()
    for idx, ch in enumerate(cleaned):
        if ch != "{":
            continue
        try:
            obj, _ = decoder.raw_decode(cleaned, idx)
            if isinstance(obj, dict):
                return obj
        except json.JSONDecodeError:
            continue
    raise ValueError("No valid JSON object found in router output")


def _format_recent_history(recent_history: list[dict] | None) -> list[dict]:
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
    norm = _normalize_fa(payload)
    cleaned = _VAGUE_FILLER_RE.sub(" ", norm)
    cleaned = re.sub(r"[^\w\u0600-\u06FF]+", "", cleaned)
    return len(cleaned) < 2


def _clean_display_title(raw_title: str, fallback: str) -> str:
    """پاک‌سازی کلمات اضافی سئو و جستجو از عنوان کپشن برای نمایش حرفه‌ای"""
    candidate = _normalize_fa(raw_title or fallback or "")
    cleaned = _CAPTION_SEO_STRIP_RE.sub(" ", candidate)
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" -،,؛:|")
    if len(cleaned) >= 2:
        return cleaned[:60]
    return candidate[:60]


def _coerce_str(value, fallback: str = "") -> str:
    if value is None:
        return fallback
    if isinstance(value, list):
        joined = "\n".join(str(x).strip() for x in value if str(x).strip())
        return joined or fallback
    return str(value).strip() or fallback


async def route_intent(
    text: str,
    has_image: bool = False,
    recent_history: list[dict] | None = None,
) -> dict:
    clean = (text or "").strip()
    base = {
        "intent": "chat",
        "payload": clean,
        "search_queries": [],
        "display_titles": [],
        "voice_gender": "female",
        "music_style": "",
        "lyrics": "",
    }
    if not clean:
        return base

    norm_clean = _normalize_fa(clean)
    has_create_verb = bool(IMG_CREATE_VERB_RE.search(norm_clean))
    has_pronoun = bool(PRONOUN_REF_RE.search(norm_clean))
    is_prompt_ask = bool(PROMPT_ASK_RE.search(norm_clean))

    if TTS_RE.search(norm_clean) and not is_prompt_ask:
        base["intent"] = "tts"
        if TTS_MALE_HINT_RE.search(norm_clean):
            base["voice_gender"] = "male"
        return base

    if has_image and EDIT_RE.search(norm_clean) and not is_prompt_ask and not has_pronoun:
        base["intent"] = "edit_image"
        return base

    if (
        not has_image
        and IMG_NOUN_RE.search(norm_clean)
        and has_create_verb
        and not is_prompt_ask
        and not has_pronoun
        and not _is_vague_image_payload(norm_clean)
    ):
        base["intent"] = "generate_image"
        return base

    if MUSIC_RE.search(norm_clean) and has_create_verb and not is_prompt_ask and not has_pronoun:
        base["intent"] = "music"
        return base

    if not has_image and not MEDIA_HINT_RE.search(norm_clean):
        return base

    payload_obj = {
        "has_image": has_image,
        "recent_chat": _format_recent_history(recent_history),
        "user_message": clean,
    }
    user_payload = json.dumps(payload_obj, ensure_ascii=False)

    routers = []
    if groq_client:
        routers.append((groq_client, GROQ_ROUTER_MODEL, "Groq-Primary", 4.5))
        fallback_groq = (
            "openai/gpt-oss-20b"
            if GROQ_ROUTER_MODEL == "llama-3.3-70b-versatile"
            else "llama-3.3-70b-versatile"
        )
        routers.append((groq_client, fallback_groq, "Groq-Fallback", 5.5))
    for p in PROVIDERS:
        if p.get("client") and p.get("models") and p.get("name") != "Groq":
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
                    max_tokens=320,
                    timeout=t_out,
                ),
                timeout=t_out + 1.5,
            )
            if not resp.choices or not resp.choices[0].message:
                continue
            parsed = _extract_json(resp.choices[0].message.content or "{}")
            return _validate_route(parsed, has_image, clean)
        except Exception as exc:
            logger.warning("Router %s failed: %s", name, exc)

    return base


def _validate_route(data: dict, has_image: bool, original_text: str) -> dict:
    if not isinstance(data, dict):
        data = {}

    intent = str(data.get("intent") or "chat").strip().lower()
    if intent not in {"chat", "search_image", "generate_image", "edit_image", "tts", "music"}:
        intent = "chat"
    if intent == "edit_image" and not has_image:
        intent = "generate_image"

    payload = _coerce_str(data.get("payload"), fallback=original_text.strip())

    raw_queries = data.get("search_queries") or []
    if isinstance(raw_queries, str):
        raw_queries = [raw_queries]
    elif not isinstance(raw_queries, list):
        raw_queries = []

    raw_titles = data.get("display_titles") or []
    if isinstance(raw_titles, str):
        raw_titles = [raw_titles]
    elif not isinstance(raw_titles, list):
        raw_titles = []

    clean_queries: list[str] = []
    clean_titles: list[str] = []
    seen_title_keys: set[str] = set()
    seen_query_keys: set[str] = set()

    for idx, q in enumerate(raw_queries):
        qs = str(q).strip() if isinstance(q, str) else ""
        if not qs or _is_vague_image_payload(qs):
            continue
        q_key = _normalize_fa(qs).lower()
        if q_key in seen_query_keys:
            continue
        raw_t = str(raw_titles[idx]).strip() if idx < len(raw_titles) and isinstance(raw_titles[idx], str) else ""
        nice_t = _clean_display_title(raw_t, qs)
        t_key = _normalize_fa(nice_t).lower()
        if t_key and t_key in seen_title_keys:
            continue
        seen_query_keys.add(q_key)
        if t_key:
            seen_title_keys.add(t_key)
        clean_queries.append(qs)
        clean_titles.append(nice_t)
        if len(clean_queries) >= 4:
            break

    if intent == "search_image":
        if not clean_queries:
            if not _is_vague_image_payload(payload):
                clean_queries = [payload]
                clean_titles = [_clean_display_title(payload, payload)]
            else:
                intent = "chat"
                payload = original_text.strip()

    if intent == "generate_image" and _is_vague_image_payload(payload):
        intent = "chat"
        payload = original_text.strip()

    voice_gender = "male" if str(data.get("voice_gender") or "").strip().lower() == "male" else "female"

    return {
        "intent": intent,
        "payload": payload,
        "search_queries": clean_queries,
        "display_titles": clean_titles,
        "voice_gender": voice_gender,
        "music_style": _coerce_str(data.get("music_style")),
        "lyrics": _coerce_str(data.get("lyrics")),
    }

# END_OF_ROUTER_FILE
