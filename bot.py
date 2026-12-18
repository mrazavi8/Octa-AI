import asyncio
import base64
import html
import io
import logging
import os
import re
import time
from collections import deque

import httpx
from openai import (
    APIConnectionError,
    APITimeoutError,
    AsyncOpenAI,
    AuthenticationError,
    NotFoundError,
    PermissionDeniedError,
    RateLimitError,
)
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, InputMediaPhoto, Message, MessageEntity, Update
from telegram.constants import ChatAction, ParseMode
from telegram.error import BadRequest, Forbidden, NetworkError, RetryAfter, TelegramError, TimedOut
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
    MAX_AUDIO_BYTES,
    MAX_HISTORY,
    MAX_IMAGE_BYTES,
    PROVIDERS,
    STREAM_EDIT_INTERVAL,
    SYSTEM_PROMPT,
    TELEGRAM_BOT_TOKEN,
    mask_key,
)
from services.audio import (
    generate_persian_voice,
    get_last_tts_error,
    get_tts_pool_status,
    transcribe_voice,
)
from services.image_search import get_image_search_status, search_and_download_images
from services.media import edit_image, generate_image
from services.music import generate_music, get_music_pool_status
from services.router import route_intent
from services.storage import (
    check_and_increment_quota,
    clear_user_history,
    get_all_users,
    get_storage_status,
    get_users_count,
    load_user_history,
    refund_quota,
    register_user,
    remove_user,
    save_user_history,
)

logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)
logger = logging.getLogger(__name__)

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

BOT_USERNAME = "@AIOctabot"
DRAFT_STREAM_INTERVAL = 0.25
MODEL_COOLDOWN_SECONDS = 900      # ۱۵ دقیقه استراحت برای مدل‌های تایم‌اوت یا شلوغ
AUTH_COOLDOWN_SECONDS = 3600      # ۱ ساعت استراحت برای خطای احراز هویت

# اولویت مسیر تخصصی (سؤالات اصلی) و مسیر سریع (احوالپرسی و تشکر)
CHAT_PROVIDER_ORDER = os.getenv("CHAT_PROVIDER_ORDER", "tooken,groq,gemini").strip().strip('"').strip("'")
FAST_CHAT_PROVIDER_ORDER = os.getenv("FAST_CHAT_PROVIDER_ORDER", "groq,gemini,tooken").strip().strip('"').strip("'")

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

_INTERNAL_MODEL_LEAK_RE = re.compile(
    r"\b(?:gpt-?6\.2-?astra|gemini-?4-?argon|gemini-?3\.8-?flash|gemini-?2\.5-?flash|gemini-?flash-?latest|"
    r"deepseek-?v4\.1-?flash|claude-?haiku-?5\.5|qwen/?qwen3\.8-?27b|openai/?gpt-?oss-?(?:20b|120b)|tooken\.?club)\b",
    re.IGNORECASE,
)

disabled_models: set[tuple[str, str]] = set()
model_cooldowns: dict[tuple[str, str], float] = {}
last_errors: list[str] = []
last_success_info: str = "هنوز پاسخ موفقی ثبت نشده است."

active_music_users: set[int] = set()
tts_reply_cache: dict[tuple[int, int], str] = {}
_broadcast_running: bool = False
_draft_http: httpx.AsyncClient | None = None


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


def _get_ordered_providers(is_fast: bool = False) -> list[dict]:
    raw_order = FAST_CHAT_PROVIDER_ORDER if is_fast else CHAT_PROVIDER_ORDER
    order_tokens = [t.strip().lower() for t in raw_order.split(",") if t.strip()]
    if not order_tokens:
        return list(PROVIDERS)

    def _rank(provider: dict) -> int:
        pname = provider["name"].lower()
        for idx, tok in enumerate(order_tokens):
            if tok in pname:
                return idx
        return len(order_tokens)

    return sorted(PROVIDERS, key=_rank)


def _get_models_for_provider(provider: dict, is_fast: bool = False) -> list[str]:
    models = list(provider["models"])
    if not is_fast:
        return models
    heavy_tags = ("argon", "astra", "pro", "opus", "sonnet", "r1", "o1", "o3", "120b")
    fast_list = [m for m in models if not any(t in m.lower() for t in heavy_tags)]
    slow_list = [m for m in models if any(t in m.lower() for t in heavy_tags)]
    return fast_list + slow_list


def _get_draft_http() -> httpx.AsyncClient:
    global _draft_http
    if _draft_http is None or _draft_http.is_closed:
        _draft_http = httpx.AsyncClient(
            timeout=httpx.Timeout(10.0, connect=5.0),
            limits=httpx.Limits(max_keepalive_connections=20, max_connections=40),
        )
    return _draft_http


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


def _fire_and_forget(coro) -> None:
    task = asyncio.create_task(coro)
    task.add_done_callback(lambda t: t.exception() if not t.cancelled() and t.exception() else None)


async def _tg_retry(coro_factory, retries: int = 3):
    last_exc = None
    for attempt in range(retries):
        try:
            return await coro_factory()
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
) -> None:
    text = (raw_text or "").strip() or "پاسخ معتبری دریافت نشد؛ لطفاً دوباره ارسال کنید."
    chunks = split_text_smart(text, max_len=3600)
    sent_msg = message
    orig_id = update.message.message_id if update.message else None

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

    if add_tts_button and sent_msg and len(text) <= 1800:
        if len(tts_reply_cache) > 200:
            tts_reply_cache.clear()
        tts_reply_cache[(sent_msg.chat_id, sent_msg.message_id)] = text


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
    if not msg:
        return None, None, None
    if msg.voice and (msg.voice.file_size or 0) <= MAX_AUDIO_BYTES:
        return msg.voice, "voice.ogg", msg.voice.mime_type or "audio/ogg"
    if msg.audio and (msg.audio.file_size or 0) <= MAX_AUDIO_BYTES:
        fname = msg.audio.file_name or "audio.mp3"
        return msg.audio, fname, msg.audio.mime_type or "audio/mpeg"
    return None, None, None


