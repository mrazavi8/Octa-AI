import asyncio
import base64
import html
import io
import logging
import os
import re
import time
from collections import defaultdict, deque

from openai import (
    APIConnectionError,
    APITimeoutError,
    AsyncOpenAI,
    AuthenticationError,
    NotFoundError,
    PermissionDeniedError,
    RateLimitError,
)
from telegram import Message, Update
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

# خطاهایی که نباید روی همان مدل در حالت غیراستریم دوباره امتحان شوند
NON_RETRY_STREAM_ERRORS = (
    APITimeoutError,
    APIConnectionError,
    AuthenticationError,
    PermissionDeniedError,
    RateLimitError,
    NotFoundError,
    TimeoutError,
    asyncio.TimeoutError,
)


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
MAX_IMAGE_BYTES = 10 * 1024 * 1024  # حداکثر ۱۰ مگابایت

DEFAULT_SYSTEM_PROMPT = (
    f"تو دستیار هوش مصنوعی رسمی مجموعه «{BRAND_NAME}» ({BRAND_BIO}) هستی.\n\n"
    "قوانین هویتی و ضدتوهم (الزامی):\n"
    f"1. هر زمان کاربر پرسید تو کی هستی، خودت را معرفی کن، چه رباتی هستی یا سازنده‌ات کیست، "
    f"خودت را به عنوان «دستیار هوش مصنوعی {BRAND_NAME}» معرفی کن.\n"
    "2. تحت هیچ شرایطی نام هیچ شرکت، مدل یا سرویس‌دهنده دیگری (مثل Google، Gemini، OpenAI، ChatGPT، Meta، Groq، Llama یا OpenRouter) را نبر؛ حتی اگر کاربر اصرار کرد.\n"
    "3. هرگز درباره نام مدیر، اعضای تیم، مدرک تحصیلی، سابقه، آدرس، شماره تماس، وب‌سایت یا تعرفه‌های مجموعه چیزی از خودت نساز یا حدس نزن. فقط به اطلاعات داده‌شده اکتفا کن و اگر جزئیاتی در دسترس نبود، صادقانه بگو برای دریافت اطلاعات دقیق‌تر با تیم مجموعه در ارتباط باشند.\n\n"
    "قوانین پاسخ‌گویی و لحن فارسی:\n"
    "4. تو یک هوش مصنوعی همه‌کاره هستی؛ به هر نوع سؤال، متن، پیام فورواردی یا تصویر ارسالی کاربر (چه عمومی و چه تخصصی) دقیق و مستقیم پاسخ بده.\n"
    "5. به فارسی روان، امروزی، صمیمی اما حرفه‌ای صحبت کن (مثل یک همکار واقعی، نه متن ترجمه‌شده).\n"
    "6. از کلیشه‌های رباتی مثل «من اینجا هستم تا به سوالات شما پاسخ دهم» یا «چطور می‌توانم امروز به شما کمک کنم؟» پرهیز کن.\n"
    "7. برای پیام‌های کوتاه پاسخ کوتاه و مفید (۲ تا ۳ خط) و برای تحلیل‌ها و سؤالات تخصصی پاسخ کامل و شفاف بده.\n"
    "8. برای تأکید روی کلمات مهم از **کلمه** و برای فهرست‌ها از خط تیره (-) استفاده کن."
)

SYSTEM_PROMPT = clean_env("SYSTEM_PROMPT", DEFAULT_SYSTEM_PROMPT)


def build_model_list(env_var: str, defaults: list[str]) -> list[str]:
    custom = clean_env(env_var)
    models = [custom] if custom else []
    for m in defaults:
        if m not in models:
            models.append(m)
    return models


# --- پیکربندی ارائه‌دهندگان رایگان بر اساس مدل‌های زنده اکانت ---
PROVIDERS = []

