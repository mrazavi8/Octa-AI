from __future__ import annotations

import asyncio
import html
import io
import logging
import time

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Message, Update
from telegram.constants import ChatAction, ParseMode
from telegram.error import BadRequest, TelegramError
from telegram.ext import ContextTypes

from config import BOT_USERNAME
from handlers.state import (
    MAX_SAMPLE_MSG_CACHE,
    MAX_VOICE_ORIGIN_CACHE,
    bot_state,
    lru_get,
    lru_put,
)
from handlers.utils import (
    _build_rtl_pagination_row,
    _fire_and_forget,
    _format_user_error,
    _maybe_await,
    _safe_delete,
    _tg_retry,
    _voice_recording_indicator,
    record_tts_demand,
)
from services.audio import build_tts_cache_key, generate_persian_voice
from services.storage import (
    delete_tts_cache_file_id,
    ensure_tts_latency_loaded,
    get_tts_cache_file_id,
    register_user,
    save_tts_cache_file_id,
    should_show_voice_tip_today,
)
from services.voices import (
    ensure_voices_loaded,
    find_voice_page_index,
    gender_emoji,
    gender_label,
    get_active_voice,
    get_opposite_gender_voice,
    get_ordered_visible_voices,
    get_sample_file_id,
    get_top_popular_keys,
    get_user_recent_voices,
    get_user_voice_prefs,
    get_visible_catalog,
    get_visible_voices_by_gender,
    get_voice_badges,
    get_voice_by_key,
    is_multi_voice_mode,
    is_voice_new,
    paginate_voices,
    record_user_recent_voice,
    record_voice_usage,
    save_sample_file_id,
    set_user_default_gender,
    set_user_default_voice,
    voice_display_name,
)

logger = logging.getLogger(__name__)


def _build_setvoice_home_view(prefs: dict) -> tuple[str, InlineKeyboardMarkup]:
    active = get_active_voice(prefs)
    rows: list[list[InlineKeyboardButton]] = []

    if not is_multi_voice_mode():
        text = (
            "🎙 <b>انتخاب گوینده پیش‌فرض ویس‌ها</b>\n"
            f"گوینده فعال شما: <b>{html.escape(active['name'])} ({gender_label(active['gender'])})</b>\n\n"
            "با زدن روی نام گوینده، صدای پیش‌فرض شما تغییر می‌کند.\n"
            "برای شنیدن تست صدا قبل از انتخاب، دکمه «🎧 نمونه» را بزنید."
        )
        for v in get_visible_catalog():
            mark = "✅ " if v["key"] == active["key"] else ""
            label = f"{mark}{gender_emoji(v['gender'])} {v['name']} · {gender_label(v['gender'])}"
            rows.append([
                InlineKeyboardButton("🎧 نمونه", callback_data=f"sv:smp:{v['key']}"),
                InlineKeyboardButton(label, callback_data=f"sv:pick:{v['key']}:0"),
            ])
        rows.append([InlineKeyboardButton("❌ بستن", callback_data="sv:close")])
        return text, InlineKeyboardMarkup(rows)

    f_list = get_ordered_visible_voices("female")
    m_list = get_ordered_visible_voices("male")
    f_voice = get_voice_by_key(prefs["female_voice"])
    m_voice = get_voice_by_key(prefs["male_voice"])

    text = (
        "🎙 <b>انتخاب گوینده پیش‌فرض ویس‌ها</b>\n"
        f"• حالت فعال فعلی: <b>{gender_label(active['gender'])} ({html.escape(active['name'])})</b>\n"
        f"• جایگاه خانم: <b>{html.escape(f_voice['name']) if f_voice else '—'}</b> | "
        f"جایگاه آقا: <b>{html.escape(m_voice['name']) if m_voice else '—'}</b>\n\n"
        "برای تغییر جنسیت پیش‌فرض یا مشاهده لیست گوینده‌های هر دسته، گزینه مورد نظر را انتخاب کنید:"
    )

    if f_list and m_list:
        f_def_mark = " ✅" if prefs["default_gender"] == "female" else ""
        m_def_mark = " ✅" if prefs["default_gender"] == "male" else ""
        rows.append([
            InlineKeyboardButton(f"👨 پیش‌فرض: آقا{m_def_mark}", callback_data="sv:gen:m"),
            InlineKeyboardButton(f"👩 پیش‌فرض: خانم{f_def_mark}", callback_data="sv:gen:f"),
        ])

    if m_list:
        m_cur = m_voice["name"] if m_voice else m_list[0]["name"]
        rows.append([
            InlineKeyboardButton(
                f"👨 لیست گوینده‌های آقا ({len(m_list)} صدا · فعلی: {m_cur}) ◀️",
                callback_data="sv:list:m",
            )
        ])
    if f_list:
        f_cur = f_voice["name"] if f_voice else f_list[0]["name"]
        rows.append([
            InlineKeyboardButton(
                f"👩 لیست گوینده‌های خانم ({len(f_list)} صدا · فعلی: {f_cur}) ◀️",
                callback_data="sv:list:f",
            )
        ])

    rows.append([InlineKeyboardButton("❌ بستن", callback_data="sv:close")])
    return text, InlineKeyboardMarkup(rows)


