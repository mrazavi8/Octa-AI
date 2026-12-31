from __future__ import annotations

import asyncio
import html
import inspect
import io
import logging
import re
import time
from collections import deque

import httpx
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Message, Update
from telegram.constants import ChatAction, ParseMode
from telegram.error import BadRequest, NetworkError, TelegramError, TimedOut

from config import (
    ADMIN_USER_ID,
    BRAND_NAME,
    MAX_AUDIO_BYTES,
    MAX_IMAGE_BYTES,
    TELEGRAM_BOT_TOKEN,
)
from handlers.state import MAX_TTS_REPLY_CACHE, bot_state, lru_put
from services.storage import get_user_history_lock, save_user_history

logger = logging.getLogger(__name__)

# کش پاسخ‌های کانونیکال (فاز 3)؛ اگر ماژول در ریپازیتوری نباشد ربات بدون کش بالا می‌آید.
try:
    from services.qa_cache import (
        close_qa_cache_http,
        get_qa_cache_status,
        lookup_canonical_qa,
        record_tts_demand,
    )
except ImportError:
    logger.exception("services.qa_cache بارگذاری نشد؛ ربات بدون کش Q&A اجرا می‌شود.")

    async def close_qa_cache_http() -> None:
        pass

    def get_qa_cache_status() -> str:
        return "❌ ماژول services.qa_cache بارگذاری نشده"

    def lookup_canonical_qa(text: str) -> None:
        return None

    async def record_tts_demand(text: str) -> None:
        pass


MAX_VIDEO_RECOGNIZE_BYTES = 20 * 1024 * 1024

_CASUAL_PHRASES = (
    r"سلام", r"سلوم", r"سلامتی", r"علیکم(?:\s+السلام)?", r"درود",
    r"صبح\s*بخیر", r"ظهر\s*بخیر", r"عصر\s*بخیر", r"شب\s*بخیر", r"وقت\s*بخیر", r"خسته\s*نباش(?:ی|ید)",
    r"خوب(?:ی|ین|ید)", r"خوش(?:ی|ید)", r"چطور(?:ی|ین|ید)", r"حالت(?:ون)?\s*چطوره",
    r"چه\s*خبر(?:ا)?", r"چخبر(?:ا)?", r"اوضاع\s*چطوره", r"هست(?:ی|ین|ید)", r"بیدار(?:ی|ین|ید)", r"اینجای(?:ی|ید)",
    r"مرسی", r"ممنون(?:م)?", r"متشکر(?:م)?", r"تشکر", r"سپاس(?:گزارم)?",
    r"دمت\s*گرم", r"دستت\s*درد\s*نکنه", r"قربونت", r"فدات", r"عالی(?:ه|\s*بود)?", r"ایول", r"آفرین", r"باریکلا",
    r"خداحافظ", r"خدانگهدار", r"بای(?:\s*بای)?", r"فعلا", r"شب\s*خوش", r"روز\s*خوش",
    r"تست", r"test", r"ping", r"الو", r"های", r"هی", r"هلو",
    r"hi", r"hello", r"hey", r"salam", r"dorood", r"good\s*(?:morning|afternoon|evening|night)",
    r"how\s*are\s*you", r"what'?s\s*up", r"sup", r"thanks?", r"thank\s*you", r"thx", r"bye", r"goodbye",
    r"عزیزم", r"رفیق", r"دوست\s*عزیز", r"ربات", r"هوش\s*مصنوعی", r"اکتا",
)
_CASUAL_UNIT = f"(?:{'|'.join(_CASUAL_PHRASES)})"
SIMPLE_CASUAL_RE = re.compile(
    rf"^{_CASUAL_UNIT}(?:(?:\s+و\s+|\s+){_CASUAL_UNIT}){{0,3}}$",
    re.IGNORECASE,
)
PURE_EMOJI_RE = re.compile(r"^[\s\U0001F300-\U0001FAFF\u2600-\u27BF\uFE0F\u200D]+$")
STRIP_PUNCT_RE = re.compile(r"[؟?!.,،؛:…~_\-()\[\]«»\"'❤️🙏👋😊🌹🔥👍👌]+")