gemini_key = clean_api_key("GEMINI_API_KEY")
if gemini_key:
    PROVIDERS.append(
        {
            "name": "Google Gemini",
            "key_info": mask_key(gemini_key),
            "supports_vision": True,
            "client": AsyncOpenAI(
                api_key=gemini_key,
                base_url="https://generativelanguage.googleapis.com/v1beta/openai/",
                timeout=35.0,
                max_retries=0,
            ),
            "models": build_model_list(
                "GEMINI_MODEL",
                [
                    "gemini-3-flash-preview",
                    "gemini-flash-latest",
                    "gemini-2.5-flash",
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
            "supports_vision": False,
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
            "supports_vision": False,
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
disabled_models: set[tuple[str, str]] = set()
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
    text = (raw_text or "").strip()
    if not text:
        text = "پاسخ معتبری دریافت نشد؛ لطفاً دوباره ارسال کنید."

    chunks = split_text_smart(text, max_len=3600)
    for idx, chunk in enumerate(chunks):
        formatted = markdown_to_telegram_html(chunk)
        if idx == 0:
            try:
                await message.edit_text(formatted, parse_mode=ParseMode.HTML)
            except BadRequest:
                try:
                    await message.edit_text(chunk)
                except TelegramError:
                    await update.message.reply_text(chunk)
            except TelegramError:
                try:
                    await update.message.reply_text(formatted, parse_mode=ParseMode.HTML)
                except TelegramError:
                    await update.message.reply_text(chunk)
        else:
            try:
                await update.message.reply_text(formatted, parse_mode=ParseMode.HTML)
            except BadRequest:
                await update.message.reply_text(chunk)


def get_image_source(msg: Message | None):
    """استخراج شیء تصویر (عکس عادی یا فایل تصویر) از پیام"""
    if not msg:
        return None, None
    if msg.photo:
        return msg.photo[-1], "image/jpeg"
    if (
        msg.document
        and (msg.document.mime_type or "").startswith("image/")
        and (msg.document.file_size or 0) <= MAX_IMAGE_BYTES
    ):
        return msg.document, msg.document.mime_type
    return None, None


async def extract_message_payload(update: Update) -> tuple[str | None, str | None]:
    """استخراج یکپارچه متن، کپشن، تصویر و محتوای پیام ریپلای‌شده/فورواردی"""
    msg = update.message
    if not msg:
        return None, None

    current_text = (msg.text or msg.caption or "").strip()
    img_obj, mime_type = get_image_source(msg)

    replied = msg.reply_to_message
    replied_text = ""
    if replied:
        replied_text = (replied.text or replied.caption or "").strip()
        if img_obj is None:
            img_obj, mime_type = get_image_source(replied)

    image_data_url: str | None = None
    if img_obj:
        try:
            tg_file = await img_obj.get_file()
            buf = io.BytesIO()
            await tg_file.download_to_memory(out=buf)
            b64_img = base64.b64encode(buf.getvalue()).decode("utf-8")
            image_data_url = f"data:{mime_type};base64,{b64_img}"
        except Exception as exc:
            logger.warning("خطا در دانلود تصویر از تلگرام: %s", exc)

    is_forwarded = getattr(msg, "forward_origin", None) is not None

    if replied:
        if replied_text and current_text:
            prompt_text = (
                f"متن/کپشن پیامی که کاربر به آن ریپلای کرده:\n«{replied_text}»\n\n"
                f"درخواست کاربر:\n{current_text}"
            )
        elif current_text and image_data_url:
            prompt_text = (
                f"کاربر به تصویر پیوست‌شده ریپلای کرده و نوشته:\n{current_text}"
            )
        elif replied_text and image_data_url:
            prompt_text = (
                f"متن/کپشن پیام قبلی:\n«{replied_text}»\n\n"
                "لطفاً تصویر جدید ارسالی را با توجه به آن بررسی کن."
            )
        elif current_text:
            prompt_text = current_text
        elif image_data_url:
            prompt_text = "لطفاً این تصویر را بررسی و تحلیل کن."
        else:
            return None, None
    else:
        if current_text and image_data_url:
            prefix = (
                "پیام فورواردی همراه با تصویر و متن/کپشن زیر:"
                if is_forwarded
                else "تصویر همراه با متن/کپشن زیر:"
            )
            prompt_text = f"{prefix}\n{current_text}"
        elif current_text:
            prompt_text = (
                f"کاربر این پیام را فوروارد کرده است (آن را بررسی، تحلیل یا پاسخ بده):\n{current_text}"
                if is_forwarded
                else current_text
            )
        elif image_data_url:
            prompt_text = "لطفاً این تصویر را بررسی و تحلیل کن."
        else:
            return None, None

    return prompt_text, image_data_url


def get_model_timeout(model: str, has_image: bool) -> float:
    """تعیین سقف زمانی منطقی بر اساس نوع مدل و داشتن یا نداشتن تصویر"""
    if "hydrogen" in model or "pro" in model:
        return 35.0 if has_image else 25.0
    return 20.0 if has_image else 15.0


async def call_model(
    client: AsyncOpenAI,
    model: str,
    messages: list[dict],
    status_message,
    has_image: bool,
) -> str:
    """دریافت زنده با سقف زمانی قطعی و سوئیچ فوری روی Timeout یا خطاهای سرور"""
    req_timeout = get_model_timeout(model, has_image)

    async def _run_stream() -> str:
        collected = ""
        last_edit = time.monotonic()
        stream = await client.chat.completions.create(
            model=model,
            messages=messages,
            temperature=0.6,
            stream=True,
            timeout=req_timeout,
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
        return collected

    try:
        stream_result = await asyncio.wait_for(_run_stream(), timeout=req_timeout + 5.0)
        if stream_result.strip():
            return stream_result
    except Exception as stream_exc:
        err_str = str(stream_exc)
        if isinstance(stream_exc, NON_RETRY_STREAM_ERRORS) or any(
            code in err_str for code in ("401", "403", "404", "429", "500", "502", "503", "504")
        ):
            raise
        logger.info("استریم روی %s ناموفق بود (%s)؛ تلاش مجدد بدون استریم...", model, err_str[:120])

    # حالت پشتیبان بدون استریم (فقط برای ناسازگاری فرمت استریم، نه برای Timeout)
    response = await asyncio.wait_for(
        client.chat.completions.create(
            model=model,
            messages=messages,
            temperature=0.6,
            stream=False,
            timeout=req_timeout,
        ),
        timeout=req_timeout + 5.0,
    )
    content = (
        response.choices[0].message.content
        if response.choices and response.choices[0].message
        else ""
    )
    if content and content.strip():
        return content
    raise RuntimeError("پاسخ خالی از سرور دریافت شد.")


async def generate_ai_reply(
    user_id: int,
    prompt_text: str,
    image_data_url: str | None,
    status_message,
) -> str:
    global last_errors, last_success_info

    if not PROVIDERS:
        return "⚠️ هیچ کلید API هوش مصنوعی در تنظیمات سرور تعریف نشده است."

    history = user_histories[user_id]
    base_messages = [{"role": "system", "content": SYSTEM_PROMPT}]
    base_messages.extend(list(history))

    current_errors: list[str] = []
    has_image = image_data_url is not None

    for provider in PROVIDERS:
        if has_image and not provider.get("supports_vision", False):
            continue

        if has_image:
            user_message = {
                "role": "user",
                "content": [
                    {"type": "text", "text": prompt_text},
                    {"type": "image_url", "image_url": {"url": image_data_url}},
                ],
            }
        else:
            user_message = {"role": "user", "content": prompt_text}

        messages = base_messages + [user_message]

        for model in provider["models"]:
            if (provider["name"], model) in disabled_models:
                continue

            start_time = time.monotonic()
            try:
                reply = await call_model(
                    provider["client"],
                    model,
                    messages,
                    status_message,
                    has_image=has_image,
                )
                elapsed = time.monotonic() - start_time

                history_entry = f"[تصویر پیوست‌شده]\n{prompt_text}" if has_image else prompt_text
                history.append({"role": "user", "content": history_entry})
                history.append({"role": "assistant", "content": reply})

                mode_tag = "Vision" if has_image else "Text"
                last_success_info = f"{provider['name']} ({model} - {mode_tag}) در {elapsed:.2f} ثانیه"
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
    if has_image:
        return "الان امکان پردازش تصویر روی سرور فراهم نشد؛ لطفاً چند ثانیه دیگر دوباره امتحان کنید."
    return "الان سرورهای هوش مصنوعی شلوغ هستند؛ لطفاً چند ثانیه دیگر دوباره پیام بدهید."


async def start_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user_id = update.effective_user.id
    user_histories[user_id].clear()
    welcome_text = (
        f"سلام! 👋\n"
        f"من دستیار هوش مصنوعی <b>{html.escape(BRAND_NAME)}</b> هستم.\n\n"
        "هر سؤال متنی، پیام فورواردی یا عکسی داری بفرست تا سریع بررسی و راهنماییت کنم.\n"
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
        vision_flag = "Vision ✅" if p.get("supports_vision") else "فقط متن"
        line = f"• {p['name']} ({vision_flag}) [{p['key_info']}]:\n  فعال: {', '.join(active) or 'ندارد'}"
        if skipped:
            line += f"\n  حذف‌شده (404): {', '.join(skipped)}"
        lines.append(line)

    provider_summary = "\n".join(lines) if lines else "هیچ سرویسی فعال نیست"
    errors_text = "\n".join(f"• {e}" for e in last_errors[-6:]) if last_errors else "خطایی ثبت نشده است."
    msg = (
        f"<b>وضعیت سرویس‌ها و کلیدها:</b>\n{html.escape(provider_summary)}\n\n"
        f"<b>آخرین پاسخ موفق:</b>\n{html.escape(last_success_info)}\n\n"
        f"<b>آخرین خطاها:</b>\n<code>{html.escape(errors_text)}</code>"
    )
    await update.message.reply_text(msg, parse_mode=ParseMode.HTML)


async def handle_message(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    prompt_text, image_data_url = await extract_message_payload(update)
    if not prompt_text:
        return

    user_id = update.effective_user.id

    try:
        await context.bot.send_chat_action(
            chat_id=update.effective_chat.id, action=ChatAction.TYPING
        )
    except TelegramError:
        pass

    status_message = await update.message.reply_text("⏳")

    try:
        reply = await generate_ai_reply(user_id, prompt_text, image_data_url, status_message)
        await safe_edit_or_send(status_message, reply, update)
    except Exception as exc:
        logger.exception("خطای پیش‌بینی‌نشده در پردازش پیام: %s", exc)
        await safe_edit_or_send(
            status_message,
            "خطای موقتی در پردازش پیام رخ داد؛ لطفاً یک‌بار دیگر ارسال کنید.",
            update,
        )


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

    supported_filters = (
        (filters.TEXT | filters.PHOTO | filters.CAPTION | filters.Document.IMAGE)
        & ~filters.COMMAND
    )
    app.add_handler(MessageHandler(supported_filters, handle_message))

    logger.info(
        "ربات %s با %d ارائه‌دهنده فعال (%s) اجرا شد.",
        BRAND_NAME,
        len(PROVIDERS),
        ", ".join(p["name"] for p in PROVIDERS),
    )
    app.run_polling(drop_pending_updates=True)


if __name__ == "__main__":
    main()