def _build_setvoice_list_view(
    prefs: dict,
    tab: str,
    page: int | None = None,
) -> tuple[str, InlineKeyboardMarkup]:
    if not is_multi_voice_mode():
        return _build_setvoice_home_view(prefs)

    if tab not in ("female", "male") or not get_visible_voices_by_gender(tab):
        tab = "female" if get_visible_voices_by_gender("female") else "male"

    f_list = get_ordered_visible_voices("female")
    m_list = get_ordered_visible_voices("male")
    ordered = f_list if tab == "female" else m_list
    pages = paginate_voices(ordered)

    selected_slot_key = prefs["female_voice"] if tab == "female" else prefs["male_voice"]
    if page is None:
        cur_page = find_voice_page_index(pages, selected_slot_key)
    else:
        cur_page = max(0, min(len(pages) - 1, page))

    page_items = pages[cur_page] if pages else []
    start_num = sum(len(p) for p in pages[:cur_page]) + 1 if page_items else 0
    end_num = start_num + len(page_items) - 1 if page_items else 0

    slot_voice = get_voice_by_key(selected_slot_key)
    pop_keys = set(get_top_popular_keys(tab, limit=2))
    has_pop = bool(pop_keys)
    has_new = any(is_voice_new(v) for v in ordered)

    legend_parts = []
    if has_pop:
        legend_parts.append("🔥 پرطرفدار")
    if has_new:
        legend_parts.append("🆕 جدید")
    legend_line = f"\n<i>{' | '.join(legend_parts)}</i>" if legend_parts else ""
    range_line = f"\n• نمایش <b>{start_num} تا {end_num}</b> از <b>{len(ordered)}</b> گوینده" if len(pages) > 1 else ""

    text = (
        f"{gender_emoji(tab)} <b>لیست گوینده‌های {gender_label(tab)} ({len(ordered)} صدا)</b>\n"
        f"• انتخاب فعلی این دسته: <b>{html.escape(slot_voice['name']) if slot_voice else '—'}</b>"
        f"{range_line}{legend_line}\n\n"
        "برای تست هر صدا روی «🎧 نمونه» بزنید و با زدن روی نام گوینده، پیش‌فرض را تغییر دهید."
    )

    rows: list[list[InlineKeyboardButton]] = []
    tab_code = "f" if tab == "female" else "m"
    for v in page_items:
        mark = "✅ " if v["key"] == selected_slot_key else ""
        badges = get_voice_badges(v, pop_keys)
        label = f"{mark}{badges}{voice_display_name(v)}"
        rows.append([
            InlineKeyboardButton("🎧 نمونه", callback_data=f"sv:smp:{v['key']}"),
            InlineKeyboardButton(label, callback_data=f"sv:pick:{v['key']}:{cur_page}"),
        ])

    nav_row = _build_rtl_pagination_row(
        pages,
        cur_page,
        next_cb=f"sv:list:{tab_code}:{cur_page + 1}",
        prev_cb=f"sv:list:{tab_code}:{cur_page - 1}",
        noop_cb="sv:noop",
    )
    if nav_row:
        rows.append(nav_row)

    other_list = m_list if tab == "female" else f_list
    if other_list:
        other_code = "m" if tab == "female" else "f"
        other_lbl = f"👨 لیست آقایان ({len(m_list)})" if tab == "female" else f"👩 لیست خانم‌ها ({len(f_list)})"
        rows.append([
            InlineKeyboardButton(other_lbl, callback_data=f"sv:list:{other_code}"),
            InlineKeyboardButton("↩️ بازگشت", callback_data="sv:home"),
        ])
    else:
        rows.append([InlineKeyboardButton("↩️ بازگشت", callback_data="sv:home")])

    rows.append([InlineKeyboardButton("❌ بستن", callback_data="sv:close")])
    return text, InlineKeyboardMarkup(rows)