MODEL_IDENTITY_RE = re.compile(
    r"^(?:"
    r"(?:تو\s+|شما\s+)?(?:چه|کدوم|کدام)\s*(?:مدل|مدلی|ورژن|نسخه|موتور|هوش\s*مصنوعی)(?:\s*(?:ای|ی|هستی|هستید|داری|دارید))?"
    r"|(?:اسم|نام|نسخه|ورژن|نوع)\s*(?:مدل|هوش\s*مصنوعی|موتور)(?:ت|تون|تو|شما)?\s*(?:چیه|چیست|کدومه|کدام\s*است)"
    r"|مدل(?:ت|تون)\s*(?:چیه|چیست|کدومه|کدامه)"
    r"|(?:تو\s+|شما\s+)?(?:از\s+چه|با\s+چه|بر\s*پایه\s*چه|روی\s*چه)\s*(?:مدل|مدلی|هوش\s*مصنوعی|موتوری)\s*(?:کار\s*میکنی|استفاده\s*میکنی|هستی|ساخته\s*شدی|ساخته\s*شده\s*ای)"
    r"|(?:تو\s+|شما\s+)?(?:کی|چی)\s*(?:هستی|هستید)"
    r"|(?:سازنده|سازندت|سازنده\s*ات|طراح)\s*(?:تو\s+|شما\s+)?(?:کیه|کیست|چه\s*کسی\s*است)"
    r"|کی\s*(?:تورو|تو\s*رو|شما\s*رو)\s*ساخته"
    r"|(?:what|which)\s+(?:ai\s+)?model\s+are\s+you"
    r"|who\s+(?:made|created|built)\s+you"
    r")$",
    re.IGNORECASE,
)

_TRANSLATE_REPLY_CMD_RE = re.compile(
    r"^(?:(?:لطفا|لطفاً)\s+)?(?:(?:این|اینو|اینرو|این رو)\s+)?"
    r"(?:ترجمه(?:\s*(?:اش|ش))?(?:\s*کن(?:ید)?)?|ترجمش(?:\s*کن(?:ید)?)?|translate(?:\s+(?:this|it))?)"
    r"(?:\s+(?:لطفا|لطفاً))?$",
    re.IGNORECASE,
)

_INTERNAL_MODEL_LEAK_RE = re.compile(
    r"\b(?:gpt-?6\.2-?astra|gemini-?4-?argon|gemini-?3\.8-?flash|gemini-?2\.5-?flash|gemini-?flash-?latest|"
    r"deepseek-?v4\.1-?flash|claude-?haiku-?5\.5|qwen/?qwen3\.8-?27b|llama-?3\.3-?70b(?:-?versatile)?|"
    r"openai/?gpt-?oss-?(?:20b|120b)|tooken\.?club)\b",
    re.IGNORECASE,
)

_TECH_LEAK_RE = re.compile(
    r"(?:https?://|tooken|groq|gemini|openai|cloudflare|blaze|fish\s*audio|huggingface|gradio|"
    r"upstash|redis|railway|shazam|serper|ffmpeg|traceback|exception|timed?\s*out|status\s*code|"
    r"\b(?:401|402|403|404|429|500|502|503|504)\b)",
    re.IGNORECASE,
)
_PERSIAN_CHAR_RE = re.compile(r"[\u0600-\u06FF]")


async def _maybe_await(value):
    return await value if inspect.isawaitable(value) else value


def _is_admin(user_id: int | None) -> bool:
    return bool(ADMIN_USER_ID and user_id and user_id == ADMIN_USER_ID)


def _format_user_error(user_id: int | None, exc: Exception, fallback_fa: str) -> str:
    """نمایش جزئیات خطا فقط برای مدیر و محافظت از هویت برند در برابر کاربران عادی"""
    raw = str(exc).strip()
    if _is_admin(user_id):
        return f"⚠️ {raw[:220]}" if raw else f"⚠️ {fallback_fa}"
    if raw and _PERSIAN_CHAR_RE.search(raw) and not _TECH_LEAK_RE.search(raw) and len(raw) <= 220:
        return raw if raw.startswith(("⚠️", "⏳", "❌", "🎧")) else f"⚠️ {raw}"
    return f"⚠️ {fallback_fa}"


