from __future__ import annotations

import asyncio
import html

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ParseMode
from telegram.error import TelegramError
from telegram.ext import ContextTypes

from config import BRAND_NAME, DAILY_MUSIC_LIMIT
from handlers.state import bot_state
from handlers.utils import _fire_and_forget, _is_admin, _safe_delete, _tg_retry
from handlers.voice_ui import _build_setvoice_home_view
from services.currency import (
    get_market_snapshot,
    render_conversion_result,
    render_market_view,
)
from services.menu_builder import ensure_menu_loaded, get_menu_node, render_user_menu
from services.social_worker import handle_credits_command, is_worker_configured
from services.storage import clear_user_history, register_user
from services.translator import (
    get_user_tr_prefs,
    render_translator_panel,
    set_user_tr_lang,
    set_user_tr_tone,
)
from services.user_state import clear_user_state, get_user_state, set_user_state
from services.video_gen import build_video_coming_soon_card
from services.voices import ensure_voices_loaded, get_user_voice_prefs


async def start_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message:  # ویرایش پیام دستور
        return
    user_id = update.effective_user.id
    bot_state.admin_input_states.pop(user_id, None)
    await asyncio.gather(
        clear_user_history(user_id),
        clear_user_state(user_id),
        ensure_menu_loaded(),
    )
    _fire_and_forget(register_user(user_id))

    welcome_text = (
        f"سلام! 👋\n"
        f"من دستیار هوش مصنوعی چندرسانه‌ای <b>{html.escape(BRAND_NAME)}</b> هستم.\n\n"
        "کارهایی که می‌تونی همین الان از من بخوای:\n"
        "• 💬 <b>گفت‌وگو و تحلیل تصویر:</b> هر سؤال متنی، پیام فورواردی یا عکسی بفرست (حتی مقایسه دو عکس با ریپلای!).\n"
        "• 📥 <b>دانلود از اینستاگرام و شبکه‌های اجتماعی:</b> فقط لینک ریلز، پست، تیک‌تاک یا یوتیوب رو بفرست تا برات دانلود کنم (اگه آهنگ داشته باشه، دکمه دانلود موزیکش هم زیرش میاد!).\n"
        "• 🔎 <b>جستجو و ارسال عکس واقعی:</b> عکس هر محصول، برند یا مدلی رو بخوای از گوگل برات پیدا می‌کنم و می‌فرستم.\n"
        "• 🎧 <b>جستجو و تشخیص موزیک:</b> اسم آهنگ رو بگو یا روی لینک/ویدیو ریپلای کن و بگو «آهنگشو بفرست» تا موزیک کاملش رو برات بفرستم.\n"
        "• 🎤 <b>درک ویس:</b> ویس بفرست تا بفهمم و جواب بدم (حتی با ریپلای ویس روی عکس!).\n"
        "• 🎨 <b>ساخت و ادیت عکس:</b> بگو چی طراحی کنم یا روی عکست ریپلای کن و تغییرش رو بگو.\n"
        "• 🔊 <b>تولید ویس فارسی:</b> بنویس «این متنو برام بخون» یا دکمه زیر پیام‌ها رو بزن (انتخاب گوینده: /setvoice).\n"
        f"• 🎵 <b>ساخت موزیک اختصاصی:</b> سبک و فضای آهنگ مورد نظرت رو بگو (سهمیه روزانه: {DAILY_MUSIC_LIMIT} آهنگ).\n\n"
        "دستورات کاربردی: /menu | /setvoice | /credits | /reset"
    )
    _, markup = render_user_menu("root", BRAND_NAME)
    await _tg_retry(
        lambda: update.message.reply_text(
            welcome_text,
            parse_mode=ParseMode.HTML,
            reply_markup=markup,
            reply_to_message_id=update.message.message_id,
        )
    )


async def reset_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message:  # ویرایش پیام دستور نباید دوباره حافظه را پاک کند
        return
    user_id = update.effective_user.id
    bot_state.admin_input_states.pop(user_id, None)
    await asyncio.gather(clear_user_history(user_id), clear_user_state(user_id))
    _fire_and_forget(register_user(user_id))
    await _tg_retry(
        lambda: update.message.reply_text(
            "حافظه گفت‌وگو پاک شد. بفرما، از کجا شروع کنیم؟",
            reply_to_message_id=update.message.message_id,
        )
    )