def _build_voice_msg_markup(
    prefs: dict, current_voice: dict
) -> InlineKeyboardMarkup | None:
    rows: list[list[InlineKeyboardButton]] = []
    opp = get_opposite_gender_voice(prefs, current_voice["gender"])
    if opp:
        rows.append([
            InlineKeyboardButton(
                f"{gender_emoji(opp['gender'])} شنیدن با صدای {gender_label(opp['gender'])} ({opp['name']})",
                callback_data=f"vc:gen:{opp['key']}",
            )
        ])

    if is_multi_voice_mode():
        exclude = {current_voice["key"]}
        if opp:
            exclude.add(opp["key"])
        recent = get_user_recent_voices(prefs, exclude_keys=exclude, limit=2)
        if recent:
            rows.append([
                InlineKeyboardButton(f"🕒 {rv['name']}", callback_data=f"vc:use:{rv['key']}")
                for rv in reversed(recent)
            ])
        tab_code = "f" if current_voice["gender"] == "female" else "m"
        rows.append([
            InlineKeyboardButton(
                "🎭 انتخاب از لیست صداها",
                callback_data=f"vc:list:{tab_code}",
            )
        ])
    return InlineKeyboardMarkup(rows) if rows else None


def _build_inline_voice_picker(
    tab: str,
    current_key: str,
    voice_msg_id: int,
    page: int | None = None,
) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    f_list = get_ordered_visible_voices("female")
    m_list = get_ordered_visible_voices("male")

    if tab not in ("female", "male") or not (f_list if tab == "female" else m_list):
        tab = "female" if f_list else "male"

    ordered = f_list if tab == "female" else m_list
    pages = paginate_voices(ordered)
    if page is None:
        cur_page = find_voice_page_index(pages, current_key)
    else:
        cur_page = max(0, min(len(pages) - 1, page))

    pop_keys = set(get_top_popular_keys(tab, limit=2))
    tab_code = "f" if tab == "female" else "m"
    for v in (pages[cur_page] if pages else []):
        mark = "✅ " if v["key"] == current_key else ""
        badges = get_voice_badges(v, pop_keys)
        rows.append([
            InlineKeyboardButton("🎧 نمونه", callback_data=f"vc:smp:{v['key']}:{voice_msg_id}"),
            InlineKeyboardButton(
                f"{mark}{badges}{voice_display_name(v)}",
                callback_data=f"vc:use:{v['key']}",
            ),
        ])

    nav_row = _build_rtl_pagination_row(
        pages,
        cur_page,
        next_cb=f"vc:list:{tab_code}:{cur_page + 1}",
        prev_cb=f"vc:list:{tab_code}:{cur_page - 1}",
        noop_cb="sv:noop",
    )
    if nav_row:
        rows.append(nav_row)

    other_list = m_list if tab == "female" else f_list
    if other_list:
        other_code = "m" if tab == "female" else "f"
        other_lbl = f"👨 لیست آقایان ({len(m_list)})" if tab == "female" else f"👩 لیست خانم‌ها ({len(f_list)})"
        rows.append([
            InlineKeyboardButton(other_lbl, callback_data=f"vc:list:{other_code}"),
            InlineKeyboardButton("↩️ بازگشت", callback_data=f"vc:back:{current_key}"),
        ])
    else:
        rows.append([InlineKeyboardButton("↩️ بازگشت", callback_data=f"vc:back:{current_key}")])
    return InlineKeyboardMarkup(rows)


