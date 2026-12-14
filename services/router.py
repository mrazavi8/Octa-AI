import asyncio
import json
import logging
from config import GEMINI_API_KEY, GROQ_ROUTER_MODEL, PROVIDERS, groq_client

logger = logging.getLogger(__name__)

ROUTER_SYSTEM_PROMPT = """
تو یک مسیریاب هوشمند (Intent Router) برای ربات تلگرام هستی.
بر اساس پیام کاربر و وضعیت پیوست بودن تصویر (has_image)، دقیقاً یکی از ۵ نیت زیر را انتخاب کن و خروجی را فقط به صورت JSON معتبر برگردان:

1. "generate_image": کاربر می‌خواهد عکس جدیدی بسازد/خلق کند/طراحی کند (وقتی تصویر مرجعی برای ویرایش وجود ندارد یا صراحتاً عکس جدید می‌خواهد).
2. "edit_image": فقط زمانی که has_image=true است و کاربر می‌خواهد روی عکس پیوست‌شده تغییری اعمال کند (حذف پس‌زمینه، تغییر لباس، تغییر نور، تبدیل به سبک دیگر، اضافه یا کم کردن سوژه و...).
   توجه: اگر has_image=true باشد اما کاربر فقط سؤال بپرسد (مثلاً "این چیه؟"، "متنش رو ترجمه کن"، "نقدش کن")، نیت باید "chat" باشد نه "edit_image"!
3. "tts": کاربر می‌خواهد متنی را با صدا/ویس برایش بخوانی یا یک پیام صوتی بسازی (مثلاً "این متنو برام بخون"، "ویسش کن"، "با صدای آقا بگو...").
4. "music": کاربر می‌خواهد آهنگ، موزیک، بیت یا موسیقی پس‌زمینه بسازی.
5. "chat": هر نوع گفت‌وگو، سؤال عمومی/تخصصی، کدنویسی، ترجمه، تحلیل تصویر یا پاسخ به ویس عادی.

قالب JSON اجباری:
{
  "intent": "chat" | "generate_image" | "edit_image" | "tts" | "music",
  "payload": "متن تمیزشده برای اجرا (مثلاً برای tts فقط متنی که باید خوانده شود بدون عبارت 'اینو بخون'؛ برای عکس/موزیک توصیف دقیق درخواست کاربر)",
  "voice_gender": "female" | "male",
  "music_style": "سبک و سازها به انگلیسی (فقط برای music، در غیر این صورت خالی)",
  "lyrics": "متن ترانه اگر کاربر داده یا درخواست ترانه داشته (فقط برای music، برای بی‌کلام [instrumental])"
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

    if not text.strip():
        return default_result

    user_content = json.dumps(
        {"has_image": has_image, "user_message": text},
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
            return _validate_route(parsed, has_image, text)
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
                return _validate_route(parsed, has_image, text)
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
