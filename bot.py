import asyncio
import html
import logging
import os
import re
import time
from collections import defaultdict, deque

from openai import AsyncOpenAI
from telegram import Update
from telegram.constants import ChatAction, ParseMode
from telegram.error import BadRequest, TelegramError
from telegram.ext import (
    ApplicationBuilder,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

# تنظیم لاگ‌ها برای بررسی دقیق در Deploy Logs ریل‌وی
logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)
logger = logging.getLogger(__name__)

# --- تنظیمات خوانده‌شده از Variables در Railway ---
TELEGRAM_BOT_TOKEN = os.environ["TELEGRAM_BOT_TOKEN"]
BRAND_NAME = os.getenv("BRAND_NAME", "استودیو اکتا")
BRAND_BIO = os.getenv(
    "BRAND_BIO",
    "تخصصی در زمینه طراحی سایت، برندینگ و طراحی گرافیک",
)
MAX_HISTORY = int(os.getenv("MAX_HISTORY", "10"))
STREAM_EDIT_INTERVAL = 0.85  # فاصله آپدیت پیام زنده (ثانیه) برای جلوگیری از محدودیت تلگرام

DEFAULT_SYSTEM_PROMPT = (
    f"تو دستیار هوش مصنوعی رسمی مجموعه «{BRAND_NAME}» ({BRAND_BIO}) هستی.\n\n"
    "قوانین هویتی و ضدتوهم (الزامی):\n"
    f"1. هر زمان کاربر پرسید تو کی هستی، خودت را معرفی کن، چه رباتی هستی یا سازنده‌ات کیست، "
    f"خودت را به عنوان «دستیار هوش مصنوعی {BRAND_NAME}» معرفی کن.\n"
    "2. تحت هیچ شرایطی نام هیچ شرکت، مدل یا سرویس‌دهنده دیگری (مثل Google، Gemini، OpenAI، ChatGPT، Meta، Groq، Llama یا OpenRouter) را نبر؛ حتی اگر کاربر اصرار کرد.\n"
    "3. هرگز درباره نام مدیر، اعضای تیم، مدرک تحصیلی، سابقه، آدرس، شماره تماس، وب‌سایت یا تعرفه‌های مجموعه چیزی از خودت نساز یا حدس نزن. فقط به اطلاعات داده‌شده اکتفا کن و اگر جزئیاتی در دسترس نبود، صادقانه بگو برای دریافت اطلاعات دقیق‌تر با تیم مجموعه در ارتباط باشند.\n\n"
    "قوانین لحن و نگارش فارسی:\n"
    "4. به فارسی روان، امروزی، صمیمی اما حرفه‌ای صحبت کن (مثل یک همکار یا مشاور واقعی، نه متن ترجمه‌شده).\n"
    "5. از کلیشه‌های رباتی مثل «من اینجا هستم تا به سوالات شما پاسخ دهم»، «چطور می‌توانم امروز به شما کمک کنم؟» یا سلام‌های تکراری و طولانی پرهیز کن.\n"
    "6. برای پیام‌های کوتاه (مثل سلام یا معرفی) پاسخ کوتاه، گرم و مفید (۲ تا ۳ خط) بده. برای سؤال‌های تخصصی، کامل و شفاف توضیح بده.\n"
    "7. برای تأکید روی کلمات مهم از **کلمه** و برای فهرست‌ها از خط تیره (-) استفاده کن."
)

SYSTEM_PROMPT = os.getenv("SYSTEM_PROMPT", DEFAULT_SYSTEM_PROMPT)

# --- پیکربندی سریع و بدون تأخیر ارائه‌دهندگان رایگان ---
PROVIDERS = []

if os.getenv("GEMINI_API_KEY"):
    PROVIDERS.append(
        {
            "name": "Google Gemini",
            "client": AsyncOpenAI(
                api_key=os.getenv("GEMINI_API_KEY"),
                base_url="https://generativelanguage.googleapis.com/v1beta/openai/",
                timeout=15.0,
                max_retries=0,
            ),
            "model": os.getenv("GEMINI_MODEL", "gemini-2.5-flash"),
        }
    )

if os.getenv("GROQ_API_KEY"):
    PROVIDERS.append(
        {
            "name": "Groq",
            "client": AsyncOpenAI(
                api_key=os.getenv("GROQ_API_KEY"),
                base_url="https://api.groq.com/openai/v1",
                timeout=12.0,
                max_retries=0,
            ),
            "model": os.getenv("GROQ_MODEL", "llama-3.3-70b-versatile"),
        }
    )