async def download_tg_bytes(file_obj) -> bytes:
    async def _dl() -> bytes:
        tg_file = await file_obj.get_file()
        buf = io.BytesIO()
        await tg_file.download_to_memory(out=buf)
        return buf.getvalue()

    return await _tg_retry(_dl, retries=3)


def get_model_timeouts(model: str, has_image: bool, is_fast: bool = False) -> tuple[float, float]:
    if is_fast:
        return (5.0, 12.0)
    low = model.lower()
    if any(k in low for k in ("pro", "argon", "astra", "claude")):
        return (14.0, 35.0) if has_image else (8.0, 26.0)
    return (11.0, 25.0) if has_image else (6.0, 18.0)


async def call_model(
    client: AsyncOpenAI,
    model: str,
    messages: list[dict],
    status_message: Message | None,
    has_image: bool,
    chat_id: int,
    draft_id: int | None = None,
    first_token_event: asyncio.Event | None = None,
    is_fast: bool = False,
) -> tuple[str, float]:
    first_tok_timeout, req_timeout = get_model_timeouts(model, has_image, is_fast)
    ttft = 0.0

    async def _run_stream() -> str:
        nonlocal ttft
        collected = ""
        last_edit = 0.0
        t0 = time.monotonic()

        stream = await asyncio.wait_for(
            client.chat.completions.create(
                model=model,
                messages=messages,
                temperature=0.6,
                stream=True,
                timeout=req_timeout,
            ),
            timeout=first_tok_timeout,
        )
        aiter = stream.__aiter__()
        try:
            while True:
                if not collected:
                    wait_left = first_tok_timeout - (time.monotonic() - t0)
                    if wait_left <= 0:
                        raise asyncio.TimeoutError(f"تایم‌اوت شروع پاسخ ({first_tok_timeout:.0f}s)")
                    step_timeout = wait_left
                else:
                    step_timeout = req_timeout

                try:
                    chunk = await asyncio.wait_for(aiter.__anext__(), timeout=step_timeout)
                except StopAsyncIteration:
                    break

                if not getattr(chunk, "choices", None):
                    continue
                delta_obj = chunk.choices[0].delta
                delta = getattr(delta_obj, "content", None) if delta_obj else None
                if not delta:
                    continue

                if not collected:
                    ttft = time.monotonic() - t0
                    if first_token_event and not first_token_event.is_set():
                        first_token_event.set()

                collected += delta
                now = time.monotonic()

                if draft_id is not None:
                    if (now - last_edit >= DRAFT_STREAM_INTERVAL or last_edit == 0.0) and len(collected) < 3950:
                        safe_preview = _sanitize_model_leak(collected).replace("**", "")
                        await send_message_draft(chat_id, draft_id, safe_preview)
                        last_edit = now
                elif status_message is not None:
                    if (
                        len(collected) >= 12
                        and now - last_edit >= STREAM_EDIT_INTERVAL
                        and len(collected) < 3900
                    ):
                        try:
                            safe_preview = _sanitize_model_leak(collected).replace("**", "")
                            await status_message.edit_text(safe_preview + " ▌")
                            last_edit = now
                        except TelegramError:
                            pass
        finally:
            close_fn = getattr(stream, "close", None)
            if callable(close_fn):
                try:
                    await close_fn()
                except Exception:
                    pass
        return _sanitize_model_leak(collected)

    try:
        stream_result = await asyncio.wait_for(_run_stream(), timeout=req_timeout + 10.0)
        if stream_result.strip():
            return stream_result, ttft
    except Exception as stream_exc:
        err_str = str(stream_exc)
        if isinstance(stream_exc, NON_RETRY_STREAM_ERRORS) or any(
            code in err_str for code in ("401", "403", "404", "429", "500", "502", "503", "504")
        ):
            raise

    t1 = time.monotonic()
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
        if first_token_event:
            first_token_event.set()
        return _sanitize_model_leak(content), (time.monotonic() - t1)
    raise RuntimeError("پاسخ خالی از سرور دریافت شد.")


