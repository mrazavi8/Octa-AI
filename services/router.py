import asyncio
import json
import logging
from config import GEMINI_API_KEY, GROQ_ROUTER_MODEL, PROVIDERS, groq_client

logger = logging.getLogger(__name__)

ROUTER_SYSTEM_PROMPT = """
تو یک مسیریاب هوشمند (Intent Router) دقیق برای یک ربات تلگرام هستی.
بر اساس پیام کاربر و وضعیت پیوست بودن تصویر (has_image)، دقیقاً یکی از ۵ نیت زیر را انتخاب کن و فقط و فقط یک آبجکت JSON برگردان:

1. "generate_image": کاربر می‌خواهد عکس، تصویر، نقاشی، پوستر، لوگو، طرح یا منظره جدیدی بکشد/بسازد/طراحی کند (وقتی تصویر پیوست‌شده وجود ندارد).
   مثال‌ها: "یه کفش خیالی طراحی کن"، "عکس یه گربه بکش"، "طراحی لوگو استودیو اکتا"، "یه نقاشی فانتزی برام بساز"، "طرح یک پوستر کفش".
2. "edit_image": کاربر عکسی فرستاده یا ریپلای کرده و می‌خواهد روی آن تغییری اعمال کند (has_image=true).
   مثال‌ها: "پس‌زمینه اینو حذف کن"، "لباسشو قرمز کن"، "این عکسم رو ادیت کن".
3. "tts": کاربر می‌خواهد متنی با صدا/ویس خوانده شود یا پیام صوتی تولید شود.
   مثال‌ها: "این متنو برام بخون"، "ویسش کن"، "با صدای خانم بگو"، "پیام صوتی بده".
4. "music": کاربر می‌خواهد آهنگ، موزیک، ملودی یا موسیقی ساخته شود.
   مثال‌ها: "یه موزیک ملایم تولید کن"، "یه آهنگ لوفای بساز"، "برام موسیقی بساز".
5. "chat": هر نوع گفت‌وگو، سوال، تحلیل عکس، ترجمه، کدنویسی یا پاسخ متنی عادی.

قالب خروجی دقیق:
{
  "intent": "chat" | "generate_image" | "edit_image" | "tts" | "music",
  "payload": "متن خالص درخواست کاربر (توصیف تصویر، متن ویس یا سبک موزیک)",
  "voice_gender": "female" | "male",
  "music_style": "سبک موسیقی به انگلیسی",
  "lyrics": "متن ترانه در صورت وجود"
}
"""


async def route_intent(text: str, has_image: bool = False) -> dict:
    default_result = {
        "intent": "chat",
        "payload": text,
        "voice_gender": "female",
        "music_style": "",
        "lyrics": "",
    }

    clean_text = text.strip()
    if not clean_text:
        return default_result

    # بررسی سخت‌گیرانه کلمات کلیدی تصویر برای پیشگیری از خطای چت
    lower_text = clean_text.lower()
    img_triggers = ["بکش", "طراحی کن", "عکس بساز", "تصویر بساز", "نقاشی", "لوگو", "پوستر", "طرح بکش", "خلق کن", "تصویرسازی", "draw", "paint", "generate photo", "generate image", "make photo", "create image"]
    if not has_image and any(t in lower_text for t in img_triggers):
        default_result["intent"] = "generate_image"
        default_result["payload"] = clean_text
        return default_result

    # بررسی کلمات کلیدی موزیک
    music_triggers = ["موزیک", "آهنگ", "موسیقی", "ملودی", "بیت بساز", "music", "song", "beat"]
    if any(t in lower_text for t in music_triggers):
        default_result["intent"] = "music"
        default_result["payload"] = clean_text
        return default_result

    user_content = json.dumps(
        {"has_image": has_image, "user_message": clean_text},
        ensure_ascii=False,
    )

    if groq_client:
        try:
            resp = await asyncio.wait_for(
                groq_client.chat.completions.create(
                    model=GROQ_ROUTER_MODEL,
                    messages=[
                        {"role": "system", "content": ROUTER_SYSTEM_PROMPT},
                        {"role": "user", "content": user_content},
                    ],
                    temperature=0.0,
                    response_format={"type": "json_object"},
                ),
                timeout=10.0,
            )
            raw = resp.choices[0].message.content or "{}"
            parsed = json.loads(raw)
            return _validate_route(parsed, has_image, clean_text)
        except Exception as exc:
            logger.warning("خطا در روتر Groq (%s)؛ سوییچ به Gemini...", exc)

    if GEMINI_API_KEY and PROVIDERS:
        gemini_provider = next((p for p in PROVIDERS if p["name"] == "Google Gemini"), None)
        if gemini_provider:
            try:
                resp = await asyncio.wait_for(
                    gemini_provider["client"].chat.completions.create(
                        model=gemini_provider["models"][0],
                        messages=[
                            {"role": "system", "content": ROUTER_SYSTEM_PROMPT},
                            {"role": "user", "content": user_content},
                        ],
                        temperature=0.0,
                        response_format={"type": "json_object"},
                    ),
                    timeout=12.0,
                )
                raw = resp.choices[0].message.content or "{}"
                parsed = json.loads(raw)
                return _validate_route(parsed, has_image, clean_text)
            except Exception as exc:
                logger.warning("خطا در روتر پشتیبان Gemini: %s", exc)

    return default_result


def _validate_route(data: dict, has_image: bool, original_text: str) -> dict:
    valid_intents = {"chat", "generate_image", "edit_image", "tts", "music"}
    intent = data.get("intent", "chat")
    if intent not in valid_intents:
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
