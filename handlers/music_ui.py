from __future__ import annotations

import asyncio
import html
import io
import logging
import re
import time

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Message, Update
from telegram.constants import ChatAction, ParseMode
from telegram.error import TelegramError
from telegram.ext import ContextTypes

from config import BOT_USERNAME, clean_env
from handlers.state import MAX_PICK_CACHE, bot_state, lru_get, lru_put
from handlers.utils import (
    _fire_and_forget,
    _format_user_error,
    _live_action_indicator,
    _safe_delete,
    _tg_retry,
)
from services.music_recognize import recognize_music_from_media_bytes
from services.music_search import (
    find_and_prepare_music,
    save_cached_music_entry,
    save_permanent_archive_entry,
)

logger = logging.getLogger(__name__)


async def _archive_found_music_bg(
    bot,
    src_chat_id: int,
    src_msg_id: int,
    res: dict,
    req: dict,
) -> None:
    """بایگانی ارگانیک موزیک‌های یافت‌شده در @AIOctabot داخل کانال آرشیو مشترک."""
    raw_ch = clean_env("MUSIC_ARCHIVE_CHANNEL_ID") or clean_env("BRIDGE_CHANNEL_ID")
    try:
        archive_ch = int(raw_ch) if raw_ch else 0
    except ValueError:
        archive_ch = 0
    if not archive_ch or not src_chat_id or not src_msg_id:
        return
    try:
        title_disp = res.get("title_display") or res.get("title_en") or "Music"
        artist_disp = res.get("artist_display") or res.get("artist_en") or ""
        arch_cap = f"🎵 {artist_disp} - {title_disp}".strip(" -")
        copied = await bot.copy_message(
            chat_id=archive_ch,
            from_chat_id=src_chat_id,
            message_id=src_msg_id,
            caption=arch_cap[:1024],
        )
        arch_mid = int(getattr(copied, "message_id", 0) or 0)
        if arch_mid:
            await save_permanent_archive_entry(
                channel_id=archive_ch,
                message_id=arch_mid,
                artist_en=str(res.get("artist_en") or ""),
                title_en=str(res.get("title_en") or ""),
                artist_fa=str(res.get("artist_fa") or req.get("artist_fa") or ""),
                title_fa=str(res.get("title_fa") or req.get("song_title_fa") or ""),
                shazam_key=str(res.get("shazam_key") or req.get("shazam_key") or ""),
                duration=int(res.get("duration") or 0),
                cover_url=str(res.get("cover_url") or req.get("cover_url") or ""),
                source="organic_main",
            )
    except Exception as exc:
        logger.debug("Organic archive from main bot skipped: %s", exc)