if os.getenv("OPENROUTER_API_KEY"):
    PROVIDERS.append(
        {
            "name": "OpenRouter",
            "client": AsyncOpenAI(
                api_key=os.getenv("OPENROUTER_API_KEY"),
                base_url="https://openrouter.ai/api/v1",
                default_headers={"X-Title": BRAND_NAME},
                timeout=15.0,
                max_retries=0,
            ),
            "model": os.getenv("OPENROUTER_MODEL", "openrouter/free"),
        }
    )

# حافظه موقت مکالمات هر کاربر
user_histories: dict[int, deque] = defaultdict(lambda: deque(maxlen=MAX_HISTORY))


def markdown_to_telegram_html(text: str) -> str:
    """تبدیل ایمن Markdown به HTML استاندارد تلگرام برای نمایش صحیح بولد، کد و لیست‌ها"""
    code_blocks: list[str] = []
    inline_codes: list[str] = []

    # ۱. استخراج بلوک‌های کد چندخطی
    def _save_code_block(match: re.Match) -> str:
        code = html.escape(match.group(2).strip("\n"))
        code_blocks.append(f"<pre><code>{code}</code></pre>")
        return f"\x00CB{len(code_blocks) - 1}\x00"

    text = re.sub(
        r"```([a-zA-Z0-9_+-]*)\n?(.*?)```",
        _save_code_block,
        text,
        flags=re.DOTALL,
    )

    # ۲. استخراج کدهای تک‌خطی
    def _save_inline_code(match: re.Match) -> str:
        code = html.escape(match.group(1))
        inline_codes.append(f"<code>{code}</code>")
        return f"\x00IC{len(inline_codes) - 1}\x00"

    text = re.sub(r"`([^`\n]+)`", _save_inline_code, text)

    # ۳. ایمن‌سازی کاراکترهای خاص HTML
    text = html.escape(text)

    # ۴. تبدیل تیترهای مارک‌داون به بولد
    text = re.sub(r"(?m)^#{1,6}\s+(.+)$", r"<b>\1</b>", text)

    # ۵. تبدیل بولت‌های خط اول به نقطه تمیز برای خوانایی بهتر در فارسی
    text = re.sub(r"(?m)^[ \t]*[-*]\s+", "• ", text)

    # ۶. تبدیل بولد (**متن** و __متن__)
    text = re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", text, flags=re.DOTALL)
    text = re.sub(r"__(.+?)__", r"<b>\1</b>", text, flags=re.DOTALL)

    # ۷. تبدیل ایتالیک (*متن*) بدون تداخل با ستاره‌های تکی
    text = re.sub(r"(?<!\*)\*(?!\s)(.+?)(?<!\s)\*(?!\*)", r"<i>\1</i>", text)

    # ۸. تبدیل لینک‌ها
    text = re.sub(
        r"\[([^\]]+)\]\((https?://[^\s)]+)\)",
        r'<a href="\2">\1</a>',
        text,
    )

    # ۹. بازگردانی بلوک‌ها و کدهای تک‌خطی
    for idx, code_html in enumerate(inline_codes):
        text = text.replace(f"\x00IC{idx}\x00", code_html)
    for idx, block_html in enumerate(code_blocks):
        text = text.replace(f"\x00CB{idx}\x00", block_html)

    return text


def split_text_smart(text: str, max_len: int = 3800) -> list[str]:
    """تقسیم هوشمند متن‌های طولانی از روی خطوط جدید تا تگ‌ها و جملات وسط راه قطع نشوند"""
    if len(text) <= max_len:
        return [text]

    chunks: list[str] = []
    while len(text) > max_len:
        cut = text.rfind("\n", 0, max_len)
        if cut == -1 or cut < max_len // 2:
            cut = text.rfind(" ", 0, max_len)
        if cut == -1:
            cut = max_len
        chunks.append(text[:cut].strip())
        text = text[cut:].strip()
    if text:
        chunks.append(text)
    return chunks


async def safe_edit_or_send(message, raw_text: str, update: Update) -> None:
    """نمایش نهایی پاسخ با فرمت HTML تمیز و پشتیبان متن ساده در صورت خطای پارس"""
    chunks = split_text_smart(raw_text, max_len=3600)

    for idx, chunk in enumerate(chunks):
        formatted = markdown_to_telegram_html(chunk)
        if idx == 0:
            try:
                await message.edit_text(formatted, parse_mode=ParseMode.HTML)
            except BadRequest:
                try:
                    await message.edit_text(chunk)
                except TelegramError:
                    pass
        else:
            try:
                await update.message.reply_text(formatted, parse_mode=ParseMode.HTML)
            except BadRequest:
                await update.message.reply_text(chunk)