def _normalize_persian(text: str) -> str:
    norm = (text or "").strip().replace("ي", "ی").replace("ك", "ک").replace("\u200c", " ")
    norm = STRIP_PUNCT_RE.sub(" ", norm)
    return re.sub(r"\s+", " ", norm).strip()


def is_model_identity_question(
    text: str,
    has_image: bool,
    has_reply: bool,
    is_forwarded: bool,
) -> bool:
    if has_image or has_reply or is_forwarded:
        return False
    norm = _normalize_persian(text)
    if not norm or len(norm) > 65 or len(norm.split()) > 9:
        return False
    return bool(MODEL_IDENTITY_RE.fullmatch(norm))


def _sanitize_model_leak(text: str) -> str:
    if not text:
        return text
    return _INTERNAL_MODEL_LEAK_RE.sub(f"مدل اختصاصی {BRAND_NAME}", text)


def is_simple_casual_message(
    text: str,
    has_image: bool,
    has_reply: bool,
    is_forwarded: bool,
) -> bool:
    if has_image or has_reply or is_forwarded:
        return False
    raw = (text or "").strip()
    if not raw or len(raw) > 55:
        return False
    if PURE_EMOJI_RE.fullmatch(raw):
        return True

    norm = _normalize_persian(raw)
    if not norm or len(norm) > 45 or len(norm.split()) > 6:
        return False
    return bool(SIMPLE_CASUAL_RE.fullmatch(norm))


def _get_draft_http() -> httpx.AsyncClient:
    loop_id = id(asyncio.get_running_loop())
    if (
        bot_state.draft_http is None
        or bot_state.draft_http.is_closed
        or bot_state.draft_http_loop_id != loop_id
    ):
        bot_state.draft_http = httpx.AsyncClient(
            timeout=httpx.Timeout(10.0, connect=5.0),
            limits=httpx.Limits(max_keepalive_connections=20, max_connections=40),
        )
        bot_state.draft_http_loop_id = loop_id
    return bot_state.draft_http


async def send_message_draft(chat_id: int, draft_id: int, text: str) -> bool:
    if not TELEGRAM_BOT_TOKEN or not text:
        return False
    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessageDraft"
    payload = {
        "chat_id": chat_id,
        "draft_id": draft_id,
        "text": text[:4096],
    }
    try:
        resp = await _get_draft_http().post(url, json=payload)
        if resp.status_code == 200:
            data = resp.json()
            if data.get("ok"):
                return True
            logger.warning("sendMessageDraft rejected: %s", data.get("description"))
            return False
        logger.warning("sendMessageDraft HTTP %d: %s", resp.status_code, resp.text[:120])
        return False
    except Exception as exc:
        logger.warning("sendMessageDraft error: %s", exc)
        return False


def _consume_task_exc(task: asyncio.Task) -> None:
    if not task.cancelled():
        task.exception()


def _fire_and_forget(coro) -> None:
    task = asyncio.create_task(coro)
    bot_state.background_tasks.add(task)
    task.add_done_callback(bot_state.background_tasks.discard)
    task.add_done_callback(_consume_task_exc)


async def _lookup_canonical_qa_safe(text: str) -> dict | None:
    """خطا یا داده ناقص در کش هرگز نباید مسیر اصلی چت را متوقف کند."""
    try:
        hit = await _maybe_await(lookup_canonical_qa(text))
    except Exception as exc:
        logger.warning("خطا در کش Q&A: %s", exc)
        return None
    if isinstance(hit, dict) and str(hit.get("a") or "").strip():
        return hit
    return None


async def _record_history_turn(
    user_id: int, history: deque, user_content: str, assistant_content: str
) -> None:
    """ثبت ایمن هر نوبت گفت‌وگو بدون تداخل هم‌زمانی روی deque و ذخیره در Redis"""
    async with get_user_history_lock(user_id):
        history.append({"role": "user", "content": user_content})
        history.append({"role": "assistant", "content": assistant_content})
        snapshot = list(history)
    _fire_and_forget(save_user_history(user_id, snapshot))