async def _deliver_found_music(
    bot,
    chat_id: int,
    user_id: int,
    reply_to_id: int | None,
    req: dict,
    is_private: bool,
    status_message: Message | None = None,
) -> dict:
    stop_event = asyncio.Event()
    draft_stop_event = asyncio.Event()
    indicator_task = asyncio.create_task(
        _live_action_indicator(
            bot,
            chat_id,
            stop_event,
            draft_stop_event,
            is_private=is_private,
            chat_action=ChatAction.UPLOAD_DOCUMENT,
            draft_label="🎧 در حال جستجو و آماده‌سازی موزیک",
        )
    )
    try:
        res = await find_and_prepare_music(req)
        title_en = res["title_en"]
        title_disp = res.get("title_display") or title_en
        artist_disp = res.get("artist_display") or ""
        header_line = f"{title_disp} — {artist_disp}" if artist_disp else title_disp
        caption = f"🎵 <b>{html.escape(header_line)}</b>\n🤖 {BOT_USERNAME}"

        safe_fname = re.sub(r"[^\w\s\-.()]+", "", title_en).strip() or "Music"
        filename = f"{safe_fname} - {BOT_USERNAME}.mp3"

        draft_stop_event.set()
        delivered_from_archive = False

        # ۱) ارسال آنی از کانال آرشیو دائمی مشترک (۰ بایت مصرف Railway)
        arch_ch = int(res.get("archive_channel_id") or 0)
        arch_mid = int(res.get("archive_message_id") or 0)
        if arch_ch and arch_mid:
            try:
                await _tg_retry(
                    lambda c=arch_ch, m=arch_mid: bot.copy_message(
                        chat_id=chat_id,
                        from_chat_id=c,
                        message_id=m,
                        caption=caption,
                        parse_mode=ParseMode.HTML,
                        reply_to_message_id=reply_to_id,
                    ),
                    retries=2,
                )
                delivered_from_archive = True
            except TelegramError as exc:
                logger.warning("Archive copy_message failed (%s); falling back to live download", exc)
                res = await find_and_prepare_music({**req, "_skip_archive": True})
                title_en = res["title_en"]
                title_disp = res.get("title_display") or title_en
                artist_disp = res.get("artist_display") or ""
                header_line = f"{title_disp} — {artist_disp}" if artist_disp else title_disp
                caption = f"🎵 <b>{html.escape(header_line)}</b>\n🤖 {BOT_USERNAME}"
                safe_fname = re.sub(r"[^\w\s\-.()]+", "", title_en).strip() or "Music"
                filename = f"{safe_fname} - {BOT_USERNAME}.mp3"

                # اگر Worker نسخه تازه را مجدداً در کانال آرشیو آپلود کرده باشد، با آیدی جدید کپی کن
                new_arch_ch = int(res.get("archive_channel_id") or 0)
                new_arch_mid = int(res.get("archive_message_id") or 0)
                if new_arch_ch and new_arch_mid and (new_arch_ch != arch_ch or new_arch_mid != arch_mid):
                    try:
                        await _tg_retry(
                            lambda c=new_arch_ch, m=new_arch_mid: bot.copy_message(
                                chat_id=chat_id,
                                from_chat_id=c,
                                message_id=m,
                                caption=caption,
                                parse_mode=ParseMode.HTML,
                                reply_to_message_id=reply_to_id,
                            ),
                            retries=2,
                        )
                        delivered_from_archive = True
                    except TelegramError as exc2:
                        logger.warning("Fresh archive copy_message also failed: %s", exc2)

        if not delivered_from_archive:
            if res.get("cached_file_id"):
                await _tg_retry(
                    lambda: bot.send_audio(
                        chat_id=chat_id,
                        audio=res["cached_file_id"],
                        caption=caption,
                        parse_mode=ParseMode.HTML,
                        reply_to_message_id=reply_to_id,
                    ),
                    retries=3,
                )
            elif res.get("mp3_bytes"):
                sent = await _tg_retry(
                    lambda: bot.send_audio(
                        chat_id=chat_id,
                        audio=io.BytesIO(res["mp3_bytes"]),
                        filename=filename,
                        title=title_en,
                        performer=(res.get("artist_en") or artist_disp or BOT_USERNAME),
                        duration=res.get("duration") or None,
                        thumbnail=io.BytesIO(res["thumb_bytes"]) if res.get("thumb_bytes") else None,
                        caption=caption,
                        parse_mode=ParseMode.HTML,
                        reply_to_message_id=reply_to_id,
                        write_timeout=120,
                        read_timeout=60,
                    ),
                    retries=3,
                )
                if sent.audio and sent.audio.file_id:
                    _fire_and_forget(
                        save_cached_music_entry(
                            res.get("artist_en", ""),
                            title_en,
                            {
                                "file_id": sent.audio.file_id,
                                "title_en": title_en,
                                "title_display": title_disp,
                                "artist_display": artist_disp,
                                "duration": res.get("duration"),
                            },
                        )
                    )
                if sent and sent.message_id:
                    _fire_and_forget(_archive_found_music_bg(bot, chat_id, sent.message_id, res, req))
            else:
                raise RuntimeError("فایل صوتی برای ارسال آماده نشد؛ لطفاً چند لحظه بعد دوباره امتحان کن.")

        rec_tag = f" via {req['recognized_by']}" if req.get("recognized_by") else ""
        bot_state.last_success_info = f"Music Search ({res['engine']}{rec_tag} | {title_en})"
        await _safe_delete(status_message)
        return res
    finally:
        draft_stop_event.set()
        stop_event.set()
        indicator_task.cancel()
        try:
            await indicator_task
        except asyncio.CancelledError:
            pass


