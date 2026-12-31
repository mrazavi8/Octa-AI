from __future__ import annotations

import asyncio
import base64
import html
import io
import logging
import os
import time
from collections import deque

from telegram import (
    InputMediaPhoto,
    Message,
    Update,
)
from telegram.constants import ChatAction, ParseMode
from telegram.error import BadRequest, TelegramError
from telegram.ext import ContextTypes

from config import (
    BOT_USERNAME,
    BRAND_NAME,
    DAILY_IMAGE_LIMIT,
    DAILY_MUSIC_LIMIT,
    MAX_AUDIO_BYTES,
)
from handlers.admin_panel import _handle_admin_input
from handlers.chat_engine import generate_ai_reply
from handlers.menu_ui import _mode_exit_markup
from handlers.music_ui import (
    _attach_bg_music_button,
    _attach_social_music_button,
    _deliver_found_music,
    build_music_suggestions_markup,
    suggest_music_candidates,
)
from handlers.state import MAX_TTS_REPLY_CACHE, bot_state, lru_put
from handlers.utils import (
    _TRANSLATE_REPLY_CMD_RE,
    _consume_task_exc,
    _fire_and_forget,
    _format_user_error,
    _is_admin,
    _live_action_indicator,
    _lookup_canonical_qa_safe,
    _normalize_persian,
    _record_history_turn,
    _safe_delete,
    _safe_status,
    _tg_retry,
    download_tg_bytes,
    get_audio_source,
    get_image_source,
    get_video_source,
    is_model_identity_question,
    is_simple_casual_message,
    safe_edit_or_send,
    send_message_draft,
    split_text_smart,
)
from handlers.voice_ui import _send_tts_voice_reply
from services.audio import transcribe_voice
from services.currency import (
    convert_asset_text,
    detect_chat_currency_query,
    get_market_snapshot,
    render_market_view,
)
from services.image_search import search_and_download_images
from services.media import edit_image, generate_image
from services.music import generate_music
from services.music_recognize import (
    download_social_media_content,
    ensure_music_detect_settings_loaded,
    extract_social_media_url,
    is_bg_music_detect_enabled,
    is_explicit_voice_music_find_request,
    is_meaningless_transcription,
    is_pure_download_reply_command,
    is_social_download_only_request,
    recognize_music_from_lyrics,
    recognize_music_from_media_bytes,
    recognize_music_from_social_url,
)
from services.music_search import (
    build_fallback_music_request,
    detect_music_search_request,
    is_explicit_music_download_intent,
)
from services.router import route_intent
from services.social_worker import (
    extract_social_url as worker_extract_social_url,
    handle_social_link_message,
    has_music_intent as worker_has_music_intent,
    is_worker_configured,
    resolve_url_from_reply_message,
)
from services.storage import (
    check_and_increment_quota,
    load_user_history,
    refund_quota,
    register_user,
)
from services.translator import (
    build_translation_result_markup,
    get_user_tr_prefs,
    render_translator_panel,
    set_user_tr_lang,
    translate_text,
)
from services.user_state import clear_user_state, get_user_state, set_user_state
from services.video_gen import build_video_coming_soon_card
from services.voices import (
    ensure_voices_loaded,
    get_user_voice_prefs,
    resolve_voice_for_text,
)

logger = logging.getLogger(__name__)

MIN_BG_MUSIC_VOICE_SEC = 4