async def _tg_retry(coro_factory, retries: int = 3):
    last_exc = None
    for attempt in range(retries):
        try:
            return await coro_factory()
        except BadRequest:
            # در PTB کلاس BadRequest زیرمجموعه NetworkError است، ولی تکرارش بی‌فایده است
            raise
        except (NetworkError, TimedOut) as exc:
            last_exc = exc
            logger.warning(
                "خطای موقت ارتباط با تلگرام (تلاش %d از %d): %s",
                attempt + 1,
                retries,
                exc,
            )
            if attempt < retries - 1:
                await asyncio.sleep(1.5 * (attempt + 1))
    raise last_exc


async def _safe_status(msg: Message | None, text: str) -> None:
    if not msg:
        return
    try:
        await msg.edit_text(text)
    except TelegramError:
        pass


async def _safe_delete(msg: Message | None) -> None:
    if not msg:
        return
    try:
        await msg.delete()
    except TelegramError:
        pass


def markdown_to_telegram_html(text: str) -> str:
    code_blocks: list[str] = []
    inline_codes: list[str] = []

    def _save_code_block(match: re.Match) -> str:
        code = html.escape(match.group(2).strip("\n"))
        code_blocks.append(f"<pre><code>{code}</code></pre>")
        return f"\x00CB{len(code_blocks) - 1}\x00"

    text = re.sub(r"```([a-zA-Z0-9_+-]*)\n?(.*?)```", _save_code_block, text, flags=re.DOTALL)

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
    text = re.sub(r"\[([^\]]+)\]\((https?://[^\s)]+)\)", r'<a href="\2">\1</a>', text)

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
    message: Message | None,
    raw_text: str,
    update: Update,
    add_tts_button: bool = False,
) -> tuple[Message | None, bool]:
    text = (raw_text or "").strip() or "پاسخ معتبری دریافت نشد؛ لطفاً دوباره ارسال کنید."
    chunks = split_text_smart(text, max_len=3600)
    sent_msg = message
    orig_id = update.message.message_id if update.message else None
    has_tts_btn = bool(add_tts_button and len(text) <= 1800)

    for idx, chunk in enumerate(chunks):
        formatted = markdown_to_telegram_html(chunk)
        is_last = idx == len(chunks) - 1
        markup = (
            InlineKeyboardMarkup(
                [[InlineKeyboardButton("🔊 شنیدن این پاسخ با ویس", callback_data="tts_this")]]
            )
            if (has_tts_btn and is_last)
            else None
        )

        if idx == 0 and message is not None:
            try:
                sent_msg = await _tg_retry(
                    lambda f=formatted, m=markup: message.edit_text(
                        f, parse_mode=ParseMode.HTML, reply_markup=m
                    ),
                    retries=2,
                )
            except BadRequest:
                try:
                    sent_msg = await message.edit_text(chunk, reply_markup=markup)
                except TelegramError:
                    sent_msg = await update.message.reply_text(
                        chunk, reply_markup=markup, reply_to_message_id=orig_id
                    )
            except TelegramError:
                try:
                    sent_msg = await update.message.reply_text(
                        formatted,
                        parse_mode=ParseMode.HTML,
                        reply_markup=markup,
                        reply_to_message_id=orig_id,
                    )
                except TelegramError:
                    sent_msg = await update.message.reply_text(
                        chunk, reply_markup=markup, reply_to_message_id=orig_id
                    )
        else:
            try:
                sent_msg = await _tg_retry(
                    lambda f=formatted, m=markup: update.message.reply_text(
                        f,
                        parse_mode=ParseMode.HTML,
                        reply_markup=m,
                        reply_to_message_id=orig_id,
                    ),
                    retries=2,
                )
            except BadRequest:
                sent_msg = await update.message.reply_text(
                    chunk, reply_markup=markup, reply_to_message_id=orig_id
                )

    if has_tts_btn and sent_msg:
        lru_put(bot_state.tts_reply_cache, (sent_msg.chat_id, sent_msg.message_id), text, MAX_TTS_REPLY_CACHE)

    return sent_msg, has_tts_btn


def get_image_source(msg: Message | None):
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
    """برگرداندن (file_obj, filename, mime_type, too_big)"""
    if not msg:
        return None, None, None, False
    if msg.voice:
        too_big = (msg.voice.file_size or 0) > MAX_AUDIO_BYTES
        return (None if too_big else msg.voice), "voice.ogg", (msg.voice.mime_type or "audio/ogg"), too_big
    if msg.audio:
        too_big = (msg.audio.file_size or 0) > MAX_AUDIO_BYTES
        fname = msg.audio.file_name or "audio.mp3"
        return (None if too_big else msg.audio), fname, (msg.audio.mime_type or "audio/mpeg"), too_big
    return None, None, None, False