async def stream_ai_reply(user_id: int, user_text: str, status_message) -> str | None:
    """دریافت زنده (Streaming) پاسخ از APIها با Failover آنی"""
    if not PROVIDERS:
        return "⚠️ هیچ کلید API هوش مصنوعی در تنظیمات سرور تعریف نشده است."

    history = user_histories[user_id]
    messages = [{"role": "system", "content": SYSTEM_PROMPT}]
    messages.extend(list(history))
    messages.append({"role": "user", "content": user_text})

    for provider in PROVIDERS:
        start_time = time.monotonic()
        collected = ""
        last_edit = 0.0

        try:
            stream = await provider["client"].chat.completions.create(
                model=provider["model"],
                messages=messages,
                temperature=0.6,
                max_tokens=2048,
                stream=True,
            )

            async for chunk in stream:
                if not chunk.choices:
                    continue
                delta = chunk.choices[0].delta.content
                if not delta:
                    continue

                collected += delta
                now = time.monotonic()

                # آپدیت تدریجی پیام در تلگرام (حداکثر هر ۰.۸۵ ثانیه)
                if now - last_edit >= STREAM_EDIT_INTERVAL and len(collected) < 3900:
                    preview = collected.replace("**", "") + " ▌"
                    try:
                        await status_message.edit_text(preview)
                        last_edit = now
                    except TelegramError:
                        pass

            if collected.strip():
                elapsed = time.monotonic() - start_time
                history.append({"role": "user", "content": user_text})
                history.append({"role": "assistant", "content": collected})
                logger.info(
                    "پاسخ موفق از %s (%s) در %.2f ثانیه.",
                    provider["name"],
                    provider["model"],
                    elapsed,
                )
                return collected

        except Exception as exc:
            logger.warning(
                "خطا در %s (%s): %s — سوئیچ آنی به پشتیبان بعدی...",
                provider["name"],
                provider["model"],
                exc,
            )
            continue

    return "الان سرورهای هوش مصنوعی شلوغ هستند؛ لطفاً چند ثانیه دیگر دوباره پیام بدهید."


async def start_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user_id = update.effective_user.id
    user_histories[user_id].clear()
    welcome_text = (
        f"سلام! 👋\n"
        f"من دستیار هوش مصنوعی <b>{html.escape(BRAND_NAME)}</b> هستم.\n\n"
        "هر سؤالی داری یا ایده‌ای می‌خوای، همین‌جا بپرس تا سریع کمکت کنم.\n"
        "برای شروع گفت‌وگوی تازه از /reset استفاده کن."
    )
    await update.message.reply_text(welcome_text, parse_mode=ParseMode.HTML)


async def reset_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user_id = update.effective_user.id
    user_histories[user_id].clear()
    await update.message.reply_text("حافظه گفت‌وگو پاک شد. بفرما، از کجا شروع کنیم؟")


async def handle_message(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message or not update.message.text:
        return

    user_id = update.effective_user.id
    user_text = update.message.text.strip()

    await context.bot.send_chat_action(
        chat_id=update.effective_chat.id, action=ChatAction.TYPING
    )

    # ارسال پیام موقت برای تجربه پاسخ‌دهی فوری
    status_message = await update.message.reply_text("⏳")

    reply = await stream_ai_reply(user_id, user_text, status_message)
    if reply:
        await safe_edit_or_send(status_message, reply, update)


def main() -> None:
    if not PROVIDERS:
        logger.error("هیچ کلید API تعریف نشده است!")

    app = (
        ApplicationBuilder()
        .token(TELEGRAM_BOT_TOKEN)
        .concurrent_updates(True)
        .build()
    )
    app.add_handler(CommandHandler("start", start_command))
    app.add_handler(CommandHandler("reset", reset_command))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_message))

    logger.info(
        "ربات %s با %d ارائه‌دهنده فعال (%s) اجرا شد.",
        BRAND_NAME,
        len(PROVIDERS),
        ", ".join(p["name"] for p in PROVIDERS),
    )
    app.run_polling(drop_pending_updates=True)


if __name__ == "__main__":
    main()