async def menu_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg = update.message
    if not msg:
        return
    user_id = update.effective_user.id
    _fire_and_forget(register_user(user_id))
    await asyncio.gather(ensure_menu_loaded(), clear_user_state(user_id))
    text, markup = render_user_menu("root", BRAND_NAME)
    await _tg_retry(
        lambda: msg.reply_text(
            text,
            parse_mode=ParseMode.HTML,
            reply_markup=markup,
            reply_to_message_id=msg.message_id,
        )
    )


def _mode_exit_markup() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton("🏠 منوی اصلی", callback_data="mn:home"),
            InlineKeyboardButton("❌ انصراف", callback_data="mn:exit"),
        ]
    ])


async def _trigger_menu_action(update: Update, context: ContextTypes.DEFAULT_TYPE, action_key: str) -> None:
    query = update.callback_query
    msg = query.message
    user_id = update.effective_user.id
    chat_id = msg.chat_id

    if action_key == "setvoice":
        await ensure_voices_loaded()
        prefs = await get_user_voice_prefs(user_id)
        text, markup = _build_setvoice_home_view(prefs)
        try:
            await msg.edit_text(text, parse_mode=ParseMode.HTML, reply_markup=markup)
        except TelegramError:
            await context.bot.send_message(chat_id=chat_id, text=text, parse_mode=ParseMode.HTML, reply_markup=markup)
        return

    if action_key == "reset_chat":
        await asyncio.gather(clear_user_history(user_id), clear_user_state(user_id))
        _, markup = render_user_menu("root", BRAND_NAME)
        await msg.edit_text("🧹 حافظه گفت‌وگو پاک شد. بفرما، از کجا شروع کنیم؟", reply_markup=markup)
        return

    if action_key == "credits":
        await clear_user_state(user_id)
        if not is_worker_configured():
            await msg.edit_text(
                "⚠️ سرویس دانلودر هنوز پیکربندی نشده است.",
                reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("🏠 منوی اصلی", callback_data="mn:home")]]),
            )
            return
        await handle_credits_command(update, context)
        return

    if action_key == "video_gen":
        await clear_user_state(user_id)
        kb = InlineKeyboardMarkup([
            [InlineKeyboardButton("↩️ بازگشت به تولید محتوا", callback_data="mn:b:content")],
            [InlineKeyboardButton("🏠 منوی اصلی", callback_data="mn:home")],
        ])
        await msg.edit_text(build_video_coming_soon_card(is_admin=_is_admin(user_id)), parse_mode=ParseMode.HTML, reply_markup=kb)
        return

    if action_key == "currency":
        await set_user_state(user_id, "currency", {"tab": "fiat", "unit": "tmn"})
        snap = await get_market_snapshot()
        text, markup = render_market_view(snap, tab="fiat", unit="tmn")
        try:
            await msg.edit_text(text, parse_mode=ParseMode.HTML, reply_markup=markup)
        except TelegramError:
            pass
        return

    if action_key == "translate":
        await set_user_state(user_id, "translate")
        prefs = await get_user_tr_prefs(user_id)
        text, markup = render_translator_panel(prefs)
        try:
            await msg.edit_text(text, parse_mode=ParseMode.HTML, reply_markup=markup)
        except TelegramError:
            pass
        return

    prompts_map = {
        "img_gen": "✨ <b>ساخت عکس با هوش مصنوعی</b>\n\nتوصیف تصویری که می‌خوای بسازم را بنویس و ارسال کن:",
        "img_edit": "🪄 <b>ویرایش عکس</b>\n\nعکست را همراه با توضیح تغییر (در کپشن) بفرست یا روی عکس قبلی ریپلای بزن:",
        "img_search": "🔎 <b>جستجوی عکس واقعی</b>\n\nنام شخص، محصول، خودرو یا برند مورد نظرت را بنویس:",
        "tts_input": "🔊 <b>تبدیل متن به ویس فارسی</b>\n\nمتن مورد نظرت را بفرست تا با صدای گوینده فعال بخونم (/setvoice):",
        "music_gen": f"🎵 <b>ساخت موزیک اختصاصی AI</b>\n\nسبک، فضا و ریتم موزیک مورد نظرت را بنویس (سهمیه روزانه: {DAILY_MUSIC_LIMIT}):",
        "music_search": "🎧 <b>جستجو و دانلود موزیک واقعی</b>\n\nنام آهنگ یا خواننده را بنویس:",
    }
    if action_key in prompts_map:
        await set_user_state(user_id, action_key)
        await msg.edit_text(prompts_map[action_key], parse_mode=ParseMode.HTML, reply_markup=_mode_exit_markup())


