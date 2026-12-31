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
    _call_fast_json_llm,
    clean_english_title,
    fetch_track_options,
    find_and_prepare_music,
    save_cached_music_entry,
    save_permanent_archive_entry,
)

logger = logging.getLogger(__name__)

_PERSIAN_CHAR_RE = re.compile(r"[\u0600-\u06FF]")


def _norm_key_part(text: str) -> str:
    s = (text or "").strip().lower().replace("ي", "ی").replace("ك", "ک").replace("\u200c", " ")
    s = re.sub(r"[^\w\s\u0600-\u06FF]+", " ", s)
    return re.sub(r"\s+", " ", s).strip()


async def _llm_suggest_music_tracks(
    raw_user_text: str,
    req: dict,
    limit: int = 3,
    wrong_artist_hint: bool = False,
) -> list[dict]:
    """پیشنهاد حداکثر ۳ آهنگ واقعی و معتبر هنگام غلط املایی، عبارت ناقص یا اشتباه بودن نام خواننده"""
    sys_prompt = (
        "You are a Persian & international music expert for a Telegram music bot.\n"
        "The user's song request either had a typo, was incomplete/ambiguous (e.g. 'دانلود آهنگ یه'), "
        "or paired a real song with the WRONG artist (e.g. 'گل یخ شادمهر عقیلی' when the real singer is 'کوروش یغمایی').\n"
        f"Return ONLY valid JSON with up to {limit} REAL, famous, verified songs the user most likely meant:\n"
        "{\n"
        '  "suggestions": [\n'
        "    {\n"
        '      "song_title_en": "Official English or Finglish title in Title Case (ASCII only)",\n'
        '      "artist_en": "Official English or Finglish artist name in Title Case (ASCII only)",\n'
        '      "song_title_fa": "Persian song title if Persian song else empty",\n'
        '      "artist_fa": "Persian artist name if Persian song else empty",\n'
        '      "is_persian": true\n'
        "    }\n"
        "  ]\n"
        "}\n\n"
        "Strict rules:\n"
        "- NEVER invent fake songs or fake artist collaborations.\n"
        "- Every item MUST have both a real non-empty song title AND its real non-empty artist.\n"
        "- If the user wrote a real song title with the wrong artist, put the REAL original singer of that song FIRST, "
        "then other real songs with a similar title or well-known songs by the mentioned artist.\n"
        "- If the user made a spelling typo or typed a short/incomplete phrase, suggest the 3 most likely real songs matching it."
    )

    hint_lines = [f"متن اصلی کاربر: {raw_user_text or req.get('raw_query') or ''}"]
    if req.get("song_title_fa") or req.get("song_title_en"):
        hint_lines.append(f"عنوان استخراج‌شده: {req.get('song_title_fa') or ''} / {req.get('song_title_en') or ''}")
    if req.get("artist_fa") or req.get("artist_en"):
        hint_lines.append(f"خواننده نوشته‌شده توسط کاربر: {req.get('artist_fa') or ''} / {req.get('artist_en') or ''}")
    if wrong_artist_hint:
        hint_lines.append(
            "توجه: جستجوی دقیق ترکیب این آهنگ و خواننده نتیجه‌ای نداشت (احتمالاً خواننده اشتباه است یا غلط املایی دارد)."
        )

    parsed = await _call_fast_json_llm(sys_prompt, "\n".join(hint_lines))
    if not isinstance(parsed, dict) or not isinstance(parsed.get("suggestions"), list):
        return []

    out: list[dict] = []
    for item in parsed["suggestions"]:
        if not isinstance(item, dict):
            continue
        t_fa = str(item.get("song_title_fa") or "").strip()
        a_fa = str(item.get("artist_fa") or "").strip()
        raw_t_en = str(item.get("song_title_en") or "").strip()
        raw_a_en = str(item.get("artist_en") or "").strip()
        t_en = clean_english_title(raw_t_en, t_fa) if (raw_t_en or t_fa) else ""
        a_en = clean_english_title(raw_a_en, a_fa) if (raw_a_en or a_fa) else ""
        if not t_en or not a_en:
            continue
        is_fa = bool(item.get("is_persian")) or bool(_PERSIAN_CHAR_RE.search(t_fa + a_fa))
        query_fa = f"دانلود آهنگ {t_fa or t_en} {a_fa or a_en}".strip() if is_fa else ""
        out.append({
            "is_ambiguous": False,
            "is_persian": is_fa,
            "is_remix": bool(req.get("is_remix")),
            "song_title_en": t_en,
            "artist_en": a_en,
            "song_title_fa": t_fa,
            "artist_fa": a_fa,
            "query_fa": query_fa,
            "cover_url": "",
            "raw_query": f"{t_fa or t_en} {a_fa or a_en}".strip(),
        })
        if len(out) >= limit:
            break
    return out