async def _send_voice_sample(
    bot,
    chat_id: int,
    user_id: int,
    voice: dict,
    quick_btn: InlineKeyboardButton | None = None,
    nav_mode: str | None = None,
    origin_voice_msg_id: str | int | None = None,
) -> None:
    prev = bot_state.user_sample_msg_cache.pop(user_id, None)
    if prev:
        try:
            await bot.delete_message(chat_id=prev[0], message_id=prev[1])
        except TelegramError:
            pass

    badges = get_voice_badges(voice) if not voice.get("hidden") else ""
    caption = (
        f"🎧 <b>نمونه صدای {badges}{html.escape(voice['name'])}</b> ({gender_label(voice['gender'])})\n"
        f"🤖 {BOT_USERNAME}"
    )

    kb_rows: list[list[InlineKeyboardButton]] = []
    if quick_btn:
        kb_rows.append([quick_btn])

    if nav_mode in ("sv", "vc"):
        ordered = get_ordered_visible_voices(voice["gender"])
        idx = next((i for i, v in enumerate(ordered) if v["key"] == voice["key"]), -1)
        if idx >= 0 and len(ordered) > 1:
            next_v = ordered[(idx + 1) % len(ordered)]
            prev_v = ordered[(idx - 1) % len(ordered)]
            if nav_mode == "sv":
                next_cb = f"sv:smp:{next_v['key']}"
                prev_cb = f"sv:smp:{prev_v['key']}"
            else:
                next_cb = f"vc:smp:{next_v['key']}:{origin_voice_msg_id}"
                prev_cb = f"vc:smp:{prev_v['key']}:{origin_voice_msg_id}"

            if len(ordered) == 2:
                kb_rows.append([
                    InlineKeyboardButton(f"◀️ نمونه بعدی ({next_v['name']})", callback_data=next_cb)
                ])
            else:
                kb_rows.append([
                    InlineKeyboardButton(f"◀️ نمونه بعدی ({next_v['name']})", callback_data=next_cb),
                    InlineKeyboardButton("نمونه قبلی ▶️", callback_data=prev_cb),
                ])

    markup = InlineKeyboardMarkup(kb_rows) if kb_rows else None

    cached_fid = await get_sample_file_id(voice)
    if cached_fid:
        sent = await _tg_retry(
            lambda: bot.send_voice(
                chat_id=chat_id,
                voice=cached_fid,
                caption=caption,
                parse_mode=ParseMode.HTML,
                reply_markup=markup,
            )
        )
        lru_put(bot_state.user_sample_msg_cache, user_id, (chat_id, sent.message_id), MAX_SAMPLE_MSG_CACHE)
        return

    _fire_and_forget(bot.send_chat_action(chat_id=chat_id, action=ChatAction.RECORD_VOICE))
    ogg_bytes, _ = await generate_persian_voice(
        voice["sample_text"],
        gender=voice["gender"],
        voice_id=voice.get("reference_id", ""),
    )
    sent = await _tg_retry(
        lambda: bot.send_voice(
            chat_id=chat_id,
            voice=io.BytesIO(ogg_bytes),
            caption=caption,
            parse_mode=ParseMode.HTML,
            reply_markup=markup,
            write_timeout=60,
            read_timeout=60,
        )
    )
    lru_put(bot_state.user_sample_msg_cache, user_id, (chat_id, sent.message_id), MAX_SAMPLE_MSG_CACHE)
    if sent.voice and sent.voice.file_id:
        _fire_and_forget(save_sample_file_id(voice, sent.voice.file_id))


