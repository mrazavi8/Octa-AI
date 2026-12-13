import html
import logging
import os
import re
import time
from collections import defaultdict, deque

from openai import AsyncOpenAI, NotFoundError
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
    """خواندن متغیر محیطی و حذف فاصله‌ها یا کوتیشن‌های اضافه احتمالی"""
    val = os.getenv(name, default).strip()
    if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
        val = val[1:-1].strip()
    return val


def clean_api_key(name: str) -> str:
    """پاک‌سازی کلید API از فاصله، کوتیشن یا پیشوند Bearer"""
    val = clean_env(name)
    if val.lower().startswith("bearer "):
        val = val[7:].strip()
    return val


def mask_key(key: str) -> str:
    """نمایش امن ۴ کاراکتر اول و طول کلید برای عیب‌یابی بدون لو رفتن کلید"""
    if not key:
        return "تعریف نشده"
    prefix = key[:4] if len(key) >= 4 else key
    return f"{prefix}... ({len(key)} کاراکتر)"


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


# --- پیکربندی ارائه‌دهندگان رایگان ---
PROVIDERS = []

gemini_key = clean_api_key("GEMINI_API_KEY")
if gemini_key:
    PROVIDERS.append(
        {
            "name": "Google Gemini",
            "key_info": mask_key(gemini_key),
            "client": AsyncOpenAI(
                api_key=gemini_key,
                base_url="https://generativelanguage.googleapis.com/v1beta/openai/",
                timeout=25.0,
                max_retries=0,
            ),
            "models": build_model_list(
                "GEMINI_MODEL",
                [
                    "gemini-3.8-flash",
                    "gemini-4-hydrogen",
                ],
            ),
        }
    )

groq_key = clean_api_key("GROQ_API_KEY")
if groq_key:
    PROVIDERS.append(
        {
            "name": "Groq",
            "key_info": mask_key(groq_key),
            "client": AsyncOpenAI(
                api_key=groq_key,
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

openrouter_key = clean_api_key("OPENROUTER_API_KEY")
if openrouter_key:
    PROVIDERS.append(
        {
            "name": "OpenRouter",
            "key_info": mask_key(openrouter_key),
            "client": AsyncOpenAI(
                api_key=openrouter_key,
                base_url="https://openrouter.ai/api/v1",
                default_headers={"X-Title": "Octa Studio AI"},
                timeout=20.0,
                max_retries=0,
            ),
            "models": build_model_list("OPENROUTER_MODEL", ["openrouter/free"]),
        }
    )

user_histories: dict[int, deque] = defaultdict(lambda: deque(maxlen=MAX_HISTORY))
disabled_models: set[tuple[str, str]] = set()  # کش مدل‌هایی که 404 داده‌اند تا دوباره وقت تلف نکنند
last_errors: list[str] = []
last_success_info: str = "هنوز پاسخ موفقی ثبت نشده است."


def markdown_to_telegram_html(text: str) -> str:
    """تبدیل ایمن Markdown به HTML استاندارد تلگرام"""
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
    text = re.sub(r"\*\*\*(.+?)\*\*\*", r"<b><i>\1</i></b>", text, flags=re.DOTALL)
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
    """دریافت زنده (Streaming) با بازگشت خودکار به حالت عادی در صورت ناسازگاری"""
    collected = ""
    last_edit = time.monotonic()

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
            if (
                len(collected) >= 12
                and now - last_edit >= STREAM_EDIT_INTERVAL
                and len(collected) < 3900
            ):
                preview = collected.replace("**", "") + " ▌"
                try:
                    await status_message.edit_text(preview)
                    last_edit = now
                except TelegramError:
                    pass

        if collected.strip():
            return collected
    except Exception as stream_exc:
        err_str = str(stream_exc)
        if isinstance(stream_exc, NotFoundError) or any(
            code in err_str for code in ("401", "403", "404", "429")
        ):
            raise
        logger.info("استریم روی %s ناموفق بود (%s)؛ تلاش مجدد بدون استریم...", model, err_str[:120])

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
            if (provider["name"], model) in disabled_models:
                continue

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
                if isinstance(exc, NotFoundError) or "404" in str(exc):
                    disabled_models.add((provider["name"], model))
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
    """نمایش وضعیت کلیدها، آخرین خطاها و لیست زنده مدل‌های مجاز"""
    lines = []
    for p in PROVIDERS:
        active = [m for m in p["models"] if (p["name"], m) not in disabled_models]
        skipped = [m for m in p["models"] if (p["name"], m) in disabled_models]
        line = f"• {p['name']} [{p['key_info']}]:\n  فعال: {', '.join(active) or 'ندارد'}"
        if skipped:
            line += f"\n  حذف‌شده (404): {', '.join(skipped)}"
        lines.append(line)

    provider_summary = "\n".join(lines) if lines else "هیچ سرویسی فعال نیست"

    # استعلام زنده لیست مدل‌های مجاز از Google Gemini برای اطمینان کامل
    live_gemini_models = "استعلام نشد"
    for p in PROVIDERS:
        if p["name"] == "Google Gemini":
            try:
                res = await p["client"].models.list()
                ids = [m.id.replace("models/", "") for m in res.data if "gemini" in m.id.lower()]
                live_gemini_models = ", ".join(ids[:12]) if ids else "مدلی یافت نشد"
            except Exception as exc:
                live_gemini_models = f"خطا: {type(exc).__name__} - {str(exc)[:100]}"

    errors_text = "\n".join(f"• {e}" for e in last_errors[-6:]) if last_errors else "خطایی ثبت نشده است."
    msg = (
        f"<b>وضعیت سرویس‌ها و کلیدها:</b>\n{html.escape(provider_summary)}\n\n"
        f"<b>مدل‌های زنده مجاز در اکانت Gemini شما:</b>\n<code>{html.escape(live_gemini_models)}</code>\n\n"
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