async def menu_callback_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if not query or not query.data:
        return
    parts = query.data.split(":")
    act = parts[1] if len(parts) > 1 else ""
    user_id = update.effective_user.id

    if act == "noop" or not query.message:
        try:
            await query.answer()
        except TelegramError:
            pass
        return

    await ensure_menu_loaded()

    if act == "close":
        await clear_user_state(user_id)
        try:
            await query.answer("بسته شد.")
        except TelegramError:
            pass
        await _safe_delete(query.message)
        return

    if act in ("exit", "home"):
        await clear_user_state(user_id)
        try:
            await query.answer("لغو شد." if act == "exit" else None)
        except TelegramError:
            pass
        text, markup = render_user_menu("root", BRAND_NAME)
        try:
            await query.message.edit_text(text, parse_mode=ParseMode.HTML, reply_markup=markup)
        except TelegramError:
            pass
        return

    if act == "b" and len(parts) > 2:
        await clear_user_state(user_id)
        try:
            await query.answer()
        except TelegramError:
            pass
        text, markup = render_user_menu(parts[2], BRAND_NAME)
        try:
            await query.message.edit_text(text, parse_mode=ParseMode.HTML, reply_markup=markup)
        except TelegramError:
            pass
        return

    if act == "o" and len(parts) > 2:
        node = get_menu_node(parts[2])
        if not node or node.get("hidden"):
            try:
                await query.answer("این گزینه در حال حاضر در دسترس نیست.", show_alert=True)
            except TelegramError:
                pass
            return
        try:
            await query.answer()
        except TelegramError:
            pass
        if node["type"] == "submenu":
            await clear_user_state(user_id)
            text, markup = render_user_menu(node["id"], BRAND_NAME)
            try:
                await query.message.edit_text(text, parse_mode=ParseMode.HTML, reply_markup=markup)
            except TelegramError:
                pass
        elif node["type"] == "text":
            await clear_user_state(user_id)
            back_cb = "mn:home" if node["parent_id"] == "root" else f"mn:b:{node['parent_id']}"
            await query.message.edit_text(
                node["target"] or "—",
                reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("↩️ بازگشت", callback_data=back_cb)]]),
            )
        elif node["type"] == "action":
            await _trigger_menu_action(update, context, node["target"])
        return

    try:
        await query.answer()
    except TelegramError:
        pass


async def currency_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg = update.message
    if not msg:
        return
    user_id = update.effective_user.id
    _fire_and_forget(register_user(user_id))
    await set_user_state(user_id, "currency", {"tab": "fiat", "unit": "tmn"})
    snap = await get_market_snapshot()
    text, markup = render_market_view(snap, tab="fiat", unit="tmn")
    await _tg_retry(
        lambda: msg.reply_text(
            text, parse_mode=ParseMode.HTML, reply_markup=markup, reply_to_message_id=msg.message_id
        )
    )


async def translate_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg = update.message
    if not msg:
        return
    user_id = update.effective_user.id
    _fire_and_forget(register_user(user_id))
    await set_user_state(user_id, "translate")
    prefs = await get_user_tr_prefs(user_id)
    text, markup = render_translator_panel(prefs)
    await _tg_retry(
        lambda: msg.reply_text(
            text, parse_mode=ParseMode.HTML, reply_markup=markup, reply_to_message_id=msg.message_id
        )
    )


