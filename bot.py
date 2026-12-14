import asyncio
import base64
import datetime
import html
import io
import logging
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
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Message, Update
from telegram.constants import ChatAction, ParseMode
from telegram.error import BadRequest, TelegramError
from telegram.ext import (
    ApplicationBuilder,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

from config import (
    ADMIN_USER_ID,
    BLAZE_API_KEY,
    BRAND_NAME,
    CLOUDFLARE_ACCOUNT_ID,
    CLOUDFLARE_API_TOKEN,
    DAILY_IMAGE_LIMIT,
    DAILY_MUSIC_LIMIT,
    HF_TOKEN,
    MAX_AUDIO_BYTES,
    MAX_HISTORY,
    MAX_IMAGE_BYTES,
    PROVIDERS,
    STREAM_EDIT_INTERVAL,
    SYSTEM_PROMPT,
    TELEGRAM_BOT_TOKEN,
    mask_key,
)
from services.audio import generate_persian_voice, transcribe_voice
from services.media import edit_image, generate_image, generate_music
from services.router import route_intent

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

user_histories: dict[int, deque] = defaultdict(lambda: deque(maxlen=MAX_HISTORY))
disabled_models: set[tuple[str, str]] = set()
last_errors: list[str] = []
last_success_info: str = "هنوز پاسخ موفقی ثبت نشده است."

# کنترل سهمیه روزانه کاربران: (user_id, feature, YYYY-MM-DD) -> count
daily_usage: dict[tuple[int, str, str], int] = defaultdict(int)
# کش کوتاه آخرین پاسخ‌های ربات برای دکمه «شنیدن این پاسخ با ویس»
tts_reply_cache: dict[tuple[int, int], str] = {}


def check_and_increment_quota(user_id: int, feature: str, limit: int) -> tuple[bool, int]:
    """بررسی و ثبت سهمیه روزانه کاربر (مدیر ربات از محدودیت معاف است)"""
    if ADMIN_USER_ID and user_id == ADMIN_USER_ID:
        return True, 999
    today = datetime.date.today().isoformat()
    key = (user_id, feature, today)
    if daily_usage[key] >= limit:
        return False, 0
    daily_usage[key] += 1
    return True, limit - daily_usage[key]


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


async def safe_edit_or_send(
    message: Message,
    raw_text: str,
    update: Update,
    add_tts_button: bool = False,
) -> None:
    text = (raw_text or "").strip()
    if not text:
        text = "پاسخ معتبری دریافت نشد؛ لطفاً دوباره ارسال کنید."

    chunks = split_text_smart(text, max_len=3600)
    sent_msg = message

    for idx, chunk in enumerate(chunks):
        formatted = markdown_to_telegram_html(chunk)
        is_last = idx == len(chunks) - 1
        markup = (
            InlineKeyboardMarkup(
                [[InlineKeyboardButton("🔊 شنیدن این پاسخ با ویس", callback_data="tts_this")]]
            )
            if (add_tts_button and is_last and len(text) <= 1800)
            else None
        )

        if idx == 0:
            try:
                sent_msg = await message.edit_text(
                    formatted, parse_mode=ParseMode.HTML, reply_markup=markup
                )
            except BadRequest:
                try:
                    sent_msg = await message.edit_text(chunk, reply_markup=markup)
                except TelegramError:
                    sent_msg = await update.message.reply_text(chunk, reply_markup=markup)
            except TelegramError:
                try:
                    sent_msg = await update.message.reply_text(
                        formatted, parse_mode=ParseMode.HTML, reply_markup=markup
                    )
                except TelegramError:
                    sent_msg = await update.message.reply_text(chunk, reply_markup=markup)
        else:
            try:
                sent_msg = await update.message.reply_text(
                    formatted, parse_mode=ParseMode.HTML, reply_markup=markup
                )
            except BadRequest:
                sent_msg = await update.message.reply_text(chunk, reply_markup=markup)

    if add_tts_button and sent_msg and len(text) <= 1800:
        if len(tts_reply_cache) > 200:
            tts_reply_cache.clear()
        tts_reply_cache[(sent_msg.chat_id, sent_msg.message_id)] = text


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


def get_audio_source(msg: Message | None):
    """استخراج شیء ویس یا فایل صوتی از پیام"""
    if not msg:
        return None, None, None
    if msg.voice and (msg.voice.file_size or 0) <= MAX_AUDIO_BYTES:
        return msg.voice, "voice.ogg", msg.voice.mime_type or "audio/ogg"
    if msg.audio and (msg.audio.file_size or 0) <= MAX_AUDIO_BYTES:
        fname = msg.audio.file_name or "audio.mp3"
        return msg.audio, fname, msg.audio.mime_type or "audio/mpeg"
    return None, None, None


async def download_tg_bytes(file_obj) -> bytes:
    """دانلود فایل تلگرام مستقیماً در حافظه رم"""
    tg_file = await file_obj.get_file()
    buf = io.BytesIO()
    await tg_file.download_to_memory(out=buf)
    return buf.getvalue()


def get_model_timeout(model: str, has_image: bool) -> float:
    """تعیین سقف زمانی منطقی بر اساس نوع مدل و داشتن یا نداشتن تصویر"""
    if "hydrogen" in model or "pro" in model:
        return 35.0 if has_image else 25.0
    return 20.0 if has_image else 15.0


async def call_model(
    client: AsyncOpenAI,
    model: str,
    messages: list[dict],
    status_message: Message,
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
    status_message: Message,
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
    user_histories[update.effective_user.id].clear()
    welcome_text = (
        f"سلام! 👋\n"
        f"من دستیار هوش مصنوعی چندرسانه‌ای <b>{html.escape(BRAND_NAME)}</b> هستم.\n\n"
        "کارهایی که می‌تونی همین الان از من بخوای:\n"
        "• 💬 <b>گفت‌وگو و تحلیل تصویر:</b> هر سؤال متنی، پیام فورواردی یا عکسی بفرست.\n"
        "• 🎤 <b>درک ویس:</b> ویس بفرست تا بفهمم و جواب بدم (حتی با ریپلای ویس روی عکس!).\n"
        "• 🎨 <b>ساخت و ادیت عکس:</b> بگو چی طراحی کنم یا روی عکست ریپلای کن و تغییر مورد نظرت رو بگو.\n"
        "• 🔊 <b>تولید ویس فارسی:</b> بنویس «این متنو برام بخون» یا دکمه زیر پیام‌ها رو بزن.\n"
        "• 🎵 <b>ساخت موزیک:</b> سبک و فضای آهنگ مورد نظرت رو بگو.\n\n"
        "برای شروع گفت‌وگوی تازه از /reset استفاده کن."
    )
    await update.message.reply_text(welcome_text, parse_mode=ParseMode.HTML)


async def reset_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user_histories[update.effective_user.id].clear()
    await update.message.reply_text("حافظه گفت‌وگو پاک شد. بفرما، از کجا شروع کنیم؟")


async def debug_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """نمایش وضعیت کلیدها، سرویس‌های چندرسانه‌ای و آخرین خطاها (مخصوص مدیر)"""
    if ADMIN_USER_ID and update.effective_user.id != ADMIN_USER_ID:
        await update.message.reply_text("⛔ این دستور فقط برای مدیر ربات فعال است.")
        return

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
    cf_status = "✅ فعال" if (CLOUDFLARE_ACCOUNT_ID and CLOUDFLARE_API_TOKEN) else "❌ غیرفعال"
    hf_status = f"✅ فعال [{mask_key(HF_TOKEN)}]" if HF_TOKEN else "❌ غیرفعال"
    blaze_status = f"✅ فعال [{mask_key(BLAZE_API_KEY)}]" if BLAZE_API_KEY else "⚪ تنظیم نشده"

    errors_text = (
        "\n".join(f"• {e}" for e in last_errors[-6:])
        if last_errors
        else "خطایی ثبت نشده است."
    )
    msg = (
        f"<b>سرویس‌های چت و ویژن:</b>\n{html.escape(provider_summary)}\n\n"
        f"<b>سرویس‌های چندرسانه‌ای:</b>\n"
        f"• Cloudflare Image/Edit: {cf_status}\n"
        f"• BlazeAPI Failover: {blaze_status}\n"
        f"• HuggingFace Music: {hf_status}\n\n"
        f"<b>آخرین پاسخ موفق:</b>\n{html.escape(last_success_info)}\n\n"
        f"<b>آخرین خطاها:</b>\n<code>{html.escape(errors_text)}</code>"
    )
    await update.message.reply_text(msg, parse_mode=ParseMode.HTML)


async def tts_callback_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """تبدیل پاسخ متنی ربات به ویس فارسی با کلیک روی دکمه شیشه‌ای"""
    query = update.callback_query
    await query.answer("در حال تولید ویس فارسی... 🎙")

    key = (query.message.chat_id, query.message.message_id)
    text = tts_reply_cache.get(key) or (query.message.text or "")
    if not text.strip():
        return

    try:
        await context.bot.send_chat_action(
            chat_id=query.message.chat_id, action=ChatAction.RECORD_VOICE
        )
        ogg_bytes, _ = await generate_persian_voice(text, gender="female")
        await query.message.reply_voice(voice=io.BytesIO(ogg_bytes))
    except Exception as exc:
        logger.error("خطا در دکمه ویس: %s", exc)
        await query.message.reply_text("تولید ویس با خطا مواجه شد؛ لطفاً دوباره امتحان کن.")


async def handle_message(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    global last_success_info
    msg = update.message
    if not msg:
        return

    user_id = update.effective_user.id
    chat_id = update.effective_chat.id

    # ۱. استخراج تصویر از پیام فعلی یا پیام ریپلای‌شده
    img_bytes_list: list[bytes] = []
    img_mime = "image/jpeg"

    img_obj, mime1 = get_image_source(msg)
    if img_obj:
        try:
            img_bytes_list.append(await download_tg_bytes(img_obj))
            img_mime = mime1 or "image/jpeg"
        except Exception as exc:
            logger.warning("خطا در دانلود تصویر پیام فعلی: %s", exc)

    replied = msg.reply_to_message
    replied_text = ""
    if replied:
        replied_text = (replied.text or replied.caption or "").strip()
        rep_img_obj, mime2 = get_image_source(replied)
        if rep_img_obj:
            try:
                img_bytes_list.append(await download_tg_bytes(rep_img_obj))
                if not img_obj:
                    img_mime = mime2 or "image/jpeg"
            except Exception as exc:
                logger.warning("خطا در دانلود تصویر پیام ریپلای‌شده: %s", exc)

    # ۲. استخراج ویس یا متن
    audio_obj, audio_fname, audio_mime = get_audio_source(msg)
    current_text = (msg.text or msg.caption or "").strip()
    is_forwarded = getattr(msg, "forward_origin", None) is not None

    status_message = await msg.reply_text("⏳")

    try:
        # تبدیل ویس به متن در صورت ارسال پیام صوتی
        if audio_obj:
            await context.bot.send_chat_action(chat_id=chat_id, action=ChatAction.TYPING)
            await status_message.edit_text("🎧 در حال گوش دادن به ویس...")
            raw_audio = await download_tg_bytes(audio_obj)
            transcribed = await transcribe_voice(raw_audio, audio_fname, audio_mime)
            current_text = f"{current_text}\n{transcribed}".strip() if current_text else transcribed

        if not current_text and not img_bytes_list:
            await status_message.delete()
            return

        # ۳. مسیریابی هوشمند درخواست (Intent Routing)
        route_input = current_text or "لطفاً این تصویر را بررسی و تحلیل کن."
        route = await route_intent(route_input, has_image=bool(img_bytes_list))
        intent = route["intent"]
        payload = route["payload"]

        # --- مسیر A: تولید عکس (Text-to-Image) ---
        if intent == "generate_image":
            ok, _ = check_and_increment_quota(user_id, "image", DAILY_IMAGE_LIMIT)
            if not ok:
                await status_message.edit_text(
                    f"⚠️ سهمیه روزانه تولید عکس شما ({DAILY_IMAGE_LIMIT} عدد) به پایان رسیده است."
                )
                return

            await context.bot.send_chat_action(chat_id=chat_id, action=ChatAction.UPLOAD_PHOTO)
            await status_message.edit_text("🎨 در حال طراحی تصویر شما...")
            img_out, _, engine = await generate_image(payload)
            last_success_info = f"Image Gen ({engine})"
            await msg.reply_photo(
                photo=io.BytesIO(img_out),
                caption=f"✨ تصویر آماده شد! ({BRAND_NAME})",
            )
            await status_message.delete()
            return

        # --- مسیر B: ویرایش عکس (Image-to-Image) ---
        if intent == "edit_image" and img_bytes_list:
            ok, _ = check_and_increment_quota(user_id, "image", DAILY_IMAGE_LIMIT)
            if not ok:
                await status_message.edit_text(
                    f"⚠️ سهمیه روزانه پردازش تصویر شما ({DAILY_IMAGE_LIMIT} عدد) به پایان رسیده است."
                )
                return

            await context.bot.send_chat_action(chat_id=chat_id, action=ChatAction.UPLOAD_PHOTO)
            await status_message.edit_text("🪄 در حال ویرایش تصویر...")
            img_out, _, engine = await edit_image(payload, img_bytes_list)
            last_success_info = f"Image Edit ({engine})"
            await msg.reply_photo(
                photo=io.BytesIO(img_out),
                caption=f"✨ ویرایش انجام شد! ({BRAND_NAME})",
            )
            await status_message.delete()
            return

        # --- مسیر C: تولید ویس فارسی (TTS) ---
        if intent == "tts":
            await context.bot.send_chat_action(chat_id=chat_id, action=ChatAction.RECORD_VOICE)
            await status_message.edit_text("🎙 در حال ضبط ویس فارسی...")
            # اگر کاربر روی متنی ریپلای کرده و دستور کوتاهی مثل «اینو بخون» داده، متن ریپلای‌شده را می‌خوانیم
            if replied_text and (not payload or len(current_text) <= 35):
                tts_text = replied_text
            else:
                tts_text = payload or replied_text or current_text

            ogg_bytes, engine = await generate_persian_voice(
                tts_text, gender=route["voice_gender"]
            )
            last_success_info = f"TTS ({engine})"
            await msg.reply_voice(voice=io.BytesIO(ogg_bytes))
            await status_message.delete()
            return

        # --- مسیر D: تولید موزیک (Text-to-Music) ---
        if intent == "music":
            ok, _ = check_and_increment_quota(user_id, "music", DAILY_MUSIC_LIMIT)
            if not ok:
                await status_message.edit_text(
                    f"⚠️ سهمیه روزانه ساخت موزیک شما ({DAILY_MUSIC_LIMIT} قطعه) به پایان رسیده است."
                )
                return

            await context.bot.send_chat_action(chat_id=chat_id, action=ChatAction.UPLOAD_AUDIO)
            await status_message.edit_text(
                "🎵 در حال ساخت موزیک (حدود ۳۰ تا ۹۰ ثانیه زمان می‌برد)..."
            )
            music_bytes, tags = await generate_music(
                payload, route["music_style"], route["lyrics"]
            )
            last_success_info = "Music (HF ACE-Step)"
            await msg.reply_audio(
                audio=io.BytesIO(music_bytes),
                filename="octa_music.wav",
                title=f"موزیک اختصاصی {BRAND_NAME}",
                caption=f"🎵 سبک: {tags[:120]}",
            )
            await status_message.delete()
            return

        # --- مسیر E: چت، پیام فورواردی و تحلیل تصویر ---
        await context.bot.send_chat_action(chat_id=chat_id, action=ChatAction.TYPING)

        if replied and replied_text and current_text:
            final_prompt = (
                f"متن/کپشن پیامی که کاربر به آن ریپلای کرده:\n«{replied_text}»\n\n"
                f"درخواست کاربر:\n{current_text}"
            )
        elif is_forwarded and current_text:
            prefix = (
                "پیام فورواردی همراه با تصویر و متن/کپشن زیر:"
                if img_bytes_list
                else "کاربر این پیام را فوروارد کرده است (آن را بررسی، تحلیل یا پاسخ بده):"
            )
            final_prompt = f"{prefix}\n{current_text}"
        elif current_text:
            final_prompt = current_text
        else:
            final_prompt = "لطفاً این تصویر را بررسی و تحلیل کن."

        image_data_url = None
        if img_bytes_list:
            b64_img = base64.b64encode(img_bytes_list[0]).decode("utf-8")
            image_data_url = f"data:{img_mime};base64,{b64_img}"

        reply = await generate_ai_reply(user_id, final_prompt, image_data_url, status_message)
        await safe_edit_or_send(status_message, reply, update, add_tts_button=True)

    except Exception as exc:
        logger.exception("خطای پیش‌بینی‌نشده در پردازش پیام: %s", exc)
        await safe_edit_or_send(
            status_message,
            f"⚠️ در انجام این درخواست خطایی رخ داد:\n{str(exc)[:160]}",
            update,
        )


def main() -> None:
    if not TELEGRAM_BOT_TOKEN:
        raise RuntimeError("متغیر TELEGRAM_BOT_TOKEN تعریف نشده است.")
    if not PROVIDERS:
        logger.error("هیچ کلید API برای چت تعریف نشده است!")

    app = (
        ApplicationBuilder()
        .token(TELEGRAM_BOT_TOKEN)
        .concurrent_updates(True)
        .build()
    )
    app.add_handler(CommandHandler("start", start_command))
    app.add_handler(CommandHandler("reset", reset_command))
    app.add_handler(CommandHandler("debug", debug_command))
    app.add_handler(CallbackQueryHandler(tts_callback_handler, pattern="^tts_this$"))

    supported_filters = (
        (
            filters.TEXT
            | filters.PHOTO
            | filters.CAPTION
            | filters.Document.IMAGE
            | filters.VOICE
            | filters.AUDIO
        )
        & ~filters.COMMAND
    )
    app.add_handler(MessageHandler(supported_filters, handle_message))

    logger.info(
        "ربات چندرسانه‌ای %s با %d ارائه‌دهنده چت (%s) اجرا شد.",
        BRAND_NAME,
        len(PROVIDERS),
        ", ".join(p["name"] for p in PROVIDERS),
    )
    app.run_polling(drop_pending_updates=True)


if __name__ == "__main__":
    main()
