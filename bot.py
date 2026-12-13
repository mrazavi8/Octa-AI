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

logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)
logger = logging.getLogger(__name__)


def clean_env(name: str, default: str = "") -> str:
    """خواندن متغیر محیطی و حذف فاصله‌ها یا خطوط اضافه احتمالی هنگام کپی با موبایل"""
    return os.getenv(name, default).strip()


# --- تنظیمات خوانده‌شده از Variables در Railway ---
TELEGRAM_BOT_TOKEN = clean_env("TELEGRAM_BOT_TOKEN")
BRAND_NAME = clean_env("BRAND_NAME", "استودیو اکتا")
BRAND_BIO = clean_env(
    "BRAND_BIO",
    "تخصصی در زمینه طراحی سایت، برندینگ و طراحی گرافیک",
)
MAX_HISTORY = int(clean_env("MAX_HISTORY", "10"))
STREAM_EDIT_INTERVAL = 0.85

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

SYSTEM_PROMPT = clean_env("SYSTEM_PROMPT", DEFAULT_SYSTEM_PROMPT)


def build_model_list(env_var: str, defaults: list[str]) -> list[str]:
    custom = clean_env(env_var)
    models = [custom] if custom else []
    for m in defaults:
        if m not in models:
            models.append(m)
    return models


# --- پیکربندی چندمدلی ارائه‌دهندگان رایگان ---
PROVIDERS = []

if clean_env("GEMINI_API_KEY"):
    PROVIDERS.append(
        {
            "name": "Google Gemini",
            "client": AsyncOpenAI(
                api_key=clean_env("GEMINI_API_KEY"),
                base_url="https://generativelanguage.googleapis.com/v1beta/openai/",
                timeout=20.0,
                max_retries=0,
            ),
            "models": build_model_list(
                "GEMINI_MODEL",
                [
                    "gemini-2.5-flash",
                    "gemini-2.5-flash-lite",
                    "gemini-2.0-flash",
                ],
            ),
        }
    )

if clean_env("GROQ_API_KEY"):
    PROVIDERS.append(
        {
            "name": "Groq",
            "client": AsyncOpenAI(
                api_key=clean_env("GROQ_API_KEY"),
                base_url="https://api.groq.com/openai/v1",
                timeout=15.0,
                max_retries=0,
            ),
            "models": build_model_list(
                "GROQ_MODEL",
                [
                    "llama-3.3-70b-versatile",
                    "openai/gpt-oss-120b",
                    "llama-3.1-8b-instant",
                ],
            ),
        }
    )

if clean_env("OPENROUTER_API_KEY"):
    PROVIDERS.append(
        {
            "name": "OpenRouter",
            "client": AsyncOpenAI(
                api_key=clean_env("OPENROUTER_API_KEY"),
                base_url="https://openrouter.ai/api/v1",
                default_headers={"X-Title": BRAND_NAME},
                timeout=20.0,
                max_retries=0,
            ),
            "models": build_model_list("OPENROUTER_MODEL", ["openrouter/free"]),
        }
    )

user_histories: dict[int, deque] = defaultdict(lambda: deque(maxlen=MAX_HISTORY))
last_errors: list[str] = []
last_success_info: str = "هنوز پاسخ موفقی ثبت نشده است."


def markdown_to_telegram_html(text: str) -> str:
    """تبدیل ایمن Markdown به HTML تلگرام"""
    code_blocks: list[str] = []
    inline_codes: list[str] = []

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

    def _save_inline_code(match: re.Match) -> str:
        code = html.escape(match.group(1))
        inline_codes.append(f"<code>{code}</code>")
        return f"\x00IC{len(inline_codes) - 1}\x00"

    text = re.sub(r"`([^`\n]+)`", _save_inline_code, text)
    text = html.escape(text)
    text = re.sub(r"(?m)^#{1,6}\s+(.+)$", r"<b>\1</b>", text)
    text = re.sub(r"(?m)^[ \t]*[-*]\s+", "• ", text)
    text = re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", text, flags=re.DOTALL)
    text = re.sub(r"__(.+?)__", r"<b>\1</b>", text, flags=re.DOTALL)
    text = re.sub(r"(?<!\*)\*(?!\s)(.+?)(?<!\s)\*(?!\*)", r"<i>\1</i>", text)
    text = re.sub(
        r"\[([^\]]+)\]\((https?://[^\s)]+)\)",
        r'<a href="\2">\1</a>',
        text,
    )

    for idx, code_html in enumerate(inline_codes):
        text = text.replace(f"\x00IC{idx}\x00", code_html)
    for idx, block_html in enumerate(code_blocks):
        text = text.replace(f"\x00CB{idx}\x00", block_html)

    return text