async def currency_callback_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if not query or not query.data or not query.message:
        return
    parts = query.data.split(":")
    action = parts[1] if len(parts) > 1 else ""
    user_id = update.effective_user.id

    st = await get_user_state(user_id) or {}
    meta = dict(st.get("meta") or {})

    # ویرایش مستقیم همین کارت نتیجه تبدیل (تغییر واحد تومان/ریال یا بروزرسانی نرخ)
    if action in ("cu", "cr") and len(parts) >= 6:
        req_unit = "irr" if parts[2] == "irr" else "tmn"
        src, dst = parts[3], parts[4]
        try:
            amount = float(parts[5])
        except ValueError:
            amount = 0.0
        if not (0 < amount < 1e18):
            await query.answer("اطلاعات این تبدیل معتبر نیست.", show_alert=True)
            return

        force_ref = action == "cr"
        if action == "cu":
            await query.answer(
                "واحد نمایش روی ریال تنظیم شد" if req_unit == "irr" else "واحد نمایش روی تومان تنظیم شد"
            )
            if st.get("mode") == "currency":
                meta["unit"] = req_unit
                await set_user_state(user_id, "currency", meta)
        else:
            await query.answer("در حال بروزرسانی نرخ‌ها...")

        snap = await get_market_snapshot(force_refresh=force_ref)
        text, markup = render_conversion_result(amount, src, dst, snap, unit=req_unit)
        try:
            await query.message.edit_text(text, parse_mode=ParseMode.HTML, reply_markup=markup)
        except TelegramError:
            pass
        return

    req_tab = parts[2] if len(parts) > 2 else "fiat"
    unit = "irr" if meta.get("unit") == "irr" else "tmn"
    force_ref = False

    if action == "unit":
        unit = "tmn" if unit == "irr" else "irr"
        await query.answer("واحد نمایش روی ریال تنظیم شد" if unit == "irr" else "واحد نمایش روی تومان تنظیم شد")
    elif action == "ref":
        force_ref = True
        await query.answer("در حال بروزرسانی نرخ‌ها...")
    else:
        await query.answer()

    meta["tab"] = req_tab
    meta["unit"] = unit
    await set_user_state(user_id, "currency", meta)

    snap = await get_market_snapshot(force_refresh=force_ref)
    text, markup = render_market_view(snap, tab=req_tab, unit=unit)
    try:
        await query.message.edit_text(text, parse_mode=ParseMode.HTML, reply_markup=markup)
    except TelegramError:
        pass


async def translator_callback_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if not query or not query.data or not query.message:
        return
    parts = query.data.split(":")
    action = parts[1] if len(parts) > 1 else ""
    user_id = update.effective_user.id

    if action == "custom":
        await set_user_state(user_id, "translate_custom_lang")
        await query.answer()
        try:
            await query.message.edit_text(
                "✍️ <b>انتخاب زبان دلخواه</b>\n\nنام زبان مقصد را به فارسی یا انگلیسی بنویس و بفرست (مثلاً: <code>ژاپنی</code>، <code>کره‌ای</code>، <code>هلندی</code> یا <code>Kurdish</code>):",
                parse_mode=ParseMode.HTML,
                reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("↩️ بازگشت", callback_data="tr:panel")]]),
            )
        except TelegramError:
            pass
        return

    if action == "lang" and len(parts) > 2:
        prefs = await set_user_tr_lang(user_id, parts[2])
        await set_user_state(user_id, "translate")
        await query.answer("زبان مقصد ثبت شد ✅")
    elif action == "tone" and len(parts) > 2:
        prefs = await set_user_tr_tone(user_id, parts[2])
        await set_user_state(user_id, "translate")
        await query.answer("لحن ترجمه تغییر کرد ✅")
    else:
        prefs = await get_user_tr_prefs(user_id)
        await set_user_state(user_id, "translate")
        await query.answer()

    text, markup = render_translator_panel(prefs)
    try:
        await query.message.edit_text(text, parse_mode=ParseMode.HTML, reply_markup=markup)
    except TelegramError:
        pass