async def _send_tts_voice_reply(
    bot,
    chat_id: int,
    user_id: int,
    reply_to_id: int,
    source_msg_id: int,
    text: str,
    voice: dict,
    prefs: dict,
    is_private: bool,
    is_override: bool = False,
) -> Message:
    t_total = time.monotonic()
    lat = await ensure_tts_latency_loaded()
    content_key = build_tts_cache_key(
        text, gender=voice["gender"], voice_id=voice.get("reference_id", ""), latency=lat
    )
    cached_fid = await get_tts_cache_file_id(content_key) if content_key else None

    role_tag = "پیش‌فرض" if not is_override else (voice.get("style") or gender_label(voice["gender"]))
    caption = (
        f"🎙 <b>گوینده:</b> {html.escape(voice['name'])} ({html.escape(role_tag)})\n"
        f"🤖 {BOT_USERNAME}"
    )

    _fire_and_forget(record_voice_usage(voice["key"]))
    _fire_and_forget(record_user_recent_voice(user_id, voice["key"]))
    markup = _build_voice_msg_markup(prefs, voice)

    sent: Message | None = None
    if cached_fid:
        try:
            sent = await _tg_retry(
                lambda: bot.send_voice(
                    chat_id=chat_id,
                    voice=cached_fid,
                    caption=caption,
                    parse_mode=ParseMode.HTML,
                    reply_markup=markup,
                    reply_to_message_id=reply_to_id,
                ),
                retries=2,
            )
            bot_state.last_success_info = (
                f"TTS Cache Hit ({voice['name']} | {time.monotonic() - t_total:.2f}s)"
            )
        except BadRequest:
            # در صورت نامعتبر شدن file_id کش‌شده، خودکار پاک و مجدداً تولید می‌شود
            if content_key:
                _fire_and_forget(delete_tts_cache_file_id(content_key))
            cached_fid = None

    if sent is None:
        stop_event = asyncio.Event()
        draft_stop_event = asyncio.Event()
        indicator_task = asyncio.create_task(
            _voice_recording_indicator(bot, chat_id, stop_event, draft_stop_event, is_private=is_private)
        )
        try:
            ogg_bytes, engine = await generate_persian_voice(
                text, gender=voice["gender"], voice_id=voice.get("reference_id", ""), latency=lat
            )
            draft_stop_event.set()
            t_tg = time.monotonic()
            sent = await _tg_retry(
                lambda: bot.send_voice(
                    chat_id=chat_id,
                    voice=io.BytesIO(ogg_bytes),
                    caption=caption,
                    parse_mode=ParseMode.HTML,
                    reply_markup=markup,
                    reply_to_message_id=reply_to_id,
                    write_timeout=60,
                    read_timeout=60,
                ),
                retries=3,
            )
            tg_s = time.monotonic() - t_tg
            bot_state.last_success_info = f"TTS ({engine} | tg:{tg_s:.2f}s | {voice['name']})"
            if content_key and sent.voice and sent.voice.file_id:
                _fire_and_forget(save_tts_cache_file_id(content_key, sent.voice.file_id))
        finally:
            draft_stop_event.set()
            stop_event.set()
            indicator_task.cancel()
            try:
                await indicator_task
            except asyncio.CancelledError:
                pass

    lru_put(
        bot_state.voice_origin_cache,
        (chat_id, sent.message_id),
        {
            "text": text,
            "source_msg_id": source_msg_id,
            "voice_key": voice["key"],
        },
        MAX_VOICE_ORIGIN_CACHE,
    )

    if is_override and await should_show_voice_tip_today(user_id):
        tip_text = (
            f"💡 این ویس با صدای <b>{html.escape(voice['name'])}</b> ساخته شد.\n"
            "برای تغییر دائمی گوینده پیش‌فرض، دکمه زیر را بزن یا دستور /setvoice را باز کن."
        )
        tip_markup = InlineKeyboardMarkup([
            [
                InlineKeyboardButton(
                    f"📌 ثبت «{voice['name']}» به‌عنوان پیش‌فرض",
                    callback_data=f"vc:def:{voice['key']}",
                )
            ]
        ])
        try:
            await _tg_retry(
                lambda: bot.send_message(
                    chat_id=chat_id,
                    text=tip_text,
                    parse_mode=ParseMode.HTML,
                    reply_markup=tip_markup,
                    reply_to_message_id=sent.message_id,
                ),
                retries=2,
            )
        except TelegramError:
            pass

    return sent