async def generate_ai_reply(
    user_id: int,
    chat_id: int,
    prompt_text: str,
    image_data_url: str | None,
    status_message: Message | None,
    history: deque,
    draft_id: int | None = None,
    first_token_event: asyncio.Event | None = None,
    is_fast: bool = False,
) -> str:
    global last_errors, last_success_info
    has_image = image_data_url is not None
    use_fast = is_fast and not has_image
    ordered = _get_ordered_providers(is_fast=use_fast)
    if not ordered:
        return "⚠️ هیچ کلید API هوش مصنوعی در تنظیمات سرور تعریف نشده است."

    base_messages = [{"role": "system", "content": SYSTEM_PROMPT}] + list(history)
    current_errors: list[str] = []

    for ignore_cooldown in (False, True):
        tried_any = False
        now = time.monotonic()

        for provider in ordered:
            if has_image and not provider.get("supports_vision", False):
                continue

            user_message = (
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": prompt_text},
                        {"type": "image_url", "image_url": {"url": image_data_url}},
                    ],
                }
                if has_image
                else {"role": "user", "content": prompt_text}
            )
            messages = base_messages + [user_message]

            for model in _get_models_for_provider(provider, is_fast=use_fast):
                mkey = (provider["name"], model)
                if mkey in disabled_models:
                    continue
                if not ignore_cooldown and model_cooldowns.get(mkey, 0) > now:
                    continue

                tried_any = True
                start_time = time.monotonic()
                try:
                    reply, ttft = await call_model(
                        provider["client"],
                        model,
                        messages,
                        status_message,
                        has_image,
                        chat_id=chat_id,
                        draft_id=draft_id,
                        first_token_event=first_token_event,
                        is_fast=use_fast,
                    )
                    elapsed = time.monotonic() - start_time
                    model_cooldowns.pop(mkey, None)

                    history_entry = f"[تصویر پیوست‌شده]\n{prompt_text}" if has_image else prompt_text
                    history.append({"role": "user", "content": history_entry})
                    history.append({"role": "assistant", "content": reply})
                    _fire_and_forget(save_user_history(user_id, list(history)))

                    mode_tag = "Vision" if has_image else ("Fast" if use_fast else "Pro")
                    last_success_info = (
                        f"{provider['name']} ({model} - {mode_tag}) "
                        f"در {elapsed:.2f} ثانیه (شروع: {ttft:.2f}s)"
                    )
                    last_errors = current_errors
                    return reply
                except Exception as exc:
                    err_s = str(exc)
                    if isinstance(exc, NotFoundError) or "404" in err_s:
                        disabled_models.add(mkey)
                    elif isinstance(exc, (AuthenticationError, PermissionDeniedError)) or any(
                        c in err_s for c in ("401", "403")
                    ):
                        model_cooldowns[mkey] = time.monotonic() + AUTH_COOLDOWN_SECONDS
                    else:
                        model_cooldowns[mkey] = time.monotonic() + MODEL_COOLDOWN_SECONDS

                    short_err = f"{provider['name']} [{model}]: {type(exc).__name__} - {err_s[:140]}"
                    current_errors.append(short_err)
                    logger.warning("خطا در %s", short_err)

        if tried_any:
            break

    last_errors = current_errors
    return "الان سرورهای هوش مصنوعی شلوغ هستند؛ لطفاً چند ثانیه دیگر دوباره پیام بدهید."


async def start_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user_id = update.effective_user.id
    await clear_user_history(user_id)
    _fire_and_forget(register_user(user_id))

    welcome_text = (
        f"سلام! 👋\n"
        f"من دستیار هوش مصنوعی چندرسانه‌ای <b>{html.escape(BRAND_NAME)}</b> هستم.\n\n"
        "کارهایی که می‌تونی همین الان از من بخوای:\n"
        "• 💬 <b>گفت‌وگو و تحلیل تصویر:</b> هر سؤال متنی، پیام فورواردی یا عکسی بفرست.\n"
        "• 🔎 <b>جستجو و ارسال عکس واقعی:</b> عکس هر محصول، برند یا مدلی رو بخوای از گوگل برات پیدا می‌کنم و می‌فرستم.\n"
        "• 🎤 <b>درک ویس:</b> ویس بفرست تا بفهمم و جواب بدم (حتی با ریپلای ویس روی عکس!).\n"
        "• 🎨 <b>ساخت و ادیت عکس:</b> بگو چی طراحی کنم یا روی عکست ریپلای کن و تغییرش رو بگو.\n"
        "• 🔊 <b>تولید ویس فارسی:</b> بنویس «این متنو برام بخون» یا دکمه زیر پیام‌ها رو بزن.\n"
        f"• 🎵 <b>ساخت موزیک:</b> سبک و فضای آهنگ مورد نظرت رو بگو (سهمیه روزانه: {DAILY_MUSIC_LIMIT} آهنگ).\n\n"
        "برای شروع گفت‌وگوی تازه از /reset استفاده کن."
    )
    await _tg_retry(
        lambda: update.message.reply_text(
            welcome_text,
            parse_mode=ParseMode.HTML,
            reply_to_message_id=update.message.message_id,
        )
    )


async def reset_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user_id = update.effective_user.id
    await clear_user_history(user_id)
    _fire_and_forget(register_user(user_id))
    await _tg_retry(
        lambda: update.message.reply_text(
            "حافظه گفت‌وگو پاک شد. بفرما، از کجا شروع کنیم؟",
            reply_to_message_id=update.message.message_id,
        )
    )