def get_video_source(msg: Message | None):
    if not msg:
        return None, None, False
    if msg.video:
        too_big = (msg.video.file_size or 0) > MAX_VIDEO_RECOGNIZE_BYTES
        return msg.video, ".mp4", too_big
    if msg.video_note:
        too_big = (msg.video_note.file_size or 0) > MAX_VIDEO_RECOGNIZE_BYTES
        return msg.video_note, ".mp4", too_big
    if msg.document and (msg.document.mime_type or "").startswith("video/"):
        too_big = (msg.document.file_size or 0) > MAX_VIDEO_RECOGNIZE_BYTES
        return msg.document, ".mp4", too_big
    return None, None, False


async def download_tg_bytes(file_obj) -> bytes:
    async def _dl() -> bytes:
        tg_file = await file_obj.get_file()
        buf = io.BytesIO()
        await tg_file.download_to_memory(out=buf)
        return buf.getvalue()

    return await _tg_retry(_dl, retries=3)


async def _live_action_indicator(
    bot,
    chat_id: int,
    stop_event: asyncio.Event,
    draft_stop_event: asyncio.Event,
    is_private: bool,
    chat_action: str,
    draft_label: str,
) -> None:
    draft_id: int | None = None
    if is_private:
        candidate_id = (int(time.time() * 1000) % 2_000_000_000) or 1
        if await send_message_draft(chat_id, candidate_id, f"{draft_label}..."):
            draft_id = candidate_id

    try:
        await bot.send_chat_action(chat_id=chat_id, action=chat_action)
    except TelegramError:
        pass

    last_action = time.monotonic()
    dots = (".", "..", "...")
    step = 0

    try:
        while not stop_event.is_set():
            try:
                await asyncio.wait_for(stop_event.wait(), timeout=1.0)
                break
            except asyncio.TimeoutError:
                pass

            now = time.monotonic()
            if now - last_action >= 4.0:
                try:
                    await bot.send_chat_action(chat_id=chat_id, action=chat_action)
                except TelegramError:
                    pass
                last_action = now

            if draft_id is not None and not draft_stop_event.is_set():
                step = (step + 1) % 3
                await send_message_draft(chat_id, draft_id, f"{draft_label}{dots[step]}")
    except asyncio.CancelledError:
        pass


async def _voice_recording_indicator(
    bot,
    chat_id: int,
    stop_event: asyncio.Event,
    draft_stop_event: asyncio.Event,
    is_private: bool,
) -> None:
    await _live_action_indicator(
        bot,
        chat_id,
        stop_event,
        draft_stop_event,
        is_private=is_private,
        chat_action=ChatAction.RECORD_VOICE,
        draft_label="🎙 در حال ضبط صدا",
    )


def _build_rtl_pagination_row(
    pages: list[list[dict]],
    page: int,
    next_cb: str,
    prev_cb: str,
    noop_cb: str,
) -> list[InlineKeyboardButton] | None:
    total_pages = len(pages)
    if total_pages <= 1:
        return None

    remaining_after = sum(len(p) for p in pages[page + 1 :])
    if page == 0:
        return [
            InlineKeyboardButton(f"◀️ {remaining_after} گوینده دیگر", callback_data=next_cb),
            InlineKeyboardButton(f"صفحه 1 از {total_pages}", callback_data=noop_cb),
        ]
    if page >= total_pages - 1:
        return [
            InlineKeyboardButton(f"صفحه {total_pages} از {total_pages}", callback_data=noop_cb),
            InlineKeyboardButton("صفحه قبل ▶️", callback_data=prev_cb),
        ]
    return [
        InlineKeyboardButton(f"◀️ بعدی ({len(pages[page + 1])})", callback_data=next_cb),
        InlineKeyboardButton(f"{page + 1} / {total_pages}", callback_data=noop_cb),
        InlineKeyboardButton("قبلی ▶️", callback_data=prev_cb),
    ]