async def setvoice_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg = update.message
    if not msg:
        return
    await ensure_voices_loaded()
    user_id = update.effective_user.id
    _fire_and_forget(register_user(user_id))
    prefs = await get_user_voice_prefs(user_id)
    text, markup = _build_setvoice_home_view(prefs)
    await _tg_retry(
        lambda: msg.reply_text(
            text,
            parse_mode=ParseMode.HTML,
            reply_markup=markup,
            reply_to_message_id=msg.message_id,
        )
    )


async def setvoice_callback_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    parts = (query.data or "").split(":")
    action = parts[1] if len(parts) > 1 else ""

    if action == "noop":
        try:
            await query.answer()
        except TelegramError:
            pass
        return

    if not query.message:
        try:
            await query.answer()
        except TelegramError:
            pass
        return

    await ensure_voices_loaded()
    user_id = update.effective_user.id
    chat_id = query.message.chat_id

    if action == "close":
        prefs = await get_user_voice_prefs(user_id)
        active = get_active_voice(prefs)
        try:
            await query.answer(f"گوینده فعال شما: {active['name']} ✅")
        except TelegramError:
            pass
        await _safe_delete(query.message)
        prev = bot_state.user_sample_msg_cache.pop(user_id, None)
        if prev:
            try:
                await context.bot.delete_message(chat_id=prev[0], message_id=prev[1])
            except TelegramError:
                pass
        return

    if action == "home":
        prefs = await get_user_voice_prefs(user_id)
        text, markup = _build_setvoice_home_view(prefs)
        try:
            await query.answer()
            await query.message.edit_text(text, parse_mode=ParseMode.HTML, reply_markup=markup)
        except TelegramError:
            pass
        return

    if action in ("list", "tab") and len(parts) > 2:
        tab = "female" if parts[2] in ("f", "female") else "male"
        req_page = int(parts[3]) if (len(parts) > 3 and parts[3].isdigit()) else None
        prefs = await get_user_voice_prefs(user_id)
        text, markup = _build_setvoice_list_view(prefs, tab=tab, page=req_page)
        try:
            await query.answer()
            await query.message.edit_text(text, parse_mode=ParseMode.HTML, reply_markup=markup)
        except TelegramError:
            pass
        return

    if action == "gen" and len(parts) > 2:
        gender = "female" if parts[2] in ("f", "female") else "male"
        prefs, active = await set_user_default_gender(user_id, gender)
        text, markup = _build_setvoice_home_view(prefs)
        try:
            await query.answer(f"پیش‌فرض روی {gender_label(gender)} ({active['name']}) ثبت شد ✅")
            await query.message.edit_text(text, parse_mode=ParseMode.HTML, reply_markup=markup)
        except TelegramError:
            pass
        return

    if action == "pick" and len(parts) > 2:
        stay_page = int(parts[3]) if (len(parts) > 3 and parts[3].isdigit()) else None
        prefs, voice = await set_user_default_voice(user_id, parts[2])
        _fire_and_forget(record_voice_usage(voice["key"]))
        if is_multi_voice_mode():
            text, markup = _build_setvoice_list_view(prefs, tab=voice["gender"], page=stay_page)
        else:
            text, markup = _build_setvoice_home_view(prefs)
        try:
            await query.answer(f"گوینده پیش‌فرض روی «{voice['name']}» ثبت شد ✅")
            await query.message.edit_text(text, parse_mode=ParseMode.HTML, reply_markup=markup)
        except TelegramError:
            pass
        return

    if action == "pick_s" and len(parts) > 2:
        _, voice = await set_user_default_voice(user_id, parts[2])
        _fire_and_forget(record_voice_usage(voice["key"]))
        try:
            await query.answer(f"گوینده پیش‌فرض روی «{voice['name']}» ثبت شد ✅")
            await query.message.edit_reply_markup(
                reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("✅ به‌عنوان پیش‌فرض انتخاب شد", callback_data="sv:noop")]])
            )
        except TelegramError:
            pass
        return

    if action == "smp" and len(parts) > 2:
        voice = get_voice_by_key(parts[2])
        if not voice or voice.get("hidden"):
            await query.answer("گوینده مورد نظر یافت نشد.", show_alert=True)
            return
        try:
            await query.answer(f"🎧 در حال ارسال نمونه صدای {voice['name']}...")
            await _send_voice_sample(
                context.bot,
                chat_id,
                user_id,
                voice,
                quick_btn=InlineKeyboardButton(
                    f"✅ انتخاب «{voice['name']}» به‌عنوان پیش‌فرض",
                    callback_data=f"sv:pick_s:{voice['key']}",
                ),
                nav_mode="sv",
            )
        except Exception as exc:
            logger.error("خطا در ارسال نمونه صدا: %s", exc)
            try:
                await context.bot.send_message(chat_id=chat_id, text="ارسال نمونه صدا با خطا مواجه شد؛ دوباره امتحان کن.")
            except TelegramError:
                pass
        return

    try:
        await query.answer()
    except TelegramError:
        pass