async def debug_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if ADMIN_USER_ID and update.effective_user.id != ADMIN_USER_ID:
        await update.message.reply_text(
            "⛔ این دستور فقط برای مدیر ربات فعال است.",
            reply_to_message_id=update.message.message_id,
        )
        return

    now = time.monotonic()
    lines = []
    for p in _get_ordered_providers(is_fast=False):
        active = []
        cooling = []
        skipped = []
        for m in p["models"]:
            mkey = (p["name"], m)
            if mkey in disabled_models:
                skipped.append(m)
            elif model_cooldowns.get(mkey, 0) > now:
                rem_m = max(1, int((model_cooldowns[mkey] - now + 59) // 60))
                cooling.append(f"{m} ({rem_m}m)")
            else:
                active.append(m)

        vision_flag = "Vision ✅" if p.get("supports_vision") else "فقط متن"
        line = f"• {p['name']} ({vision_flag}) [{p['key_info']}]:\n  فعال: {', '.join(active) or 'ندارد'}"
        if cooling:
            line += f"\n  ⏳ استراحت موقت: {', '.join(cooling)}"
        if skipped:
            line += f"\n  حذف‌شده (404): {', '.join(skipped)}"
        lines.append(line)

    provider_summary = "\n".join(lines) if lines else "هیچ سرویسی فعال نیست"
    cf_status = "✅ فعال" if (CLOUDFLARE_ACCOUNT_ID and CLOUDFLARE_API_TOKEN) else "❌ غیرفعال"
    blaze_status = f"✅ فعال [{mask_key(BLAZE_API_KEY)}]" if BLAZE_API_KEY else "⚪ تنظیم نشده"
    hf_status = get_music_pool_status()
    tts_status = get_tts_pool_status()
    tts_err = get_last_tts_error()
    img_search_status = get_image_search_status()
    users_total = await get_users_count()
    storage_status = get_storage_status()

    all_errs = list(last_errors[-6:])
    if tts_err:
        all_errs.append(f"Fish Audio TTS: {tts_err}")
    errors_text = "\n".join(f"• {e}" for e in all_errs) if all_errs else "خطایی ثبت نشده است."

    msg = (
        f"<b>سرویس‌های چت و ویژن:</b>\n{html.escape(provider_summary)}\n"
        f"• اولویت تخصصی (Pro): <code>{html.escape(CHAT_PROVIDER_ORDER)}</code>\n"
        f"• اولویت احوالپرسی (Fast): <code>{html.escape(FAST_CHAT_PROVIDER_ORDER)}</code>\n\n"
        f"<b>سرویس‌های چندرسانه‌ای:</b>\n"
        f"• Cloudflare Image/Edit: {cf_status}\n"
        f"• BlazeAPI Failover: {blaze_status}\n"
        f"• Google Image Search: {html.escape(img_search_status)}\n"
        f"• Fish Audio TTS: {html.escape(tts_status)}\n"
        f"• HuggingFace Music: {html.escape(hf_status)}\n\n"
        f"<b>دیتابیس و کاربران:</b>\n"
        f"• وضعیت حافظه: {html.escape(storage_status)}\n"
        f"• عمق حافظه چت: <b>{MAX_HISTORY}</b> پیام ({MAX_HISTORY // 2} نوبت گفت‌وگو)\n"
        f"• کل کاربران ثبت‌شده: <b>{users_total}</b> نفر\n\n"
        f"<b>آخرین پاسخ موفق:</b>\n{html.escape(last_success_info)}\n\n"
        f"<b>آخرین خطاها:</b>\n<code>{html.escape(errors_text)}</code>"
    )
    await _tg_retry(
        lambda: update.message.reply_text(
            msg,
            parse_mode=ParseMode.HTML,
            reply_to_message_id=update.message.message_id,
        )
    )


def _extract_broadcast_text_and_entities(msg: Message) -> tuple[str, list[MessageEntity]]:
    """استخراج متن و حفظ کامل فرمت‌های تلگرام (بولد، ایتالیک، لینک، اسپویلر...) با محاسبه دقیق UTF-16"""
    raw_text = msg.text or ""
    m = re.match(r"^/\S+\s*", raw_text)
    if not m:
        return "", []

    prefix = m.group(0)
    direct_text = raw_text[m.end():].rstrip()
    if not direct_text:
        return "", []

    prefix_u16 = len(prefix.encode("utf-16-le")) // 2
    text_u16 = len(direct_text.encode("utf-16-le")) // 2
    shifted: list[MessageEntity] = []

    for ent in (msg.entities or ()):
        if ent.type == "bot_command" and ent.offset == 0:
            continue
        start = ent.offset - prefix_u16
        end = start + ent.length
        if end <= 0 or start >= text_u16:
            continue
        new_start = max(0, start)
        new_end = min(text_u16, end)
        new_len = new_end - new_start
        if new_len <= 0:
            continue
        shifted.append(
            MessageEntity(
                type=ent.type,
                offset=new_start,
                length=new_len,
                url=ent.url,
                user=ent.user,
                language=ent.language,
                custom_emoji_id=ent.custom_emoji_id,
            )
        )
    return direct_text, shifted


async def broadcast_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    global _broadcast_running
    msg = update.message
    if not msg:
        return

    if not ADMIN_USER_ID:
        await msg.reply_text(
            "⚠️ برای امنیت ربات، ابتدا متغیر ADMIN_USER_ID را با آیدی عددی خود در Railway تنظیم کنید.",
            reply_to_message_id=msg.message_id,
        )
        return

    if update.effective_user.id != ADMIN_USER_ID:
        await msg.reply_text(
            "⛔ این دستور فقط برای مدیر ربات فعال است.",
            reply_to_message_id=msg.message_id,
        )
        return

    if _broadcast_running:
        await msg.reply_text(
            "⏳ یک ارسال همگانی هم‌اکنون در حال انجام است؛ لطفاً تا پایان آن صبر کنید.",
            reply_to_message_id=msg.message_id,
        )
        return

    replied = msg.reply_to_message
    direct_text, direct_entities = _extract_broadcast_text_and_entities(msg)
    use_forward = bool(replied and direct_text.lower() in ("forward", "fwd", "f"))

    if not replied and not direct_text:
        await msg.reply_text(
            "📢 <b>راهنمای ارسال همگانی:</b>\n\n"
            "• <b>روش ۱ (کپی تمیز بدون نام فرستنده — عکس، موزیک و متن فرمت‌شده):</b>\n"
            "  پیام را بفرستید، رویش <b>ریپلای</b> کنید و بنویسید <code>/broadcast</code>\n\n"
            "• <b>روش ۲ (حفظ کامل اموجی‌های متحرک پرمیوم):</b>\n"
            "  روی پیام (یا پست فورواردی از کانالتان) <b>ریپلای</b> کنید و بنویسید <code>/broadcast forward</code>\n\n"
            "• <b>روش ۳ (ارسال مستقیم با حفظ بولد/ایتالیک/لینک):</b>\n"
            "  بنویسید: <code>/broadcast متن فرمت‌شده شما...</code>",
            parse_mode=ParseMode.HTML,
            reply_to_message_id=msg.message_id,
        )
        return

    status_msg: Message | None = None
    _broadcast_running = True
    try:
        users = await get_all_users()
        if not users:
            await msg.reply_text(
                "هنوز هیچ کاربری در دیتابیس ثبت نشده است.",
                reply_to_message_id=msg.message_id,
            )
            return

        mode_label = "فوروارد (با اموجی پرمیوم)" if use_forward else ("کپی پیام" if replied else "متن فرمت‌شده")
        status_msg = await _tg_retry(
            lambda: msg.reply_text(
                f"📢 شروع ارسال همگانی ({mode_label}) برای <b>{len(users)}</b> کاربر...",
                parse_mode=ParseMode.HTML,
                reply_to_message_id=msg.message_id,
            )
        )

        sent = 0
        blocked = 0
        failed = 0

        for idx, uid in enumerate(users, start=1):
            for attempt in range(2):
                try:
                    if replied:
                        if use_forward:
                            await context.bot.forward_message(
                                chat_id=uid,
                                from_chat_id=msg.chat_id,
                                message_id=replied.message_id,
                            )
                        else:
                            await context.bot.copy_message(
                                chat_id=uid,
                                from_chat_id=msg.chat_id,
                                message_id=replied.message_id,
                            )
                    else:
                        await context.bot.send_message(
                            chat_id=uid,
                            text=direct_text,
                            entities=direct_entities or None,
                        )
                    sent += 1
                    break
                except RetryAfter as exc:
                    wait_sec = float(getattr(exc, "retry_after", 3)) + 1.0
                    logger.warning("Telegram flood limit: sleeping %.1fs", wait_sec)
                    await asyncio.sleep(wait_sec)
                except (Forbidden, BadRequest) as exc:
                    err_low = str(exc).lower()
                    if isinstance(exc, Forbidden) or "chat not found" in err_low or "blocked" in err_low or "deactivated" in err_low:
                        blocked += 1
                        await remove_user(uid)
                    else:
                        failed += 1
                        logger.warning("Broadcast error for %s: %s", uid, exc)
                    break
                except TelegramError as exc:
                    if attempt == 0:
                        await asyncio.sleep(1.0)
                        continue
                    failed += 1
                    logger.warning("Broadcast error for %s: %s", uid, exc)
                    break

            await asyncio.sleep(0.05)

            if idx % 25 == 0 or idx == len(users):
                await _safe_status(
                    status_msg,
                    f"📢 در حال ارسال... ({idx} از {len(users)})\n"
                    f"✅ موفق: {sent} | 🚫 بلاک‌شده: {blocked} | ⚠️ خطا: {failed}",
                )

        await _tg_retry(
            lambda: status_msg.edit_text(
                f"✅ <b>ارسال همگانی با موفقیت تمام شد!</b>\n\n"
                f"• کل لیست: <b>{len(users)}</b> نفر\n"
                f"• ارسال موفق: <b>{sent}</b> نفر\n"
                f"• بلاک‌شده (حذف از لیست): <b>{blocked}</b> نفر\n"
                f"• خطای سایر: <b>{failed}</b> نفر",
                parse_mode=ParseMode.HTML,
            )
        )
    except Exception as exc:
        logger.exception("خطا در ارسال همگانی: %s", exc)
        err_text = f"⚠️ خطا در ارسال همگانی:\n{str(exc)[:220]}"
        if status_msg:
            await _safe_status(status_msg, err_text)
        else:
            await msg.reply_text(err_text, reply_to_message_id=msg.message_id)
    finally:
        _broadcast_running = False


async def _voice_recording_indicator(
    bot,
    chat_id: int,
    stop_event: asyncio.Event,
    draft_stop_event: asyncio.Event,
    is_private: bool,
) -> None:
    """تمدید مداوم Recording Voice تا زمان ارسال ویس + نمایش فیلد درخشنده در چت خصوصی"""
    draft_id: int | None = None
    if is_private:
        candidate_id = (int(time.time() * 1000) % 2_000_000_000) or 1
        if await send_message_draft(chat_id, candidate_id, "🎙 در حال ضبط صدا..."):
            draft_id = candidate_id

    try:
        await bot.send_chat_action(chat_id=chat_id, action=ChatAction.RECORD_VOICE)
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
                    await bot.send_chat_action(chat_id=chat_id, action=ChatAction.RECORD_VOICE)
                except TelegramError:
                    pass
                last_action = now

            if draft_id is not None and not draft_stop_event.is_set():
                step = (step + 1) % 3
                await send_message_draft(chat_id, draft_id, f"🎙 در حال ضبط صدا{dots[step]}")
    except asyncio.CancelledError:
        pass


async def tts_callback_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    global last_success_info
    query = update.callback_query
    try:
        await query.answer("🎙 در حال ضبط صدا...")
    except TelegramError:
        pass

    if update.effective_user:
        _fire_and_forget(register_user(update.effective_user.id))

    key = (query.message.chat_id, query.message.message_id)
    text = tts_reply_cache.get(key) or (query.message.text or "")
    if not text.strip():
        return

    stop_event = asyncio.Event()
    draft_stop_event = asyncio.Event()
    is_private = query.message.chat.type == "private"
    indicator_task = asyncio.create_task(
        _voice_recording_indicator(
            context.bot,
            query.message.chat_id,
            stop_event,
            draft_stop_event,
            is_private=is_private,
        )
    )

    try:
        ogg_bytes, engine = await generate_persian_voice(text, gender="female")
        last_success_info = f"TTS Button ({engine})"
        draft_stop_event.set()
        await _tg_retry(
            lambda: query.message.reply_voice(
                voice=io.BytesIO(ogg_bytes),
                reply_to_message_id=query.message.message_id,
                write_timeout=60,
                read_timeout=60,
            ),
            retries=3,
        )
    except Exception as exc:
        logger.error("خطا در دکمه ویس: %s", exc)
        is_admin = bool(
            ADMIN_USER_ID
            and update.effective_user
            and update.effective_user.id == ADMIN_USER_ID
        )
        err_reply = (
            f"⚠️ خطای ویس:\n{str(exc)[:220]}"
            if is_admin
            else "تولید ویس با خطا مواجه شد؛ لطفاً دوباره امتحان کن."
        )
        try:
            await query.message.reply_text(
                err_reply,
                reply_to_message_id=query.message.message_id,
            )
        except TelegramError:
            pass
    finally:
        draft_stop_event.set()
        stop_event.set()
        indicator_task.cancel()
        try:
            await indicator_task
        except asyncio.CancelledError:
            pass


async def handle_message(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    global last_success_info
    msg = update.message
    if not msg:
        return

    user_id = update.effective_user.id
    chat_id = update.effective_chat.id
    is_private = update.effective_chat.type == "private"

    _fire_and_forget(register_user(user_id))
    _fire_and_forget(context.bot.send_chat_action(chat_id=chat_id, action=ChatAction.TYPING))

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

    audio_obj, audio_fname, audio_mime = get_audio_source(msg)
    current_text = (msg.text or msg.caption or "").strip()
    is_forwarded = getattr(msg, "forward_origin", None) is not None

    status_message: Message | None = None

    async def _ensure_status(text: str) -> Message:
        nonlocal status_message
        if status_message is None:
            status_message = await _tg_retry(
                lambda: msg.reply_text(text, reply_to_message_id=msg.message_id),
                retries=3,
            )
        else:
            await _safe_status(status_message, text)
        return status_message

    try:
        if audio_obj:
            await _ensure_status("🎧 در حال گوش دادن به ویس...")
            raw_audio = await download_tg_bytes(audio_obj)
            transcribed = await transcribe_voice(raw_audio, audio_fname, audio_mime)
            current_text = f"{current_text}\n{transcribed}".strip() if current_text else transcribed

        if not current_text and not img_bytes_list:
            await _safe_delete(status_message)
            return

        history = await load_user_history(user_id)

        # سپر هویتی آنی
        if is_model_identity_question(
            current_text,
            has_image=bool(img_bytes_list),
            has_reply=bool(replied),
            is_forwarded=is_forwarded,
        ):
            identity_reply = (
                f"من **مدل هوش مصنوعی اختصاصی ساخته شده توسط {BRAND_NAME}** هستم. ✨\n\n"
                "می‌تونم در پاسخ به سؤالات، تحلیل تصاویر، جستجو و ارسال عکس‌های واقعی، تولید و ویرایش عکس، تولید ویس فارسی و ساخت موزیک اختصاصی کمکت کنم. "
                "چطور می‌تونم امروز همراهت باشم؟"
            )
            history.append({"role": "user", "content": current_text})
            history.append({"role": "assistant", "content": identity_reply})
            _fire_and_forget(save_user_history(user_id, list(history)))
            last_success_info = "Identity Guard (Instant - 0.01s)"
            await safe_edit_or_send(status_message, identity_reply, update, add_tts_button=True)
            return

        is_fast_chat = is_simple_casual_message(
            current_text,
            has_image=bool(img_bytes_list),
            has_reply=bool(replied),
            is_forwarded=is_forwarded,
        )

        if is_fast_chat:
            intent = "chat"
            payload = current_text
            route = {
                "intent": "chat",
                "payload": current_text,
                "search_queries": [],
                "display_titles": [],
                "voice_gender": "female",
                "music_style": "",
                "lyrics": "",
            }
        else:
            route_input = current_text or "لطفاً این تصویر را بررسی و تحلیل کن."
            route = await route_intent(
                route_input,
                has_image=bool(img_bytes_list),
                recent_history=list(history),
            )
            intent = route["intent"]
            payload = route["payload"]

        # --- مسیر 0: جستجو و دانلود مستقیم عکس واقعی از گوگل ---
        if intent == "search_image":
            queries = route.get("search_queries") or ([payload] if payload else [])
            display_titles = route.get("display_titles") or queries
            _fire_and_forget(context.bot.send_chat_action(chat_id=chat_id, action=ChatAction.UPLOAD_PHOTO))
            await _ensure_status("🔎 در حال جستجو و دانلود عکس‌های باکیفیت...")

            photos, engine = await search_and_download_images(
                queries, user_id=user_id, labels=display_titles
            )
            if not photos:
                await _ensure_status(
                    "نتونستم عکس جدید و باکیفیتی برای این مورد پیدا کنم؛ لطفاً اسم دقیق‌تر یا زاویه دیگری رو بنویس تا دوباره بگردم."
                )
                return

            unique_labels: list[str] = []
            for p in photos:
                lbl = (p.get("label") or p.get("query") or "").strip()
                if lbl and lbl not in unique_labels:
                    unique_labels.append(lbl)

            # کپشن کوتاه، تمیز و حرفه‌ای (بدون چاپ کلیدواژه‌های جستجو)
            if len(unique_labels) == 1:
                album_caption = f"🖼 <b>{html.escape(unique_labels[0])}</b>\n\n🤖 {BOT_USERNAME}"
            else:
                lines = [f"• {html.escape(lbl)}" for lbl in unique_labels]
                album_caption = "🖼 <b>تصاویر درخواستی:</b>\n" + "\n".join(lines) + f"\n\n🤖 {BOT_USERNAME}"

            if len(photos) == 1:
                await _tg_retry(
                    lambda: msg.reply_photo(
                        photo=io.BytesIO(photos[0]["bytes"]),
                        caption=album_caption[:1024],
                        parse_mode=ParseMode.HTML,
                        reply_to_message_id=msg.message_id,
                        write_timeout=90,
                        read_timeout=60,
                    ),
                    retries=3,
                )
            else:
                await _tg_retry(
                    lambda: msg.reply_media_group(
                        media=[
                            InputMediaPhoto(
                                media=io.BytesIO(p["bytes"]),
                                caption=album_caption[:1024] if idx == 0 else None,
                                parse_mode=ParseMode.HTML if idx == 0 else None,
                            )
                            for idx, p in enumerate(photos[:10])
                        ],
                        reply_to_message_id=msg.message_id,
                        write_timeout=90,
                        read_timeout=60,
                    ),
                    retries=3,
                )

            await _safe_delete(status_message)
            last_success_info = f"Image Search ({engine} - {len(photos)} عکس)"

            history.append({"role": "user", "content": current_text})
            history.append({
                "role": "assistant",
                "content": f"[تصاویر واقعی برای این موارد ارسال شد: {', '.join(unique_labels)}]",
            })
            _fire_and_forget(save_user_history(user_id, list(history)))
            return

        # --- مسیر A: تولید عکس با هوش مصنوعی ---
        if intent == "generate_image":
            ok, left = await check_and_increment_quota(user_id, "image", DAILY_IMAGE_LIMIT)
            if not ok:
                await _ensure_status(
                    f"⚠️ سهمیه روزانه تولید عکس شما ({DAILY_IMAGE_LIMIT} عدد) تمام شده است.\n"
                    "فردا بعد از ساعت ۰۰:۰۰ به وقت تهران سهمیه شما شارژ می‌شود."
                )
                return
            try:
                _fire_and_forget(context.bot.send_chat_action(chat_id=chat_id, action=ChatAction.UPLOAD_PHOTO))
                await _ensure_status("🎨 در حال طراحی تصویر شما...")
                img_out, _, engine = await generate_image(payload)
                last_success_info = f"Image Gen ({engine})"
                await _tg_retry(
                    lambda: msg.reply_photo(
                        photo=io.BytesIO(img_out),
                        caption=f"✨ تصویر آماده شد! ({BRAND_NAME})",
                        reply_to_message_id=msg.message_id,
                        write_timeout=90,
                        read_timeout=60,
                    ),
                    retries=3,
                )
                await _safe_delete(status_message)
            except Exception:
                await refund_quota(user_id, "image")
                raise
            return

        # --- مسیر B: ویرایش عکس ---
        if intent == "edit_image" and img_bytes_list:
            ok, left = await check_and_increment_quota(user_id, "image", DAILY_IMAGE_LIMIT)
            if not ok:
                await _ensure_status(
                    f"⚠️ سهمیه روزانه پردازش تصویر شما ({DAILY_IMAGE_LIMIT} عدد) تمام شده است.\n"
                    "فردا بعد از ساعت ۰۰:۰۰ به وقت تهران سهمیه شما شارژ می‌شود."
                )
                return
            try:
                _fire_and_forget(context.bot.send_chat_action(chat_id=chat_id, action=ChatAction.UPLOAD_PHOTO))
                await _ensure_status("🪄 در حال ویرایش تصویر...")
                img_out, _, engine = await edit_image(payload, img_bytes_list)
                last_success_info = f"Image Edit ({engine})"
                await _tg_retry(
                    lambda: msg.reply_photo(
                        photo=io.BytesIO(img_out),
                        caption=f"✨ ویرایش انجام شد! ({BRAND_NAME})",
                        reply_to_message_id=msg.message_id,
                        write_timeout=90,
                        read_timeout=60,
                    ),
                    retries=3,
                )
                await _safe_delete(status_message)
            except Exception:
                await refund_quota(user_id, "image")
                raise
            return

        # --- مسیر C: تولید ویس فارسی ---
        if intent == "tts":
            if replied_text and (not payload or len(current_text) <= 35):
                tts_text = replied_text
            else:
                tts_text = payload or replied_text or current_text

            if is_private and status_message is not None:
                await _safe_delete(status_message)
                status_message = None
            elif not is_private:
                await _ensure_status("🎙 در حال ضبط صدا...")

            stop_event = asyncio.Event()
            draft_stop_event = asyncio.Event()
            indicator_task = asyncio.create_task(
                _voice_recording_indicator(
                    context.bot,
                    chat_id,
                    stop_event,
                    draft_stop_event,
                    is_private=is_private,
                )
            )
            try:
                ogg_bytes, engine = await generate_persian_voice(
                    tts_text, gender=route["voice_gender"]
                )
                last_success_info = f"TTS ({engine})"
                draft_stop_event.set()
                await _tg_retry(
                    lambda: msg.reply_voice(
                        voice=io.BytesIO(ogg_bytes),
                        reply_to_message_id=msg.message_id,
                        write_timeout=60,
                        read_timeout=60,
                    ),
                    retries=3,
                )
                await _safe_delete(status_message)
            finally:
                draft_stop_event.set()
                stop_event.set()
                indicator_task.cancel()
                try:
                    await indicator_task
                except asyncio.CancelledError:
                    pass
            return

        # --- مسیر D: تولید موزیک ---
        if intent == "music":
            if user_id in active_music_users:
                await _ensure_status(
                    "⏳ یک درخواست موزیک برای شما در حال پردازش است؛ لطفاً تا پایان آن صبر کنید."
                )
                return

            ok, left = await check_and_increment_quota(user_id, "music", DAILY_MUSIC_LIMIT)
            if not ok:
                await _ensure_status(
                    f"⚠️ سهمیه روزانه ساخت موزیک شما ({DAILY_MUSIC_LIMIT} آهنگ در روز) تمام شده است.\n"
                    "فردا بعد از ساعت ۰۰:۰۰ به وقت تهران سهمیه شما دوباره شارژ می‌شود."
                )
                return

            active_music_users.add(user_id)
            try:
                _fire_and_forget(context.bot.send_chat_action(chat_id=chat_id, action=ChatAction.RECORD_VOICE))
                await _ensure_status("🎵 در حال ساخت موزیک اختصاصی (حدود ۳۰ تا ۹۰ ثانیه زمان می‌برد)...")
                music_bytes, ext, _, engine_info = await generate_music(
                    payload, route["music_style"], route["lyrics"]
                )
                last_success_info = f"Music ({engine_info})"

                req_preview = html.escape((payload or current_text)[:120])
                caption_lines = [
                    "🎵 <b>موزیک اختصاصی شما آماده شد!</b>",
                    f"🎼 <b>درخواست:</b> {req_preview}",
                    f"✨ <b>ساخته شده توسط:</b> {html.escape(BRAND_NAME)}",
                ]
                if left <= 100:
                    caption_lines.append(f"🎧 <b>سهمیه باقی‌مانده امروز:</b> {left} آهنگ")
                caption_lines.append(f"\n🤖 {BOT_USERNAME}")
                music_caption = "\n".join(caption_lines)

                await _tg_retry(
                    lambda: msg.reply_audio(
                        audio=io.BytesIO(music_bytes),
                        filename=f"octa_studio_music{ext}",
                        title=f"ساخته شده توسط {BRAND_NAME}",
                        performer=BOT_USERNAME,
                        caption=music_caption,
                        parse_mode=ParseMode.HTML,
                        reply_to_message_id=msg.message_id,
                        write_timeout=120,
                        read_timeout=60,
                    ),
                    retries=3,
                )
                await _safe_delete(status_message)
            except Exception:
                await refund_quota(user_id, "music")
                raise
            finally:
                active_music_users.discard(user_id)
            return

        # --- مسیر E: چت متنی (سریع یا تخصصی) و تحلیل تصویر با sendMessageDraft ---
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

        if is_private and status_message is not None:
            await _safe_delete(status_message)
            status_message = None

        draft_id: int | None = None
        first_token_event = asyncio.Event()
        thinking_task: asyncio.Task | None = None

        if is_private:
            candidate_draft_id = (msg.message_id % 2_000_000_000) or 1
            if await send_message_draft(chat_id, candidate_draft_id, "💭 Thinking"):
                draft_id = candidate_draft_id
                t_start = time.monotonic()

                async def _thinking_ticker() -> None:
                    while not first_token_event.is_set():
                        await asyncio.sleep(1.0)
                        if first_token_event.is_set():
                            break
                        elapsed_s = int(time.monotonic() - t_start)
                        await send_message_draft(
                            chat_id,
                            candidate_draft_id,
                            f"💭 Thinking\n{elapsed_s}s · reasoning...",
                        )
                        if elapsed_s % 4 == 0:
                            _fire_and_forget(
                                context.bot.send_chat_action(chat_id=chat_id, action=ChatAction.TYPING)
                            )

                thinking_task = asyncio.create_task(_thinking_ticker())

        if draft_id is None and status_message is None:
            await _ensure_status("⏳")

        try:
            reply = await generate_ai_reply(
                user_id,
                chat_id,
                final_prompt,
                image_data_url,
                status_message,
                history=history,
                draft_id=draft_id,
                first_token_event=first_token_event,
                is_fast=is_fast_chat,
            )
        finally:
            first_token_event.set()
            if thinking_task:
                thinking_task.cancel()
                try:
                    await thinking_task
                except asyncio.CancelledError:
                    pass

        await safe_edit_or_send(status_message, reply, update, add_tts_button=True)

    except Exception as exc:
        logger.exception("خطای پیش‌بینی‌نشده در پردازش پیام: %s", exc)
        await safe_edit_or_send(
            status_message,
            f"⚠️ در انجام این درخواست خطایی رخ داد:\n{str(exc)[:180]}",
            update,
        )


def main() -> None:
    if not TELEGRAM_BOT_TOKEN:
        raise RuntimeError("متغیر TELEGRAM_BOT_TOKEN تعریف نشده است.")

    app = (
        ApplicationBuilder()
        .token(TELEGRAM_BOT_TOKEN)
        .concurrent_updates(True)
        .http_version("1.1")
        .get_updates_http_version("1.1")
        .connect_timeout(30.0)
        .read_timeout(60.0)
        .write_timeout(120.0)
        .pool_timeout(30.0)
        .build()
    )
    app.add_handler(CommandHandler("start", start_command))
    app.add_handler(CommandHandler("reset", reset_command))
    app.add_handler(CommandHandler("debug", debug_command))
    app.add_handler(CommandHandler(["broadcast", "brodcast"], broadcast_command))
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

    logger.info("ربات چندرسانه‌ای %s با موفقیت اجرا شد.", BRAND_NAME)
    app.run_polling(drop_pending_updates=True)


if __name__ == "__main__":
    main()

# END_OF_BOT_FILE