async def suggest_music_candidates(
    req: dict,
    raw_user_text: str = "",
    limit: int = 3,
    drop_artist: bool = False,
) -> list[dict]:
    """
    پیشنهاد دقیق ۳ آهنگ واقعی هنگام نامشخص بودن درخواست، غلط املایی یا خواننده اشتباه:
    - در حالت drop_artist=True (وقتی دانلود با خواننده کاربر شکست خورد): جستجو بدون خواننده + پیشنهاد هوشمند LLM.
    - در حالت مبهم/غلط املایی: ترکیب هم‌زمان iTunes/Deezer/Serper با پیشنهاد هوشمند LLM.
    """
    search_req = dict(req)
    failed_en = ""
    failed_fa = ""
    if drop_artist:
        failed_en = f"{_norm_key_part(req.get('artist_en', ''))}::{_norm_key_part(req.get('song_title_en', ''))}"
        failed_fa = f"{_norm_key_part(req.get('artist_fa', ''))}::{_norm_key_part(req.get('song_title_fa', ''))}"
        search_req["artist_en"] = ""
        search_req["artist_fa"] = ""
        if search_req.get("song_title_fa"):
            search_req["query_fa"] = f"دانلود آهنگ {search_req['song_title_fa']}".strip()

    has_searchable_term = bool(
        search_req.get("song_title_en")
        or search_req.get("song_title_fa")
        or search_req.get("artist_en")
        or search_req.get("artist_fa")
    )

    tasks: list = []
    if has_searchable_term:
        tasks.append(fetch_track_options(search_req, limit=limit + 2))
    else:
        async def _empty() -> list[dict]:
            return []
        tasks.append(_empty())

    tasks.append(
        _llm_suggest_music_tracks(
            raw_user_text or str(req.get("raw_query") or ""),
            req,
            limit=limit,
            wrong_artist_hint=drop_artist,
        )
    )

    res_search, res_llm = await asyncio.gather(*tasks, return_exceptions=True)
    search_opts = res_search if isinstance(res_search, list) else []
    llm_opts = res_llm if isinstance(res_llm, list) else []

    # اگر خواننده اشتباه بوده یا عنوان خیلی کوتاه/ناقص بوده (مثل «یه»)، پیشنهاد هوشمند LLM اولویت بالاتری دارد
    title_probe = (req.get("song_title_fa") or req.get("song_title_en") or "").strip()
    prefer_llm_first = drop_artist or (len(title_probe) <= 3 and not (req.get("artist_fa") or req.get("artist_en")))
    ordered_pool = (llm_opts + search_opts) if prefer_llm_first else (search_opts + llm_opts)

    picked: list[dict] = []
    seen_en: set[str] = set()
    seen_fa: set[str] = set()

    for opt in ordered_pool:
        if not isinstance(opt, dict):
            continue
        t_en = str(opt.get("song_title_en") or "").strip()
        a_en = str(opt.get("artist_en") or "").strip()
        t_fa = str(opt.get("song_title_fa") or "").strip()
        a_fa = str(opt.get("artist_fa") or "").strip()
        if not (t_en or t_fa) or not (a_en or a_fa):
            continue

        k_en = f"{_norm_key_part(a_en)}::{_norm_key_part(t_en)}" if (a_en and t_en) else ""
        k_fa = f"{_norm_key_part(a_fa)}::{_norm_key_part(t_fa)}" if (a_fa and t_fa) else ""

        if drop_artist and ((k_en and k_en == failed_en) or (k_fa and k_fa == failed_fa)):
            continue
        if (k_en and k_en in seen_en) or (k_fa and k_fa in seen_fa):
            continue

        if k_en:
            seen_en.add(k_en)
        if k_fa:
            seen_fa.add(k_fa)

        picked.append({**opt, "is_ambiguous": False})
        if len(picked) >= limit:
            break

    return picked


def build_music_suggestions_markup(
    options: list[dict],
    user_id: int,
    orig_msg_id: int,
) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    base_ts = int(time.time() * 1000) % 1_000_000
    for idx, opt in enumerate(options):
        tok = f"{user_id % 10000}_{base_ts}_{idx}"
        lru_put(
            bot_state.music_search_pick_cache,
            tok,
            {**opt, "orig_msg_id": orig_msg_id},
            MAX_PICK_CACHE,
        )
        t_lbl = opt.get("song_title_fa") or opt["song_title_en"]
        a_lbl = opt.get("artist_fa") or opt.get("artist_en") or ""
        lbl = f"🎵 {t_lbl} — {a_lbl}" if a_lbl else f"🎵 {t_lbl}"
        rows.append([InlineKeyboardButton(lbl[:60], callback_data=f"ms:pick:{tok}")])
    rows.append([InlineKeyboardButton("❌ بستن", callback_data="ms:close")])
    return InlineKeyboardMarkup(rows)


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