async def tts_callback_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await ensure_voices_loaded()
    query = update.callback_query
    user_id = update.effective_user.id
    _fire_and_forget(register_user(user_id))

    if user_id in bot_state.active_tts_users:
        try:
            await query.answer("⏳ یک ویس برای شما در حال ضبط است؛ چند لحظه صبر کن.", show_alert=True)
        except TelegramError:
            pass
        return

    key = (query.message.chat_id, query.message.message_id)
    text = lru_get(bot_state.tts_reply_cache, key) or (query.message.text or "")
    if not text.strip():
        try:
            await query.answer("متن این پیام برای تبدیل به صدا در دسترس نیست.", show_alert=True)
        except TelegramError:
            pass
        return

    bot_state.active_tts_users.add(user_id)
    try:
        _fire_and_forget(_maybe_await(record_tts_demand(text)))
        try:
            await query.answer("🎙 در حال ضبط صدا...")
        except TelegramError:
            pass

        prefs = await get_user_voice_prefs(user_id)
        voice = get_active_voice(prefs)
        await _send_tts_voice_reply(
            context.bot,
            chat_id=query.message.chat_id,
            user_id=user_id,
            reply_to_id=query.message.message_id,
            source_msg_id=query.message.message_id,
            text=text,
            voice=voice,
            prefs=prefs,
            is_private=(query.message.chat.type == "private"),
            is_override=False,
        )
    except Exception as exc:
        logger.error("خطا در دکمه ویس: %s", exc)
        err_reply = _format_user_error(
            user_id, exc, "تولید ویس با خطا مواجه شد؛ لطفاً دوباره امتحان کن."
        )
        try:
            await query.message.reply_text(err_reply, reply_to_message_id=query.message.message_id)
        except TelegramError:
            pass
    finally:
        bot_state.active_tts_users.discard(user_id)