async def _attach_bg_music_button(
    bot,
    sent_msg: Message | None,
    orig_msg_id: int,
    user_id: int,
    bg_task: asyncio.Task,
    has_tts_btn: bool,
) -> None:
    """حالت کافه: افزودن بی‌صدا و ظریف دکمه «موزیک پس‌زمینه» زیر پاسخ متنی"""
    if not sent_msg:
        if not bg_task.done():
            bg_task.cancel()
        return
    try:
        track_req = await asyncio.wait_for(bg_task, timeout=10.0)
    except Exception:
        return
    if not track_req or not track_req.get("song_title_en"):
        return

    tok = f"bg_{user_id % 10000}_{int(time.time() * 1000) % 1_000_000}"
    lru_put(
        bot_state.music_search_pick_cache,
        tok,
        {
            **track_req,
            "orig_msg_id": orig_msg_id,
            "keep_msg": True,
        },
        MAX_PICK_CACHE,
    )

    title_lbl = (track_req.get("song_title_fa") or track_req["song_title_en"])[:28]
    rows: list[list[InlineKeyboardButton]] = []
    if has_tts_btn:
        rows.append([InlineKeyboardButton("🔊 شنیدن این پاسخ با ویس", callback_data="tts_this")])
    rows.append([
        InlineKeyboardButton(
            f"🎵 موزیک پس‌زمینه: {title_lbl} (دانلود)",
            callback_data=f"ms:pick:{tok}",
        )
    ])
    try:
        await bot.edit_message_reply_markup(
            chat_id=sent_msg.chat_id,
            message_id=sent_msg.message_id,
            reply_markup=InlineKeyboardMarkup(rows),
        )
    except TelegramError:
        pass


async def _attach_social_music_button(
    bot,
    sent_msg: Message,
    media_bytes: bytes,
    media_ext: str,
    duration_hint: int,
    fallback_meta: dict | None,
    user_id: int,
) -> None:
    """تشخیص بی‌صدای موزیک روی محتوای دانلودشده سوشال و افزودن دکمه شیشه‌ای زیر آن در صورت وجود موزیک"""
    found_req = None
    try:
        found_req = await recognize_music_from_media_bytes(
            media_bytes,
            ext=media_ext,
            allow_humming=True,
            duration_hint=duration_hint,
        )
    except Exception as exc:
        logger.warning("Social media music detect failed: %s", exc)

    if not found_req and fallback_meta:
        found_req = fallback_meta

    if not found_req or not found_req.get("song_title_en"):
        return

    tok = f"sm_{user_id % 10000}_{int(time.time() * 1000) % 1_000_000}"
    lru_put(
        bot_state.music_search_pick_cache,
        tok,
        {
            **found_req,
            "orig_msg_id": sent_msg.message_id,
            "keep_msg": True,
        },
        MAX_PICK_CACHE,
    )

    title_lbl = (found_req.get("song_title_fa") or found_req["song_title_en"])[:24]
    btn_text = f"🎵 دانلود موزیک این ویدیو · {title_lbl}"
    try:
        await bot.edit_message_reply_markup(
            chat_id=sent_msg.chat_id,
            message_id=sent_msg.message_id,
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton(btn_text[:60], callback_data=f"ms:pick:{tok}")]
            ]),
        )
    except TelegramError as exc:
        logger.warning("Failed to attach social music button: %s", exc)


async def music_search_callback_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    user_id = update.effective_user.id
    chat_id = query.message.chat_id
    parts = (query.data or "").split(":")
    action = parts[1] if len(parts) > 1 else ""

    if action == "close":
        try:
            await query.answer("بسته شد.")
        except TelegramError:
            pass
        await _safe_delete(query.message)
        return

    if action == "pick" and len(parts) > 2:
        token = parts[2]
        item = lru_get(bot_state.music_search_pick_cache, token)
        if not item:
            try:
                await query.answer("این لیست منقضی شده است؛ لطفاً دوباره درخواست بده.", show_alert=True)
            except TelegramError:
                pass
            return

        if user_id in bot_state.active_music_search_users:
            try:
                await query.answer("⏳ یک موزیک دیگر برای شما در حال آماده‌سازی است؛ چند لحظه صبر کن.", show_alert=True)
            except TelegramError:
                pass
            return

        bot_state.active_music_search_users.add(user_id)
        try:
            try:
                await query.answer(f"🎧 در حال دانلود «{item.get('song_title_fa') or item['song_title_en']}»...")
            except TelegramError:
                pass
            await _deliver_found_music(
                context.bot,
                chat_id=chat_id,
                user_id=user_id,
                reply_to_id=item.get("orig_msg_id"),
                req=item,
                is_private=(query.message.chat.type == "private"),
            )
            if not item.get("keep_msg"):
                await _safe_delete(query.message)
        except Exception as exc:
            logger.error("خطا در دانلود موزیک انتخابی: %s", exc)
            err_txt = _format_user_error(
                user_id,
                exc,
                "نتونستم این موزیک رو الان ارسال کنم؛ لطفاً کمی بعد دوباره امتحان کن.",
            )
            try:
                await context.bot.send_message(
                    chat_id=chat_id,
                    text=err_txt,
                    reply_to_message_id=item.get("orig_msg_id"),
                )
            except TelegramError:
                pass
        finally:
            bot_state.active_music_search_users.discard(user_id)
        return

    try:
        await query.answer()
    except TelegramError:
        pass