async def handle_message(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg = update.message
    if not msg:
        return

    user_id = update.effective_user.id
    chat_id = update.effective_chat.id
    is_private = update.effective_chat.type == "private"

    if _is_admin(user_id) and user_id in bot_state.admin_input_states:
        await _handle_admin_input(update, context)
        return

    _fire_and_forget(register_user(user_id))
    await ensure_music_detect_settings_loaded()

    img_items: list[tuple[bytes, str]] = []

    img_obj, mime1 = get_image_source(msg)
    if img_obj:
        try:
            img_items.append((await download_tg_bytes(img_obj), mime1 or "image/jpeg"))
        except Exception as exc:
            logger.warning("خطا در دانلود تصویر پیام فعلی: %s", exc)

    replied = msg.reply_to_message
    replied_text = ""
    if replied:
        replied_text = (replied.text or replied.caption or "").strip()
        rep_img_obj, mime2 = get_image_source(replied)
        if rep_img_obj:
            try:
                img_items.append((await download_tg_bytes(rep_img_obj), mime2 or "image/jpeg"))
            except Exception as exc:
                logger.warning("خطا در دانلود تصویر پیام ریپلای‌شده: %s", exc)

    img_bytes_list = [b for b, _ in img_items]

    audio_obj, audio_fname, audio_mime, audio_too_big = get_audio_source(msg)
    video_obj, video_ext, video_too_big = get_video_source(msg)
    rep_audio_obj, rep_audio_fname, rep_audio_mime, rep_audio_too_big = get_audio_source(replied)
    rep_video_obj, rep_video_ext, rep_video_too_big = get_video_source(replied)

    raw_caption_or_text = (msg.text or msg.caption or "").strip()
    current_text = raw_caption_or_text
    is_forwarded = getattr(msg, "forward_origin", None) is not None

    if audio_too_big and not raw_caption_or_text:
        if is_private:
            max_mb = MAX_AUDIO_BYTES // (1024 * 1024)
            await msg.reply_text(
                f"⚠️ حجم این فایل صوتی بیشتر از سقف مجاز ({max_mb} مگابایت) است؛ لطفاً یک برش کوتاه‌تر بفرست.",
                reply_to_message_id=msg.message_id,
            )
        return

    if video_obj and not is_explicit_voice_music_find_request(raw_caption_or_text):
        if is_private:
            await msg.reply_text(
                "🎬 ویدیو دریافت شد!\n"
                "اگر دنبال آهنگ این ویدیو هستی، روش <b>ریپلای</b> کن و بنویس «آهنگش چیه» یا «آهنگشو بفرست» تا موزیک کاملش رو برات پیدا کنم.",
                parse_mode=ParseMode.HTML,
                reply_to_message_id=msg.message_id,
            )
        return

    _fire_and_forget(context.bot.send_chat_action(chat_id=chat_id, action=ChatAction.TYPING))
    status_message: Message | None = None
    bg_shazam_task: asyncio.Task | None = None
    bg_shazam_consumed: bool = False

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

    async def _clear_status() -> None:
        nonlocal status_message
        if status_message is not None:
            await _safe_delete(status_message)
            status_message = None

    async def _run_explicit_media_music_find(
        media_bytes: bytes | None,
        media_ext: str,
        duration_hint: int,
        spoken_text: str,
        history: deque,
        stt_error_fallback: bool = False,
    ) -> None:
        nonlocal status_message
        if user_id in bot_state.active_music_search_users:
            await _ensure_status("⏳ یک موزیک دیگر برای شما در حال جستجو و ارسال است؛ چند لحظه صبر کنید.")
            return

        if is_private:
            await _clear_status()
        else:
            await _ensure_status("🎧 در حال شناسایی و آماده‌سازی موزیک...")

        bot_state.active_music_search_users.add(user_id)
        try:
            stop_ev = asyncio.Event()
            draft_ev = asyncio.Event()
            rec_ind = asyncio.create_task(
                _live_action_indicator(
                    context.bot,
                    chat_id,
                    stop_ev,
                    draft_ev,
                    is_private=is_private,
                    chat_action=ChatAction.RECORD_VOICE,
                    draft_label="🎧 در حال شناسایی آهنگ",
                )
            )
            found_req = None
            try:
                if media_bytes:
                    found_req = await recognize_music_from_media_bytes(
                        media_bytes,
                        ext=media_ext,
                        allow_humming=True,
                        duration_hint=duration_hint,
                    )
                if not found_req and spoken_text:
                    found_req = await recognize_music_from_lyrics(spoken_text)
            finally:
                draft_ev.set()
                stop_ev.set()
                rec_ind.cancel()
                try:
                    await rec_ind
                except asyncio.CancelledError:
                    pass

            if not found_req:
                await _clear_status()
                if stt_error_fallback:
                    await msg.reply_text(
                        "⚠️ در حال حاضر امکان پردازش و تبدیل گفتار این ویس فراهم نشد؛ لطفاً چند ثانیه بعد دوباره بفرست.",
                        reply_to_message_id=msg.message_id,
                    )
                else:
                    await msg.reply_text(
                        "نتونستم آهنگ این صدا رو با اطمینان تشخیص بدم 🎧\n"
                        "اگر تیکه‌ای از خود آهنگ در حال پخش رو (حدود 5 تا 10 ثانیه) بفرستی یا چند کلمه از شعرش رو بخونی، خیلی دقیق‌تر پیداش می‌کنم.",
                        reply_to_message_id=msg.message_id,
                    )
                return

            res = await _deliver_found_music(
                context.bot,
                chat_id=chat_id,
                user_id=user_id,
                reply_to_id=msg.message_id,
                req=found_req,
                is_private=is_private,
                status_message=status_message,
            )
            status_message = None
            await _record_history_turn(
                user_id,
                history,
                current_text or "[تشخیص موزیک با ویس/ویدیو]",
                f"[فایل موزیک شناسایی و ارسال شد: {res['title_en']} ({res.get('artist_display') or res.get('artist_en', '')})]",
            )
        finally:
            bot_state.active_music_search_users.discard(user_id)

    async def _run_social_link_music_find(social_url: str, history: deque) -> None:
        nonlocal status_message
        if user_id in bot_state.active_music_search_users:
            await _ensure_status("⏳ یک موزیک دیگر برای شما در حال جستجو و ارسال است؛ چند لحظه صبر کنید.")
            return

        if is_private:
            await _clear_status()
        else:
            await _ensure_status("🎧 در حال بررسی لینک و شناسایی موزیک...")

        bot_state.active_music_search_users.add(user_id)
        try:
            stop_ev = asyncio.Event()
            draft_ev = asyncio.Event()
            rec_ind = asyncio.create_task(
                _live_action_indicator(
                    context.bot,
                    chat_id,
                    stop_ev,
                    draft_ev,
                    is_private=is_private,
                    chat_action=ChatAction.RECORD_VOICE,
                    draft_label="🎧 در حال بررسی لینک و شناسایی آهنگ",
                )
            )
            found_req = None
            status_code = "not_recognized"
            try:
                found_req, status_code = await recognize_music_from_social_url(social_url)
            finally:
                draft_ev.set()
                stop_ev.set()
                rec_ind.cancel()
                try:
                    await rec_ind
                except asyncio.CancelledError:
                    pass

            if not found_req:
                await _clear_status()
                if status_code == "access_blocked":
                    err_msg = (
                        "نتونستم ویدیوی این لینک رو مستقیم باز کنم (احتمالاً پیج خصوصی بوده یا محدودیت دسترسی داشته) 🎧\n"
                        "خود ویدیو رو همین‌جا بفرست یا 5 تا 10 ثانیه از صداش ویس بگیر تا موزیک کاملش رو برات پیدا کنم."
                    )
                else:
                    err_msg = (
                        "ویدیوی این لینک بررسی شد ولی نتونستم آهنگش رو با اطمینان تشخیص بدم 🎧\n"
                        "اگر چند کلمه از شعرش رو بنویسی، می‌تونم پیداش کنم."
                    )
                await msg.reply_text(err_msg, reply_to_message_id=msg.message_id)
                return

            res = await _deliver_found_music(
                context.bot,
                chat_id=chat_id,
                user_id=user_id,
                reply_to_id=msg.message_id,
                req=found_req,
                is_private=is_private,
                status_message=status_message,
            )
            status_message = None
            await _record_history_turn(
                user_id,
                history,
                current_text or f"[تشخیص موزیک از لینک: {social_url}]",
                f"[فایل موزیک از لینک شناسایی و ارسال شد: {res['title_en']} ({res.get('artist_display') or res.get('artist_en', '')})]",
            )
        finally:
            bot_state.active_music_search_users.discard(user_id)

    async def _run_social_media_download(social_url: str, history: deque) -> None:
        nonlocal status_message
        if user_id in bot_state.active_social_dl_users:
            await _ensure_status("⏳ یک لینک دیگر برای شما در حال دانلود است؛ چند لحظه صبر کنید.")
            return

        if is_private:
            await _clear_status()
        else:
            await _ensure_status("📥 در حال دانلود محتوای لینک...")

        bot_state.active_social_dl_users.add(user_id)
        try:
            stop_ev = asyncio.Event()
            draft_ev = asyncio.Event()
            dl_ind = asyncio.create_task(
                _live_action_indicator(
                    context.bot,
                    chat_id,
                    stop_ev,
                    draft_ev,
                    is_private=is_private,
                    chat_action=ChatAction.UPLOAD_VIDEO,
                    draft_label="📥 در حال دانلود محتوای لینک",
                )
            )
            content = None
            try:
                content, _ = await download_social_media_content(social_url, prefer_audio=False)
            finally:
                draft_ev.set()
                stop_ev.set()
                dl_ind.cancel()
                try:
                    await dl_ind
                except asyncio.CancelledError:
                    pass

            if not content or not content.get("bytes"):
                await _clear_status()
                await msg.reply_text(
                    "نتونستم محتوای این لینک رو مستقیم دانلود کنم (ممکنه صفحه خصوصی باشه یا لینک محدودیت دسترسی داشته باشه) 📥\n"
                    "اگر دنبال آهنگش هستی، خود ویدیو یا ۵ تا ۱۰ ثانیه از صداش رو بفرست تا موزیکش رو برات پیدا کنم.",
                    reply_to_message_id=msg.message_id,
                )
                return

            m_bytes = content["bytes"]
            m_ext = content.get("ext") or ".mp4"
            m_type = content.get("media_type") or "video"
            dur_hint = int(content.get("duration") or 0)
            fallback_meta = content.get("fallback_meta")
            source_name = content.get("source") or "Social"

            if m_type == "photo":
                caption = f"🖼 <b>محتوای لینک دانلود شد</b>\n🤖 {BOT_USERNAME}"
                sent_media = await _tg_retry(
                    lambda: msg.reply_photo(
                        photo=io.BytesIO(m_bytes),
                        caption=caption,
                        parse_mode=ParseMode.HTML,
                        reply_to_message_id=msg.message_id,
                        write_timeout=90,
                        read_timeout=60,
                    ),
                    retries=3,
                )
            elif m_type == "audio":
                caption = f"🎧 <b>فایل صوتی لینک دانلود شد</b>\n🤖 {BOT_USERNAME}"
                sent_media = await _tg_retry(
                    lambda: msg.reply_audio(
                        audio=io.BytesIO(m_bytes),
                        filename=f"octa_audio{m_ext}",
                        caption=caption,
                        parse_mode=ParseMode.HTML,
                        reply_to_message_id=msg.message_id,
                        write_timeout=120,
                        read_timeout=60,
                    ),
                    retries=3,
                )
            else:
                caption = f"🎬 <b>ویدیوی لینک دانلود شد</b>\n🤖 {BOT_USERNAME}"
                try:
                    sent_media = await _tg_retry(
                        lambda: msg.reply_video(
                            video=io.BytesIO(m_bytes),
                            filename=f"octa_video{m_ext}",
                            supports_streaming=True,
                            duration=dur_hint or None,
                            caption=caption,
                            parse_mode=ParseMode.HTML,
                            reply_to_message_id=msg.message_id,
                            write_timeout=120,
                            read_timeout=60,
                        ),
                        retries=3,
                    )
                except BadRequest:
                    sent_media = await _tg_retry(
                        lambda: msg.reply_document(
                            document=io.BytesIO(m_bytes),
                            filename=f"octa_video{m_ext}",
                            caption=caption,
                            parse_mode=ParseMode.HTML,
                            reply_to_message_id=msg.message_id,
                            write_timeout=120,
                            read_timeout=60,
                        ),
                        retries=3,
                    )

            await _clear_status()
            bot_state.last_success_info = f"Social Download ({source_name} | {m_type})"

            await _record_history_turn(
                user_id,
                history,
                current_text or f"[لینک شبکه اجتماعی: {social_url}]",
                f"[محتوای لینک دانلود و ارسال شد: {social_url}]",
            )

            if m_type != "photo" and sent_media:
                _fire_and_forget(
                    _attach_social_music_button(
                        context.bot,
                        sent_media,
                        m_bytes,
                        m_ext,
                        dur_hint,
                        fallback_meta,
                        user_id,
                    )
                )
        finally:
            bot_state.active_social_dl_users.discard(user_id)

    try:
        worker_enabled = is_worker_configured()
        explicit_media_find = is_explicit_voice_music_find_request(raw_caption_or_text)
        worker_direct_url = worker_extract_social_url(raw_caption_or_text) if worker_enabled else None
        worker_replied_url = (
            await resolve_url_from_reply_message(replied) if (worker_enabled and replied) else None
        )

        social_url = (
            worker_direct_url
            or extract_social_media_url(raw_caption_or_text)
            or worker_replied_url
            or (extract_social_media_url(replied_text) if replied_text else None)
        )

        social_dl_url = is_social_download_only_request(raw_caption_or_text)
        if not social_dl_url and worker_direct_url:
            rest_after_url = raw_caption_or_text.replace(worker_direct_url, "").strip()
            if not rest_after_url or is_pure_download_reply_command(rest_after_url):
                social_dl_url = worker_direct_url
        if not social_dl_url and replied and is_pure_download_reply_command(raw_caption_or_text):
            social_dl_url = worker_replied_url or (
                extract_social_media_url(replied_text) if replied_text else None
            )

        raw_audio: bytes | None = None
        audio_ext = ".ogg"
        audio_dur = int(getattr(audio_obj, "duration", 0) or 0) if audio_obj else 0

        # مسیر 1-الف: درخواست صریح آهنگ روی لینک شبکه اجتماعی یا ریپلای روی ویدیو/پست دانلودشده
        want_worker_music = explicit_media_find or (
            worker_enabled and worker_has_music_intent(raw_caption_or_text)
        )
        if want_worker_music and social_url and not audio_obj and not video_obj:
            history = await load_user_history(user_id)
            if worker_enabled:
                if user_id in bot_state.active_music_search_users:
                    await _ensure_status("⏳ یک موزیک دیگر برای شما در حال جستجو و ارسال است؛ چند لحظه صبر کنید.")
                    return
                bot_state.active_music_search_users.add(user_id)
                try:
                    delivered_ok = await handle_social_link_message(
                        update, context, social_url, want_music_directly=True
                    )
                    if delivered_ok:
                        bot_state.last_success_info = "Social Worker Music Recognition (Octa-Downloader)"
                        await _record_history_turn(
                            user_id,
                            history,
                            current_text or f"[تشخیص موزیک از لینک: {social_url}]",
                            f"[درخواست تشخیص موزیک برای لینک پردازش شد: {social_url}]",
                        )
                finally:
                    bot_state.active_music_search_users.discard(user_id)
                return
            await _run_social_link_music_find(social_url, history)
            return

        # مسیر 1-ب: درخواست صریح آهنگ روی ویدیو یا ریپلای روی ویدیو/ویس قبلی
        if explicit_media_find and (video_obj or rep_video_obj or ((rep_audio_obj or rep_audio_too_big) and not audio_obj)):
            history = await load_user_history(user_id)
            if video_obj:
                if video_too_big:
                    await msg.reply_text(
                        "⚠️ حجم این ویدیو بیشتر از 20 مگابایت است؛ لطفاً یک برش کوتاه‌تر یا ویس 10 ثانیه‌ای از آهنگ بفرست.",
                        reply_to_message_id=msg.message_id,
                    )
                    return
                m_bytes = await download_tg_bytes(video_obj)
                v_dur = int(getattr(video_obj, "duration", 0) or 0)
                await _run_explicit_media_music_find(m_bytes, video_ext or ".mp4", v_dur, raw_caption_or_text, history)
                return
            if rep_video_obj:
                if rep_video_too_big:
                    await msg.reply_text(
                        "⚠️ حجم ویدیوی ریپلای‌شده بیشتر از 20 مگابایت است؛ لطفاً یک برش کوتاه‌تر یا ویس 10 ثانیه‌ای از آهنگ بفرست.",
                        reply_to_message_id=msg.message_id,
                    )
                    return
                m_bytes = await download_tg_bytes(rep_video_obj)
                v_dur = int(getattr(rep_video_obj, "duration", 0) or 0)
                await _run_explicit_media_music_find(m_bytes, rep_video_ext or ".mp4", v_dur, raw_caption_or_text, history)
                return
            if rep_audio_too_big:
                max_mb = MAX_AUDIO_BYTES // (1024 * 1024)
                await msg.reply_text(
                    f"⚠️ حجم فایل صوتی ریپلای‌شده بیشتر از {max_mb} مگابایت است؛ لطفاً یک برش کوتاه‌تر بفرست.",
                    reply_to_message_id=msg.message_id,
                )
                return
            if rep_audio_obj:
                m_bytes = await download_tg_bytes(rep_audio_obj)
                r_ext = os.path.splitext(rep_audio_fname or "voice.ogg")[1].lower() or ".ogg"
                r_dur = int(getattr(rep_audio_obj, "duration", 0) or 0)
                spoken = ""
                try:
                    spoken = await transcribe_voice(m_bytes, rep_audio_fname or "voice.ogg", rep_audio_mime or "audio/ogg")
                except Exception:
                    pass
                await _run_explicit_media_music_find(m_bytes, r_ext, r_dur, spoken, history)
                return

        # مسیر 1-ج: ارسال صرفاً لینک شبکه اجتماعی (یا ریپلای «دانلودش کن») ← اتصال به سرور Octa-Downloader (یا حالت محلی)
        if social_dl_url and not audio_obj and not video_obj and not img_bytes_list:
            history = await load_user_history(user_id)
            if worker_enabled:
                if user_id in bot_state.active_social_dl_users:
                    await _ensure_status("⏳ یک لینک دیگر برای شما در حال دانلود است؛ چند لحظه صبر کنید.")
                    return
                bot_state.active_social_dl_users.add(user_id)
                try:
                    delivered_ok = await handle_social_link_message(
                        update, context, social_dl_url, want_music_directly=False
                    )
                    if delivered_ok:
                        bot_state.last_success_info = "Social Worker Download (Octa-Downloader)"
                        await _record_history_turn(
                            user_id,
                            history,
                            current_text or f"[لینک شبکه اجتماعی: {social_dl_url}]",
                            f"[محتوای لینک دانلود و ارسال شد: {social_url}]",
                        )
                finally:
                    bot_state.active_social_dl_users.discard(user_id)
                return
            await _run_social_media_download(social_dl_url, history)
            return

        # حالت فعال منو باید قبل از تمام میان‌بُرها (ویس، سپر هویتی، کش Q&A) معلوم باشد
        user_state = await get_user_state(user_id)
        active_mode = (user_state or {}).get("mode", "")
        translating = active_mode == "translate"

        # پردازش ویس/فایل صوتی پیام فعلی
        if audio_obj:
            raw_audio = await download_tg_bytes(audio_obj)
            audio_ext = os.path.splitext(audio_fname or "voice.ogg")[1].lower() or ".ogg"

            if explicit_media_find:
                history = await load_user_history(user_id)
                spoken = ""
                try:
                    spoken = await transcribe_voice(raw_audio, audio_fname, audio_mime)
                except Exception:
                    pass
                await _run_explicit_media_music_find(raw_audio, audio_ext, audio_dur, spoken, history)
                return

            if not translating and is_bg_music_detect_enabled() and audio_dur >= MIN_BG_MUSIC_VOICE_SEC:
                bg_shazam_task = asyncio.create_task(
                    recognize_music_from_media_bytes(
                        raw_audio,
                        ext=audio_ext,
                        allow_humming=False,
                        duration_hint=audio_dur,
                    )
                )
                bg_shazam_task.add_done_callback(_consume_task_exc)

            await _ensure_status("🎧 در حال گوش دادن به ویس...")
            transcribed = ""
            stt_failed = False
            try:
                transcribed = await transcribe_voice(raw_audio, audio_fname, audio_mime)
            except Exception as stt_exc:
                stt_failed = True
                logger.warning("STT failed on audio message: %s", stt_exc)

            # در حالت ترجمه، گفته کاربر متنِ ترجمه است نه دستور
            spoken_find = not translating and is_explicit_voice_music_find_request(transcribed)

            if spoken_find and social_url:
                history = await load_user_history(user_id)
                current_text = transcribed
                if worker_enabled:
                    await _clear_status()
                    if user_id in bot_state.active_music_search_users:
                        await _ensure_status("⏳ یک موزیک دیگر برای شما در حال جستجو و ارسال است؛ چند لحظه صبر کنید.")
                        return
                    bot_state.active_music_search_users.add(user_id)
                    try:
                        delivered_ok = await handle_social_link_message(
                            update, context, social_url, want_music_directly=True
                        )
                        if delivered_ok:
                            bot_state.last_success_info = "Social Worker Music Recognition (Voice Reply)"
                            await _record_history_turn(
                                user_id,
                                history,
                                current_text or f"[تشخیص موزیک از لینک: {social_url}]",
                                f"[درخواست تشخیص موزیک برای لینک پردازش شد: {social_url}]",
                            )
                    finally:
                        bot_state.active_music_search_users.discard(user_id)
                    return
                await _run_social_link_music_find(social_url, history)
                return

            if spoken_find or (
                not translating and not raw_caption_or_text and is_meaningless_transcription(transcribed)
            ):
                history = await load_user_history(user_id)
                current_text = transcribed or raw_caption_or_text
                await _run_explicit_media_music_find(
                    raw_audio,
                    audio_ext,
                    audio_dur,
                    transcribed,
                    history,
                    stt_error_fallback=stt_failed,
                )
                return

            current_text = f"{current_text}\n{transcribed}".strip() if current_text else transcribed

        if not current_text and not img_bytes_list:
            await _clear_status()
            return

        history = await load_user_history(user_id)

        # سپر هویتی آنی (داخل حالت‌های منو، متن کاربر ورودی همان ابزار است)
        if not active_mode and is_model_identity_question(
            current_text,
            has_image=bool(img_bytes_list),
            has_reply=bool(replied),
            is_forwarded=is_forwarded,
        ):
            identity_reply = (
                f"من **مدل هوش مصنوعی اختصاصی ساخته شده توسط {BRAND_NAME}** هستم. ✨\n\n"
                "می‌تونم در پاسخ به سؤالات، تحلیل تصاویر، دانلود از اینستاگرام و شبکه‌های اجتماعی، جستجو و ارسال عکس و موزیک واقعی، تشخیص موزیک با ویس و لینک ریلز، تولید و ویرایش عکس، تولید ویس فارسی و ساخت موزیک اختصاصی کمکت کنم. "
                "چطور می‌تونم امروز همراهت باشم؟"
            )
            await _record_history_turn(user_id, history, current_text, identity_reply)
            bot_state.last_success_info = "Identity Guard (Instant - 0.01s)"
            sent_msg, has_tts = await safe_edit_or_send(status_message, identity_reply, update, add_tts_button=True)
            status_message = None
            if bg_shazam_task and sent_msg:
                bg_shazam_consumed = True
                _fire_and_forget(_attach_bg_music_button(context.bot, sent_msg, msg.message_id, user_id, bg_shazam_task, has_tts))
            return

        # --- حالت فعال انتخاب‌شده از منوی شیشه‌ای ---
        forced_intent: str | None = None
        menu_music_search = False
        mode_intents = {
            "img_gen": "generate_image",
            "img_search": "search_image",
            "tts_input": "tts",
            "music_gen": "music",
        }

        # حالت‌های چسبنده (state پاک نمی‌شود تا کاربر پشت‌سرهم استفاده کند)
        if active_mode == "currency":
            meta = (user_state or {}).get("meta") or {}
            unit = "irr" if meta.get("unit") == "irr" else "tmn"
            conv_text, conv_kb = None, None
            if current_text:
                snap = await get_market_snapshot()
                conv_text, conv_kb = convert_asset_text(current_text, snap, unit=unit)
            await _clear_status()
            if conv_text:
                await _tg_retry(
                    lambda: msg.reply_text(
                        conv_text,
                        parse_mode=ParseMode.HTML,
                        reply_markup=conv_kb,
                        reply_to_message_id=msg.message_id,
                    )
                )
                bot_state.last_success_info = "Currency Convert"
                return
            await msg.reply_text(
                "💱 متوجه مبلغ یا ارز نشدم.\n"
                "مثال: <code>100 دلار</code>، <code>2 سکه امامی به دلار</code>، <code>0.05 بیت کوین</code>\n"
                "برای خروج /cancel یا دکمه منوی اصلی را بزن.",
                parse_mode=ParseMode.HTML,
                reply_markup=_mode_exit_markup(),
                reply_to_message_id=msg.message_id,
            )
            return

        if active_mode == "translate_custom_lang":
            await _clear_status()
            if not current_text:
                await msg.reply_text(
                    "✍️ نام زبان مقصد را به صورت متن بفرست (برای خروج /cancel).",
                    reply_to_message_id=msg.message_id,
                )
                return
            prefs = await set_user_tr_lang(user_id, "custom", custom_label=current_text[:30])
            await set_user_state(user_id, "translate")
            text, markup = render_translator_panel(prefs)
            await msg.reply_text(
                text, parse_mode=ParseMode.HTML, reply_markup=markup, reply_to_message_id=msg.message_id
            )
            return

        if active_mode == "translate":
            src_text = current_text or replied_text
            if replied and current_text:
                # «ترجمه کن» یا «.» در ریپلای یعنی پیام ریپلای‌شده (متن یا ویس) ترجمه شود
                cmd = _normalize_persian(current_text)
                if not cmd or _TRANSLATE_REPLY_CMD_RE.fullmatch(cmd):
                    src_text = replied_text
                    if not src_text and rep_audio_obj:
                        await _ensure_status("🎧 در حال گوش دادن به ویس...")
                        src_text = (
                            await transcribe_voice(
                                await download_tg_bytes(rep_audio_obj),
                                rep_audio_fname or "voice.ogg",
                                rep_audio_mime or "audio/ogg",
                            )
                            or ""
                        ).strip()
            if not src_text:
                await _clear_status()
                await msg.reply_text(
                    "🌐 متن یا ویسی که باید ترجمه شود را بفرست (برای خروج /cancel).",
                    reply_markup=_mode_exit_markup(),
                    reply_to_message_id=msg.message_id,
                )
                return

            prefs = await get_user_tr_prefs(user_id)
            tr_res = await translate_text(src_text, prefs)
            translated = tr_res["translated"]
            can_tts = len(translated) <= 1800

            header = (
                f"🌐 <b>ترجمه ({html.escape(str(tr_res['target_label']))} · "
                f"{html.escape(str(tr_res['tone_label']))})</b>\n"
            )
            if tr_res.get("note"):
                header += f"<i>{html.escape(str(tr_res['note']))}</i>\n"

            await _clear_status()
            chunks = split_text_smart(translated, max_len=3700)
            result_kb = build_translation_result_markup(can_tts=can_tts)
            sent = None
            for idx, chunk in enumerate(chunks):
                body = html.escape(chunk)
                if idx == 0:
                    body = f"{header}\n{body}"
                kb = result_kb if idx == len(chunks) - 1 else None
                sent = await _tg_retry(
                    lambda b=body, k=kb: msg.reply_text(
                        b,
                        parse_mode=ParseMode.HTML,
                        reply_markup=k,
                        reply_to_message_id=msg.message_id,
                    )
                )
            # فقط متن خالص ترجمه برای دکمه ویس ذخیره می‌شود
            if can_tts and sent:
                lru_put(bot_state.tts_reply_cache, (sent.chat_id, sent.message_id), translated, MAX_TTS_REPLY_CACHE)
            bot_state.last_success_info = f"Translate ({tr_res['engine']})"
            return

        if active_mode == "video_gen":
            await clear_user_state(user_id)
            await _clear_status()
            await msg.reply_text(
                build_video_coming_soon_card(is_admin=_is_admin(user_id)),
                parse_mode=ParseMode.HTML,
                reply_to_message_id=msg.message_id,
            )
            return

        if active_mode == "img_edit":
            if not img_bytes_list:
                await _clear_status()
                await msg.reply_text(
                    "🪄 عکست را همراه با توضیح تغییر (در کپشن) بفرست یا روی عکس قبلی ریپلای بزن.",
                    reply_markup=_mode_exit_markup(),
                    reply_to_message_id=msg.message_id,
                )
                return
            forced_intent = "edit_image"
            await clear_user_state(user_id)
        elif active_mode in mode_intents:
            forced_intent = mode_intents[active_mode]
            await clear_user_state(user_id)
        elif active_mode == "music_search":
            menu_music_search = True
            await clear_user_state(user_id)

        # --- تشخیص خودکار نرخ و تبدیل ارز/طلا/کریپتو در چت عادی ---
        if (
            not active_mode
            and current_text
            and not img_bytes_list
            and not replied
            and not is_forwarded
            and not social_url
        ):
            fx_hit = detect_chat_currency_query(current_text)
            if fx_hit:
                fx_kind, fx_val = fx_hit
                snap = await get_market_snapshot()
                if fx_kind == "tab":
                    fx_text, fx_kb = render_market_view(snap, tab=fx_val, unit="tmn")
                else:
                    fx_text, fx_kb = convert_asset_text(fx_val, snap, unit="tmn")
                if fx_text:
                    await _clear_status()
                    await _tg_retry(
                        lambda: msg.reply_text(
                            fx_text,
                            parse_mode=ParseMode.HTML,
                            reply_markup=fx_kb,
                            reply_to_message_id=msg.message_id,
                        )
                    )
                    bot_state.last_success_info = "Currency Auto-Detect"
                    return

        # --- کش پاسخ‌های کانونیکال: فقط پیام متنی مستقل و خارج از حالت‌های منو ---
        if (
            not active_mode
            and current_text
            and not img_bytes_list
            and not replied
            and not is_forwarded
            and not social_url
        ):
            qa_hit = await _lookup_canonical_qa_safe(current_text)
            if qa_hit:
                qa_reply = str(qa_hit["a"]).strip()
                await _record_history_turn(user_id, history, current_text, qa_reply)
                bot_state.last_success_info = f"Canonical QA Cache ({qa_hit.get('id', '?')})"
                sent_msg, has_tts = await safe_edit_or_send(
                    status_message, qa_reply, update, add_tts_button=True
                )
                status_message = None
                if bg_shazam_task and sent_msg:
                    bg_shazam_consumed = True
                    _fire_and_forget(
                        _attach_bg_music_button(
                            context.bot, sent_msg, msg.message_id, user_id, bg_shazam_task, has_tts
                        )
                    )
                return

        is_fast_chat = is_simple_casual_message(
            current_text,
            has_image=bool(img_bytes_list),
            has_reply=bool(replied),
            is_forwarded=is_forwarded,
        )

        # --- مسیر ویژه: جستجو و ارسال موزیک واقعی (متنی) ---
        music_req = None
        if menu_music_search:
            if current_text:
                music_req = (
                    await detect_music_search_request(current_text, list(history))
                    or build_fallback_music_request(current_text)
                    or {
                        "is_ambiguous": True,
                        "is_persian": True,
                        "is_remix": False,
                        "song_title_en": "",
                        "artist_en": "",
                        "song_title_fa": "",
                        "artist_fa": "",
                        "query_fa": "",
                        "raw_query": current_text,
                    }
                )
            if not music_req:
                await _clear_status()
                await msg.reply_text(
                    "🎧 نام آهنگ یا خواننده پیدا نشد؛ از /menu دوباره «جستجوی موزیک» را بزن و اسمش را بنویس.",
                    reply_to_message_id=msg.message_id,
                )
                return
        elif (
            forced_intent is None
            and not is_fast_chat
            and not img_bytes_list
            and current_text
            and not extract_social_media_url(current_text)
            and not worker_extract_social_url(current_text)
        ):
            music_input = (
                f"{replied_text}\n{current_text}".strip()
                if (replied_text and len(current_text) <= 40)
                else current_text
            )
            music_req = await detect_music_search_request(music_input, list(history))
            if not music_req and is_explicit_music_download_intent(current_text):
                music_req = build_fallback_music_request(current_text) or {
                    "is_ambiguous": True,
                    "is_persian": True,
                    "is_remix": False,
                    "song_title_en": "",
                    "artist_en": "",
                    "song_title_fa": "",
                    "artist_fa": "",
                    "query_fa": "",
                    "raw_query": current_text,
                }

        if music_req:
            if user_id in bot_state.active_music_search_users:
                await _ensure_status("⏳ یک موزیک برای شما در حال جستجو و ارسال است؛ چند لحظه صبر کنید.")
                return

            if music_req.get("is_ambiguous"):
                options = await suggest_music_candidates(
                    music_req, raw_user_text=current_text, limit=3, drop_artist=False
                )
                await _clear_status()
                if options:
                    kb = build_music_suggestions_markup(options, user_id, msg.message_id)
                    await _tg_retry(
                        lambda: msg.reply_text(
                            "🎧 <b>منظورت کدوم یکی از این آهنگ‌هاست؟</b>\nروی آهنگ مورد نظرت بزن تا برات بفرستم:",
                            parse_mode=ParseMode.HTML,
                            reply_markup=kb,
                            reply_to_message_id=msg.message_id,
                        )
                    )
                else:
                    await msg.reply_text(
                        "🎧 نتونستم دقیق متوجه بشم منظورت کدوم آهنگه؛ لطفاً اسم آهنگ و خواننده رو واضح‌تر بنویس تا برات پیدا کنم.",
                        reply_to_message_id=msg.message_id,
                    )
                return

            if is_private:
                await _clear_status()
            else:
                await _ensure_status("🎧 در حال جستجو و آماده‌سازی موزیک...")

            bot_state.active_music_search_users.add(user_id)
            not_found_exc: RuntimeError | None = None
            try:
                res = await _deliver_found_music(
                    context.bot,
                    chat_id=chat_id,
                    user_id=user_id,
                    reply_to_id=msg.message_id,
                    req=music_req,
                    is_private=is_private,
                    status_message=status_message,
                )
                status_message = None
                await _record_history_turn(
                    user_id,
                    history,
                    current_text,
                    f"[فایل موزیک ارسال شد: {res['title_en']} ({res.get('artist_display') or res.get('artist_en', '')})]",
                )
                return
            except RuntimeError as dl_exc:
                not_found_exc = dl_exc
            finally:
                bot_state.active_music_search_users.discard(user_id)

            # وقتی ترکیب دقیق آهنگ و خواننده پیدا نشد (غلط املایی یا خواننده اشتباه) ← پیشنهاد ۳ آهنگ واقعی
            if not_found_exc is not None:
                suggestions = await suggest_music_candidates(
                    music_req, raw_user_text=current_text, limit=3, drop_artist=True
                )
                await _clear_status()
                if suggestions:
                    kb = build_music_suggestions_markup(suggestions, user_id, msg.message_id)
                    await _tg_retry(
                        lambda: msg.reply_text(
                            "🎧 <b>نتونستم دقیقاً همین آهنگ و خواننده رو پیدا کنم.</b>\n"
                            "شاید منظورت یکی از این آهنگ‌ها بوده؟ روی هر کدوم بزنی برات می‌فرستم:",
                            parse_mode=ParseMode.HTML,
                            reply_markup=kb,
                            reply_to_message_id=msg.message_id,
                        )
                    )
                    return
                raise not_found_exc

        if forced_intent is not None:
            intent = forced_intent
            payload = current_text or "لطفاً این تصویر را به شکل حرفه‌ای و طبیعی بهبود و ویرایش کن."
            route = {
                "intent": intent,
                "payload": payload,
                "search_queries": [],
                "display_titles": [],
                "voice_gender": "female",
                "music_style": "",
                "lyrics": "",
            }
            if forced_intent == "search_image":
                payload = current_text
                routed = (
                    await route_intent(
                        current_text,
                        has_image=bool(img_bytes_list),
                        recent_history=list(history),
                    )
                    if current_text
                    else {}
                )
                if routed.get("search_queries"):
                    route = routed
                elif current_text:
                    route["search_queries"] = [current_text]
                    route["display_titles"] = [current_text[:60]]
        elif is_fast_chat:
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

            if len(unique_labels) == 1:
                album_caption = f"🖼 <b>{html.escape(unique_labels[0])}</b>\n\n🤖 {BOT_USERNAME}"
            else:
                lines = [f"• {html.escape(lbl)}" for lbl in unique_labels]
                album_caption = "🖼 <b>تصاویر درخواستی:</b>\n" + "\n".join(lines) + f"\n\n🤖 {BOT_USERNAME}"

            sent_count = 0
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
                sent_count = 1
            else:
                try:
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
                    sent_count = len(photos[:10])
                except BadRequest as mg_exc:
                    logger.warning("reply_media_group rejected (%s); falling back to single sends", mg_exc)
                    for idx, p in enumerate(photos[:4]):
                        try:
                            await msg.reply_photo(
                                photo=io.BytesIO(p["bytes"]),
                                caption=album_caption[:1024] if sent_count == 0 else None,
                                parse_mode=ParseMode.HTML if sent_count == 0 else None,
                                reply_to_message_id=msg.message_id if sent_count == 0 else None,
                                write_timeout=90,
                                read_timeout=60,
                            )
                            sent_count += 1
                        except TelegramError:
                            continue
                    if sent_count == 0:
                        raise

            await _clear_status()
            bot_state.last_success_info = f"Image Search ({engine} - {sent_count} عکس)"

            await _record_history_turn(
                user_id,
                history,
                current_text,
                f"[تصاویر واقعی برای این موارد ارسال شد: {', '.join(unique_labels)}]",
            )
            return

        # --- مسیر A: تولید عکس با هوش مصنوعی ---
        if intent == "generate_image":
            ok, left = await check_and_increment_quota(user_id, "image", DAILY_IMAGE_LIMIT)
            if not ok:
                await _ensure_status(
                    f"⚠️ سهمیه روزانه تولید عکس شما ({DAILY_IMAGE_LIMIT} عدد) تمام شده است.\n"
                    "فردا بعد از ساعت 00:00 به وقت تهران سهمیه شما شارژ می‌شود."
                )
                return
            try:
                _fire_and_forget(context.bot.send_chat_action(chat_id=chat_id, action=ChatAction.UPLOAD_PHOTO))
                await _ensure_status("🎨 در حال طراحی تصویر شما...")
                img_out, _, engine = await generate_image(payload)
                bot_state.last_success_info = f"Image Gen ({engine})"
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
                await _clear_status()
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
                    "فردا بعد از ساعت 00:00 به وقت تهران سهمیه شما شارژ می‌شود."
                )
                return
            try:
                _fire_and_forget(context.bot.send_chat_action(chat_id=chat_id, action=ChatAction.UPLOAD_PHOTO))
                await _ensure_status("🪄 در حال ویرایش تصویر...")
                img_out, _, engine = await edit_image(payload, img_bytes_list)
                bot_state.last_success_info = f"Image Edit ({engine})"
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
                await _clear_status()
            except Exception:
                await refund_quota(user_id, "image")
                raise
            return

        # --- مسیر C: تولید ویس فارسی ---
        if intent == "tts":
            await ensure_voices_loaded()
            if user_id in bot_state.active_tts_users:
                await _ensure_status("⏳ یک ویس برای شما در حال ضبط است؛ لطفاً چند لحظه صبر کنید.")
                return

            if replied_text and (not payload or len(current_text) <= 35):
                tts_text = replied_text
            else:
                tts_text = payload or replied_text or current_text

            bot_state.active_tts_users.add(user_id)
            try:
                if is_private:
                    await _clear_status()
                else:
                    await _ensure_status("🎙 در حال ضبط صدا...")

                prefs = await get_user_voice_prefs(user_id)
                chosen_voice, is_override = resolve_voice_for_text(current_text, prefs)
                await _send_tts_voice_reply(
                    context.bot,
                    chat_id=chat_id,
                    user_id=user_id,
                    reply_to_id=msg.message_id,
                    source_msg_id=msg.message_id,
                    text=tts_text,
                    voice=chosen_voice,
                    prefs=prefs,
                    is_private=is_private,
                    is_override=is_override,
                )
                await _clear_status()
            finally:
                bot_state.active_tts_users.discard(user_id)
            return

        # --- مسیر D: تولید موزیک اختصاصی با هوش مصنوعی ---
        if intent == "music":
            if forced_intent != "music" and is_explicit_music_download_intent(current_text):
                fb_req = build_fallback_music_request(current_text)
                if fb_req:
                    await _ensure_status(
                        "🎧 متوجه شدم دنبال دانلود موزیک واقعی هستی؛ لطفاً اسم خواننده رو هم بنویس تا دقیق‌تر برات پیدا کنم."
                    )
                    return

            if user_id in bot_state.active_music_users:
                await _ensure_status(
                    "⏳ یک درخواست موزیک برای شما در حال پردازش است؛ لطفاً تا پایان آن صبر کنید."
                )
                return

            bot_state.active_music_users.add(user_id)
            quota_taken = False
            try:
                ok, left = await check_and_increment_quota(user_id, "music", DAILY_MUSIC_LIMIT)
                if not ok:
                    await _ensure_status(
                        f"⚠️ سهمیه روزانه ساخت موزیک شما ({DAILY_MUSIC_LIMIT} آهنگ در روز) تمام شده است.\n"
                        "فردا بعد از ساعت 00:00 به وقت تهران سهمیه شما دوباره شارژ می‌شود."
                    )
                    return
                quota_taken = True

                _fire_and_forget(context.bot.send_chat_action(chat_id=chat_id, action=ChatAction.RECORD_VOICE))
                await _ensure_status("🎵 در حال ساخت موزیک اختصاصی (حدود 30 تا 90 ثانیه زمان می‌برد)...")
                music_bytes, ext, _, engine_info = await generate_music(
                    payload, route["music_style"], route["lyrics"]
                )
                bot_state.last_success_info = f"Music ({engine_info})"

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
                await _clear_status()
            except Exception:
                if quota_taken:
                    await refund_quota(user_id, "music")
                raise
            finally:
                bot_state.active_music_users.discard(user_id)
            return

        # --- مسیر E: چت متنی (سریع یا تخصصی) و تحلیل تا ۲ تصویر با sendMessageDraft ---
        if replied and replied_text and current_text:
            final_prompt = (
                f"متن/کپشن پیامی که کاربر به آن ریپلای کرده:\n«{replied_text}»\n\n"
                f"درخواست کاربر:\n{current_text}"
            )
        elif is_forwarded and current_text:
            prefix = (
                "پیام فورواردی همراه با تصویر و متن/کپشن زیر:"
                if img_items
                else "کاربر این پیام را فوروارد کرده است (آن را بررسی، تحلیل یا پاسخ بده):"
            )
            final_prompt = f"{prefix}\n{current_text}"
        elif current_text:
            final_prompt = current_text
        else:
            final_prompt = (
                "لطفاً این دو تصویر را بررسی و با هم مقایسه کن."
                if len(img_items) > 1
                else "لطفاً این تصویر را بررسی و تحلیل کن."
            )

        image_data_urls = [
            f"data:{mime};base64,{base64.b64encode(raw_b).decode('utf-8')}"
            for raw_b, mime in img_items[:2]
        ]

        if is_private:
            await _clear_status()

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
                image_data_urls,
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

        sent_msg, has_tts = await safe_edit_or_send(status_message, reply, update, add_tts_button=True)
        status_message = None

        if bg_shazam_task and sent_msg:
            bg_shazam_consumed = True
            _fire_and_forget(
                _attach_bg_music_button(
                    context.bot,
                    sent_msg,
                    msg.message_id,
                    user_id,
                    bg_shazam_task,
                    has_tts,
                )
            )

    except Exception as exc:
        logger.exception("خطای پیش‌بینی‌نشده در پردازش پیام: %s", exc)
        safe_err = _format_user_error(
            user_id,
            exc,
            "در انجام این درخواست خطای موقتی رخ داد؛ لطفاً چند ثانیه دیگر دوباره امتحان کنید.",
        )
        await safe_edit_or_send(status_message, safe_err, update)
    finally:
        if bg_shazam_task and not bg_shazam_consumed and not bg_shazam_task.done():
            bg_shazam_task.cancel()