async def voice_action_callback_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await ensure_voices_loaded()
    query = update.callback_query
    user_id = update.effective_user.id
    chat_id = query.message.chat_id
    msg_id = query.message.message_id
    parts = (query.data or "").split(":")
    action = parts[1] if len(parts) > 1 else ""

    if action == "def" and len(parts) > 2:
        _, voice = await set_user_default_voice(user_id, parts[2])
        _fire_and_forget(record_voice_usage(voice["key"]))
        try:
            await query.answer(f"گوینده «{voice['name']}» به‌عنوان پیش‌فرض ثبت شد ✅")
            await query.message.edit_reply_markup(
                reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton(f"✅ «{voice['name']}» به‌عنوان پیش‌فرض ثبت شد", callback_data="sv:noop")]])
            )
        except TelegramError:
            pass
        return

    if action == "list" and len(parts) > 2:
        tab = "female" if parts[2] in ("f", "female") else "male"
        req_page = int(parts[3]) if (len(parts) > 3 and parts[3].isdigit()) else None
        origin = lru_get(bot_state.voice_origin_cache, (chat_id, msg_id)) or {}
        current_key = origin.get("voice_key", "")
        markup = _build_inline_voice_picker(tab, current_key, voice_msg_id=msg_id, page=req_page)
        try:
            await query.answer()
            await query.message.edit_reply_markup(reply_markup=markup)
        except TelegramError:
            pass
        return

    if action == "back" and len(parts) > 2:
        prefs = await get_user_voice_prefs(user_id)
        current_voice = get_voice_by_key(parts[2]) or get_active_voice(prefs)
        markup = _build_voice_msg_markup(prefs, current_voice)
        try:
            await query.answer()
            await query.message.edit_reply_markup(reply_markup=markup)
        except TelegramError:
            pass
        return

    if action == "smp" and len(parts) > 3:
        voice = get_voice_by_key(parts[2])
        origin_voice_msg_id = parts[3]
        if not voice or voice.get("hidden"):
            await query.answer("گوینده یافت نشد.", show_alert=True)
            return
        try:
            await query.answer(f"🎧 در حال ارسال نمونه صدای {voice['name']}...")
            await _send_voice_sample(
                context.bot,
                chat_id,
                user_id,
                voice,
                quick_btn=InlineKeyboardButton(
                    f"🎙 خواندن پیام با صدای {voice['name']}",
                    callback_data=f"vc:use_s:{voice['key']}:{origin_voice_msg_id}",
                ),
                nav_mode="vc",
                origin_voice_msg_id=origin_voice_msg_id,
            )
        except Exception as exc:
            logger.error("خطا در نمونه صدا: %s", exc)
        return

    if action in ("gen", "use", "use_s") and len(parts) > 2:
        if user_id in bot_state.active_tts_users:
            try:
                await query.answer("⏳ یک ویس دیگر در حال ضبط است؛ چند لحظه صبر کن.", show_alert=True)
            except TelegramError:
                pass
            return

        target_voice = get_voice_by_key(parts[2])
        origin_msg_id = int(parts[3]) if (action == "use_s" and len(parts) > 3 and parts[3].isdigit()) else msg_id
        origin = lru_get(bot_state.voice_origin_cache, (chat_id, origin_msg_id))

        if not target_voice or target_voice.get("hidden") or not origin:
            try:
                await query.answer("این پیام قدیمی شده است؛ لطفاً دوباره دکمه ویس زیر متن اصلی را بزن.", show_alert=True)
            except TelegramError:
                pass
            return

        bot_state.active_tts_users.add(user_id)
        try:
            try:
                await query.answer(f"🎙 در حال ضبط با صدای {target_voice['name']}...")
            except TelegramError:
                pass

            if action == "use":
                prefs_tmp = await get_user_voice_prefs(user_id)
                orig_v = get_voice_by_key(origin.get("voice_key", "")) or get_active_voice(prefs_tmp)
                restored = _build_voice_msg_markup(prefs_tmp, orig_v)
                _fire_and_forget(query.message.edit_reply_markup(reply_markup=restored))

            prefs = await get_user_voice_prefs(user_id)
            active = get_active_voice(prefs)
            await _send_tts_voice_reply(
                context.bot,
                chat_id=chat_id,
                user_id=user_id,
                reply_to_id=origin["source_msg_id"],
                source_msg_id=origin["source_msg_id"],
                text=origin["text"],
                voice=target_voice,
                prefs=prefs,
                is_private=(query.message.chat.type == "private"),
                is_override=(target_voice["key"] != active["key"]),
            )
        except Exception as exc:
            logger.error("خطا در تغییر گوینده ویس: %s", exc)
            try:
                await context.bot.send_message(chat_id=chat_id, text="تولید ویس با گوینده جدید ناموفق بود؛ دوباره امتحان کن.")
            except TelegramError:
                pass
        finally:
            bot_state.active_tts_users.discard(user_id)