def split_text_smart(text: str, max_len: int = 3600) -> list[str]:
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


async def call_model(client: AsyncOpenAI, model: str, messages: list[dict], status_message) -> str:
    """تلاش اول با استریم؛ در صورت ناسازگاری یا خروجی خالی، تلاش فوری به صورت عادی"""
    collected = ""
    last_edit = 0.0

    try:
        stream = await client.chat.completions.create(
            model=model,
            messages=messages,
            temperature=0.6,
            stream=True,
        )
        async for chunk in stream:
            if not getattr(chunk, "choices", None):
                continue
            delta_obj = chunk.choices[0].delta
            delta = getattr(delta_obj, "content", None) if delta_obj else None
            if not delta:
                continue

            collected += delta
            now = time.monotonic()
            if now - last_edit >= STREAM_EDIT_INTERVAL and len(collected) < 3900:
                preview = collected.replace("**", "") + " ▌"
                try:
                    await status_message.edit_text(preview)
                    last_edit = now
                except TelegramError:
                    pass

        if collected.strip():
            return collected
    except Exception as stream_exc:
        # اگر خطای احراز هویت (401/403)، نبود مدل (404) یا سقف مصرف (429) باشد، دیگر حالت غیر استریم را تست نکن
        err_str = str(stream_exc)
        if any(code in err_str for code in ("401", "403", "404", "429")):
            raise
        logger.info("استریم روی %s ناموفق بود (%s)؛ تلاش مجدد بدون استریم...", model, err_str[:120])

    # حالت پشتیبان بدون استریم (Non-Stream)
    response = await client.chat.completions.create(
        model=model,
        messages=messages,
        temperature=0.6,
        stream=False,
    )
    if response.choices and response.choices[0].message and response.choices[0].message.content:
        return response.choices[0].message.content
    raise RuntimeError("پاسخ خالی از سرور دریافت شد.")


async def generate_ai_reply(user_id: int, user_text: str, status_message) -> str:
    global last_errors, last_success_info

    if not PROVIDERS:
        return "⚠️ هیچ کلید API هوش مصنوعی در تنظیمات سرور تعریف نشده است."

    history = user_histories[user_id]
    messages = [{"role": "system", "content": SYSTEM_PROMPT}]
    messages.extend(list(history))
    messages.append({"role": "user", "content": user_text})

    current_errors: list[str] = []

    for provider in PROVIDERS:
        for model in provider["models"]:
            start_time = time.monotonic()
            try:
                reply = await call_model(provider["client"], model, messages, status_message)
                elapsed = time.monotonic() - start_time

                history.append({"role": "user", "content": user_text})
                history.append({"role": "assistant", "content": reply})

                last_success_info = f"{provider['name']} ({model}) در {elapsed:.2f} ثانیه"
                last_errors = current_errors
                logger.info("پاسخ موفق از %s", last_success_info)
                return reply

            except Exception as exc:
                short_err = f"{provider['name']} [{model}]: {type(exc).__name__} - {str(exc)[:180]}"
                current_errors.append(short_err)
                logger.warning("خطا در %s", short_err)
                continue

    last_errors = current_errors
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


async def debug_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """نمایش وضعیت سرویس‌ها و آخرین خطای دریافتی برای عیب‌یابی سریع"""
    provider_summary = (
        "\n".join(f"• {p['name']}: {', '.join(p['models'])}" for p in PROVIDERS)
        if PROVIDERS
        else "هیچ سرویسی فعال نیست"
    )
    errors_text = "\n".join(f"• {e}" for e in last_errors[-6:]) if last_errors else "خطایی ثبت نشده است."
    msg = (
        f"<b>وضعیت سرویس‌های فعال:</b>\n{html.escape(provider_summary)}\n\n"
        f"<b>آخرین پاسخ موفق:</b>\n{html.escape(last_success_info)}\n\n"
        f"<b>آخرین خطاها:</b>\n<code>{html.escape(errors_text)}</code>"
    )
    await update.message.reply_text(msg, parse_mode=ParseMode.HTML)


async def handle_message(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message or not update.message.text:
        return

    user_id = update.effective_user.id
    user_text = update.message.text.strip()

    await context.bot.send_chat_action(
        chat_id=update.effective_chat.id, action=ChatAction.TYPING
    )

    status_message = await update.message.reply_text("⏳")
    reply = await generate_ai_reply(user_id, user_text, status_message)
    await safe_edit_or_send(status_message, reply, update)


def main() -> None:
    if not TELEGRAM_BOT_TOKEN:
        raise RuntimeError("متغیر TELEGRAM_BOT_TOKEN تعریف نشده است.")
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
    app.add_handler(CommandHandler("debug", debug_command))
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
