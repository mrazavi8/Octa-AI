from __future__ import annotations

import asyncio
import html
import io
import logging
import re
import time

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ParseMode
from telegram.error import TelegramError
from telegram.ext import ContextTypes

from config import (
    ADMIN_USER_ID,
    BLAZE_API_KEY,
    BRAND_NAME,
    CLOUDFLARE_ACCOUNT_ID,
    CLOUDFLARE_API_TOKEN,
    DAILY_GUEST_LIMIT,
    MAX_HISTORY,
    mask_key,
)
from handlers.admin_broadcast import BROADCAST_GUIDE_HTML
from handlers.admin_menu import (
    _all_menu_nodes,
    _handle_admin_menu_callback,
    _handle_admin_menu_input,
    _render_admin_menu_list,
)
from handlers.admin_voices import (
    ADMIN_SORT_PAGE_SIZE,
    _finalize_admin_add_voice,
    _prompt_admin_add_step,
    _render_admin_sort_view,
    _render_admin_voice_detail,
    _render_admin_voices_list,
    _run_prewarm_samples,
)
from handlers.chat_engine import (
    CHAT_PROVIDER_ORDER,
    FAST_CHAT_PROVIDER_ORDER,
    _get_ordered_providers,
)
from handlers.state import bot_state
from handlers.utils import (
    _fire_and_forget,
    _is_admin,
    _safe_delete,
    _tg_retry,
    download_tg_bytes,
    get_qa_cache_status,
)
from handlers.voice_ui import _build_setvoice_home_view, _send_voice_sample
from services.audio import get_last_tts_error, get_tts_pool_status
from services.currency import (
    clear_manual_usd_toman,
    get_currency_status,
    get_manual_usd_toman,
    set_manual_usd_toman,
)
from services.image_search import get_image_search_status
from services.menu_builder import ensure_menu_loaded, get_all_menu_nodes
from services.music import get_music_pool_status
from services.music_recognize import (
    ensure_music_detect_settings_loaded,
    get_last_music_recognize_error,
    get_music_recognize_status,
    is_bg_music_detect_enabled,
    toggle_bg_music_detect,
)
from services.music_search import get_last_music_search_error, get_music_search_status
from services.social_worker import handle_worker_status_command, is_worker_configured
from services.storage import (
    cycle_tts_latency,
    ensure_guest_mode_loaded,
    ensure_tts_latency_loaded,
    get_storage_status,
    get_users_count,
    is_guest_mode_enabled,
    toggle_guest_mode,
    tts_latency_label,
)
from services.translator import get_translator_status
from services.user_state import clear_user_state, get_user_state
from services.video_gen import get_video_gen_status
from services.voices import (
    cycle_voice_page_size,
    delete_voice_from_catalog,
    ensure_voices_loaded,
    export_catalog_backup_bytes,
    extract_fish_model_id,
    gender_label,
    get_global_default_gender,
    get_user_voice_prefs,
    get_visible_catalog,
    get_voice_by_key,
    get_voice_catalog,
    get_voice_page_size,
    get_voices_by_gender,
    is_multi_voice_mode,
    move_voice_in_gender_mem,
    persist_catalog,
    place_voice_at_target_mem,
    restore_catalog_from_backup_bytes,
    set_gender_default_in_catalog,
    set_global_default_gender,
    sort_gender_by_popularity,
    toggle_voice_hidden,
    toggle_voice_new_badge,
    update_voice_in_catalog,
)

logger = logging.getLogger(__name__)


async def _build_debug_html() -> str:
    await asyncio.gather(
        ensure_voices_loaded(),
        ensure_music_detect_settings_loaded(),
        ensure_tts_latency_loaded(),
        ensure_guest_mode_loaded(),
        ensure_menu_loaded(),
    )
    now = time.monotonic()
    lines = []
    for p in _get_ordered_providers(is_fast=False):
        active = []
        cooling = []
        skipped = []
        for m in p["models"]:
            mkey = (p["name"], m)
            if mkey in bot_state.disabled_models:
                skipped.append(m)
            elif bot_state.model_cooldowns.get(mkey, 0) > now:
                rem_m = max(1, int((bot_state.model_cooldowns[mkey] - now + 59) // 60))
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
    worker_status = "✅ متصل (Octa-Downloader Worker)" if is_worker_configured() else "⚪ غیرفعال (حالت محلی)"
    guest_status = f"✅ روشن (سقف روزانه: {DAILY_GUEST_LIMIT} پیام)" if is_guest_mode_enabled() else "❌ خاموش"
    hf_status = get_music_pool_status()
    tts_status = get_tts_pool_status()
    tts_err = get_last_tts_error()
    img_search_status = get_image_search_status()
    music_search_status = get_music_search_status()
    music_search_err = get_last_music_search_error()
    music_rec_status = get_music_recognize_status()
    music_rec_err = get_last_music_recognize_error()
    users_total = await get_users_count()
    storage_status = get_storage_status()
    catalog = get_voice_catalog()
    vis_count = len(get_visible_catalog())
    voices_mode = f"چندصدایی (صفحه‌بندی {get_voice_page_size()}تایی)" if is_multi_voice_mode() else "2 صدایی ساده"

    all_errs = list(bot_state.last_errors[-6:])
    if tts_err:
        all_errs.append(f"Fish Audio TTS: {tts_err}")
    if music_search_err:
        all_errs.append(f"Music Search: {music_search_err}")
    if music_rec_err:
        all_errs.append(f"Music Recognize: {music_rec_err}")
    errors_text = "\n".join(f"• {e}" for e in all_errs) if all_errs else "خطایی ثبت نشده است."

    header_html = (
        f"<b>سرویس‌های چت و ویژن:</b>\n{html.escape(provider_summary)}\n"
        f"• اولویت تخصصی (Pro): <code>{html.escape(CHAT_PROVIDER_ORDER)}</code>\n"
        f"• اولویت احوالپرسی (Fast): <code>{html.escape(FAST_CHAT_PROVIDER_ORDER)}</code>\n"
        f"• Guest Mode (منشن در چت‌ها): {html.escape(guest_status)}\n\n"
        f"<b>سرویس‌های چندرسانه‌ای:</b>\n"
        f"• Social Downloader Worker: {worker_status}\n"
        f"• Cloudflare Image/Edit: {cf_status}\n"
        f"• BlazeAPI Failover: {blaze_status}\n"
        f"• Google Image Search: {html.escape(img_search_status)}\n"
        f"• Music Search/Download: {html.escape(music_search_status)}\n"
        f"• Voice/Video/Link Music ID: {html.escape(music_rec_status)}\n"
        f"• Fish Audio TTS: {html.escape(tts_status)}\n"
        f"• کاتالوگ گوینده‌ها (/setvoice): <b>{vis_count}</b> فعال از {len(catalog)} ({voices_mode})\n"
        f"• HuggingFace Music: {html.escape(hf_status)}\n"
        f"• Video Gen: {html.escape(get_video_gen_status())}\n"
        f"• Currency/Gold/Crypto: {html.escape(get_currency_status())}\n"
        f"• Translator: {html.escape(get_translator_status())}\n"
        f"• منوی شیشه‌ای پویا (/menu): <b>{len(get_all_menu_nodes())}</b> دکمه\n\n"
        f"<b>دیتابیس و کاربران:</b>\n"
        f"• وضعیت حافظه: {html.escape(storage_status)}\n"
        f"• Canonical QA Cache: {html.escape(str(get_qa_cache_status()))}\n"
        f"• عمق حافظه چت: <b>{MAX_HISTORY}</b> پیام ({MAX_HISTORY // 2} نوبت گفت‌وگو)\n"
        f"• کل کاربران ثبت‌شده: <b>{users_total}</b> نفر\n\n"
        f"<b>آخرین پاسخ موفق:</b>\n{html.escape(bot_state.last_success_info)}\n\n"
        f"<b>آخرین خطاها:</b>\n<code>"
    )
    max_err_budget = max(120, 4000 - len(header_html) - 10)
    err_escaped = html.escape(errors_text)
    if len(err_escaped) > max_err_budget:
        err_escaped = err_escaped[:max_err_budget].rsplit("&", 1)[0] + "..."
    return f"{header_html}{err_escaped}</code>"


async def debug_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg = update.message
    if not msg:
        return
    if not ADMIN_USER_ID:
        await msg.reply_text(
            "⚠️ برای امنیت ربات، ابتدا متغیر ADMIN_USER_ID را در Railway تنظیم کنید.",
            reply_to_message_id=msg.message_id,
        )
        return
    if not _is_admin(update.effective_user.id):
        await msg.reply_text(
            "⛔ این دستور فقط برای مدیر ربات فعال است.",
            reply_to_message_id=msg.message_id,
        )
        return

    body = await _build_debug_html()
    await _tg_retry(
        lambda: msg.reply_text(
            body,
            parse_mode=ParseMode.HTML,
            reply_to_message_id=msg.message_id,
        )
    )


async def worker_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg = update.message
    if not msg:
        return
    if not ADMIN_USER_ID:
        await msg.reply_text(
            "⚠️ برای امنیت ربات، ابتدا متغیر ADMIN_USER_ID را در Railway تنظیم کنید.",
            reply_to_message_id=msg.message_id,
        )
        return
    if not _is_admin(update.effective_user.id):
        await msg.reply_text(
            "⛔ این دستور فقط برای مدیر ربات فعال است.",
            reply_to_message_id=msg.message_id,
        )
        return

    await handle_worker_status_command(update, context)


async def _render_admin_home() -> tuple[str, InlineKeyboardMarkup]:
    await asyncio.gather(
        ensure_voices_loaded(),
        ensure_music_detect_settings_loaded(),
        ensure_tts_latency_loaded(),
        ensure_guest_mode_loaded(),
        ensure_menu_loaded(),
    )
    menu_nodes = _all_menu_nodes()
    menu_hidden = sum(1 for n in menu_nodes if n.get("hidden"))
    users_total = await get_users_count()
    f_all = get_voices_by_gender("female")
    m_all = get_voices_by_gender("male")
    hidden_cnt = sum(1 for v in get_voice_catalog() if v.get("hidden"))
    g_def = gender_label(get_global_default_gender())
    ps = get_voice_page_size()
    bg_on = is_bg_music_detect_enabled()
    bg_txt = "روشن ✅" if bg_on else "خاموش ❌"
    guest_on = is_guest_mode_enabled()
    guest_txt = "روشن ✅" if guest_on else "خاموش ❌"
    lat_lbl = tts_latency_label()

    text = (
        f"🛡 <b>پنل مدیریت ربات — {html.escape(BRAND_NAME)}</b>\n\n"
        f"• کل کاربران ثبت‌شده: <b>{users_total}</b> نفر\n"
        f"• گوینده‌ها: <b>{len(f_all)}</b> خانم | <b>{len(m_all)}</b> آقا"
        + (f" (🙈 {hidden_cnt} مخفی)" if hidden_cnt else "")
        + f"\n• صفحه‌بندی کاربران: <b>{ps}</b> گوینده در صفحه (با جذب صفحه تک‌تایی)\n"
        f"• پیش‌فرض کلی کاربران جدید: <b>{g_def}</b>\n"
        f"• حالت مهمان (Guest Mode): <b>{guest_txt}</b> (سقف روزانه: {DAILY_GUEST_LIMIT})\n"
        f"• تشخیص موزیک پس‌زمینه ویس‌ها (حالت کافه): <b>{bg_txt}</b>\n"
        f"• حالت تولید ویس (Latency): <b>{html.escape(lat_lbl)}</b>\n"
        f"• دکمه‌های منوی شیشه‌ای: <b>{len(menu_nodes)}</b>"
        + (f" (🙈 {menu_hidden} مخفی)" if menu_hidden else "")
        + "\n"
        f"• دیتابیس: {html.escape(get_storage_status())}\n\n"
        "بخش مورد نظر را انتخاب کنید:"
    )
    markup = InlineKeyboardMarkup([
        [InlineKeyboardButton("🎙 مدیریت و مرتب‌سازی گوینده‌ها", callback_data="adm:vlist:f")],
        [InlineKeyboardButton("🧩 مدیریت منوی شیشه‌ای", callback_data="adm:mlist:root")],
        [InlineKeyboardButton(f"👥 حالت مهمان (Guest Mode): {guest_txt}", callback_data="adm:guest")],
        [InlineKeyboardButton(f"🎧 موزیک پس‌زمینه ویس‌ها: {bg_txt}", callback_data="adm:bgmus")],
        [InlineKeyboardButton(f"⚡ حالت ویس: {lat_lbl}", callback_data="adm:ttslat")],
        [
            InlineKeyboardButton("📢 راهنمای همگانی", callback_data="adm:bcast"),
            InlineKeyboardButton("📊 گزارش سیستم (Debug)", callback_data="adm:debug"),
        ],
        [InlineKeyboardButton("💵 نرخ پایه دستی دلار (ارزها)", callback_data="adm:fxset")],
        [InlineKeyboardButton("❌ بستن پنل", callback_data="adm:close")],
    ])
    return text, markup


async def admin_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg = update.message
    if not msg:
        return
    if not ADMIN_USER_ID:
        await msg.reply_text(
            "⚠️ برای فعال‌سازی پنل مدیریت، متغیر ADMIN_USER_ID را در Railway با آیدی عددی خود تنظیم کنید.",
            reply_to_message_id=msg.message_id,
        )
        return
    if not _is_admin(update.effective_user.id):
        await msg.reply_text("⛔ این دستور فقط برای مدیر ربات فعال است.", reply_to_message_id=msg.message_id)
        return

    bot_state.admin_input_states.pop(update.effective_user.id, None)
    bot_state.admin_sort_selected.pop(update.effective_user.id, None)
    bot_state.admin_menu_sort_selected.pop(update.effective_user.id, None)
    text, markup = await _render_admin_home()
    await _tg_retry(
        lambda: msg.reply_text(
            text,
            parse_mode=ParseMode.HTML,
            reply_markup=markup,
            reply_to_message_id=msg.message_id,
        )
    )


async def cancel_admin_input_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message:
        return
    user_id = update.effective_user.id
    if _is_admin(user_id) and user_id in bot_state.admin_input_states:
        st = bot_state.admin_input_states.pop(user_id, None) or {}
        if str(st.get("mode", "")).startswith("m_"):
            text, markup = await _render_admin_menu_list(st.get("parent_id", "root"))
        elif st.get("mode") == "fx_manual":
            text, markup = await _render_admin_home()
        else:
            text, markup = await _render_admin_voices_list("female")
        await update.message.reply_text(
            "❌ عملیات لغو شد.\n\n" + text,
            parse_mode=ParseMode.HTML,
            reply_markup=markup,
        )
        return

    if await get_user_state(user_id):
        await clear_user_state(user_id)
        await update.message.reply_text("✅ حالت فعال لغو شد. برای باز کردن منو /menu را بزن.")


async def admin_callback_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    user_id = update.effective_user.id
    chat_id = query.message.chat_id

    if not _is_admin(user_id):
        try:
            await query.answer("⛔ این بخش فقط مخصوص مدیر ربات است.", show_alert=True)
        except TelegramError:
            pass
        return

    parts = (query.data or "").split(":")
    action = parts[1] if len(parts) > 1 else ""

    if action == "noop":
        await query.answer()
        return

    if action.startswith("m"):
        try:
            await _handle_admin_menu_callback(query, user_id, chat_id, parts, context.bot)
        except TelegramError:
            pass
        except Exception as exc:
            logger.exception("Admin menu action failed: %s", exc)
            await context.bot.send_message(chat_id=chat_id, text=f"⚠️ خطا در مدیریت منو: {str(exc)[:200]}")
        return

    if action == "close":
        bot_state.admin_input_states.pop(user_id, None)
        bot_state.admin_sort_selected.pop(user_id, None)
        bot_state.admin_menu_sort_selected.pop(user_id, None)
        try:
            await query.answer("پنل بسته شد.")
        except TelegramError:
            pass
        await _safe_delete(query.message)
        return

    if action == "home":
        bot_state.admin_input_states.pop(user_id, None)
        bot_state.admin_sort_selected.pop(user_id, None)
        bot_state.admin_menu_sort_selected.pop(user_id, None)
        text, markup = await _render_admin_home()
        try:
            await query.answer()
            await query.message.edit_text(text, parse_mode=ParseMode.HTML, reply_markup=markup)
        except TelegramError:
            pass
        return

    if action == "fxset":
        cur = await get_manual_usd_toman()
        bot_state.admin_input_states[user_id] = {"mode": "fx_manual"}
        cur_line = f"نرخ دستی فعلی: <b>{float(cur):,.0f}</b> تومان" if cur else "نرخ دستی ثبت نشده است."
        text = (
            "💵 <b>نرخ پایه دستی دلار (پشتیبان اضطراری)</b>\n\n"
            f"{cur_line}\n\n"
            "قیمت هر دلار را به <b>تومان</b> بفرستید (حداقل 1000):"
        )
        rows = []
        if cur:
            rows.append([InlineKeyboardButton("🗑 حذف نرخ دستی", callback_data="adm:fxclr")])
        rows.append([InlineKeyboardButton("🔙 بازگشت", callback_data="adm:home")])
        try:
            await query.answer()
            await query.message.edit_text(text, parse_mode=ParseMode.HTML, reply_markup=InlineKeyboardMarkup(rows))
        except TelegramError:
            pass
        return

    if action == "fxclr":
        bot_state.admin_input_states.pop(user_id, None)
        await clear_manual_usd_toman()
        text, markup = await _render_admin_home()
        try:
            await query.answer("نرخ دستی حذف شد.")
            await query.message.edit_text(text, parse_mode=ParseMode.HTML, reply_markup=markup)
        except TelegramError:
            pass
        return

    if action == "guest":
        new_state, saved = await toggle_guest_mode()
        text, markup = await _render_admin_home()
        toast = (
            f"Guest Mode {'روشن ✅' if new_state else 'خاموش ❌'} شد"
            + ("" if saved else " (خطای Redis)")
        )
        try:
            await query.answer(toast)
            await query.message.edit_text(text, parse_mode=ParseMode.HTML, reply_markup=markup)
        except TelegramError:
            pass
        return

    if action == "bgmus":
        new_state, saved = await toggle_bg_music_detect()
        text, markup = await _render_admin_home()
        toast = (
            f"تشخیص موزیک پس‌زمینه ویس‌ها {'روشن ✅' if new_state else 'خاموش ❌'} شد"
            + ("" if saved else " (خطای Redis)")
        )
        try:
            await query.answer(toast)
            await query.message.edit_text(text, parse_mode=ParseMode.HTML, reply_markup=markup)
        except TelegramError:
            pass
        return

    if action == "ttslat":
        new_mode, saved = await cycle_tts_latency()
        text, markup = await _render_admin_home()
        toast = (
            f"حالت تولید ویس به {tts_latency_label(new_mode)} تغییر یافت ✅"
            + ("" if saved else " (خطای Redis)")
        )
        try:
            await query.answer(toast)
            await query.message.edit_text(text, parse_mode=ParseMode.HTML, reply_markup=markup)
        except TelegramError:
            pass
        return

    if action == "debug":
        text = await _build_debug_html()
        markup = InlineKeyboardMarkup([[InlineKeyboardButton("🔙 بازگشت به پنل مدیریت", callback_data="adm:home")]])
        try:
            await query.answer()
            await query.message.edit_text(text, parse_mode=ParseMode.HTML, reply_markup=markup)
        except TelegramError:
            pass
        return

    if action == "bcast":
        markup = InlineKeyboardMarkup([[InlineKeyboardButton("🔙 بازگشت به پنل مدیریت", callback_data="adm:home")]])
        try:
            await query.answer()
            await query.message.edit_text(BROADCAST_GUIDE_HTML, parse_mode=ParseMode.HTML, reply_markup=markup)
        except TelegramError:
            pass
        return

    if action == "vlist" and len(parts) > 2:
        bot_state.admin_input_states.pop(user_id, None)
        bot_state.admin_sort_selected.pop(user_id, None)
        tab = "female" if parts[2] == "f" else "male"
        text, markup = await _render_admin_voices_list(tab)
        try:
            await query.answer()
            await query.message.edit_text(text, parse_mode=ParseMode.HTML, reply_markup=markup)
        except TelegramError:
            pass
        return

    if action == "psize":
        tab = "female" if (len(parts) > 2 and parts[2] == "f") else "male"
        new_ps, saved = await cycle_voice_page_size()
        text, markup = await _render_admin_voices_list(tab)
        toast = f"نمایش در هر صفحه به {new_ps} گوینده تغییر یافت ✅" if saved else f"تغییر به {new_ps} (خطای Redis)"
        try:
            await query.answer(toast)
            await query.message.edit_text(text, parse_mode=ParseMode.HTML, reply_markup=markup)
        except TelegramError:
            pass
        return

    if action == "preview":
        await ensure_voices_loaded()
        prefs = await get_user_voice_prefs(user_id)
        text, markup = _build_setvoice_home_view(prefs)
        try:
            await query.answer("👀 پیش‌نمایش منوی کاربران ارسال شد.")
            await context.bot.send_message(
                chat_id=chat_id,
                text="👀 <i>پیش‌نمایش با دید کاربر معمولی:</i>\n\n" + text,
                parse_mode=ParseMode.HTML,
                reply_markup=markup,
            )
        except TelegramError:
            pass
        return

    if action == "prewarm":
        if bot_state.prewarm_running:
            await query.answer("⏳ کش کردن نمونه‌ها همین الان در حال انجام است.", show_alert=True)
            return
        await query.answer("⚡ فرآیند کش کردن نمونه‌ها شروع شد...")
        _fire_and_forget(_run_prewarm_samples(context.bot, chat_id))
        return

    if action == "backup":
        try:
            await query.answer("💾 در حال آماده‌سازی فایل بکاپ...")
            raw_json = await export_catalog_backup_bytes()
            fname = f"octa_voices_backup_{time.strftime('%Y%m%d_%H%M')}.json"
            await _tg_retry(
                lambda: context.bot.send_document(
                    chat_id=chat_id,
                    document=io.BytesIO(raw_json),
                    filename=fname,
                    caption=f"💾 <b>بکاپ کامل کاتالوگ گوینده‌ها</b> ({len(get_voice_catalog())} صدا)\nبرای بازیابی، از دکمه «📥 بازیابی بکاپ» در /admin استفاده کنید.",
                    parse_mode=ParseMode.HTML,
                )
            )
        except Exception as exc:
            logger.error("Backup export error: %s", exc)
            await context.bot.send_message(chat_id=chat_id, text=f"⚠️ خطا در ساخت بکاپ: {str(exc)[:180]}")
        return

    if action == "restore":
        bot_state.admin_input_states[user_id] = {"mode": "restore_backup"}
        markup = InlineKeyboardMarkup([[InlineKeyboardButton("❌ انصراف", callback_data="adm:cancel")]])
        try:
            await query.answer()
            await query.message.edit_text(
                "📥 <b>بازیابی کاتالوگ از بکاپ JSON</b>\n\n"
                "لطفاً فایل <code>.json</code> بکاپ گوینده‌ها را همین‌جا ارسال (یا فوروارد) کنید:",
                parse_mode=ParseMode.HTML,
                reply_markup=markup,
            )
        except TelegramError:
            pass
        return

    if action == "vpop" and len(parts) > 2:
        tab = "female" if parts[2] == "f" else "male"
        saved = await sort_gender_by_popularity(tab)
        text, markup = await _render_admin_voices_list(tab)
        toast = "ترتیب دستی بر اساس آمار محبوبیت چیده شد 📊" if saved else "چیدمان انجام شد (خطای Redis)"
        try:
            await query.answer(toast)
            await query.message.edit_text(text, parse_mode=ParseMode.HTML, reply_markup=markup)
        except TelegramError:
            pass
        return

    if action == "vsort" and len(parts) > 2:
        bot_state.admin_input_states.pop(user_id, None)
        tab = "female" if parts[2] == "f" else "male"
        pg = int(parts[3]) if (len(parts) > 3 and parts[3].isdigit()) else 0
        sel = bot_state.admin_sort_selected.get(user_id)
        text, markup = await _render_admin_sort_view(tab, page=pg, selected_key=sel)
        try:
            await query.answer()
            await query.message.edit_text(text, parse_mode=ParseMode.HTML, reply_markup=markup)
        except TelegramError:
            pass
        return

    if action == "vsel" and len(parts) > 2:
        if parts[2] == "clr":
            bot_state.admin_sort_selected.pop(user_id, None)
            tab = "female" if (len(parts) > 3 and parts[3] == "f") else "male"
            pg = int(parts[4]) if (len(parts) > 4 and parts[4].isdigit()) else 0
            text, markup = await _render_admin_sort_view(tab, page=pg, selected_key=None)
            try:
                await query.answer("انتخاب لغو شد.")
                await query.message.edit_text(text, parse_mode=ParseMode.HTML, reply_markup=markup)
            except TelegramError:
                pass
            return

        clicked_key = parts[2]
        pg = int(parts[3]) if (len(parts) > 3 and parts[3].isdigit()) else 0
        clicked_v = get_voice_by_key(clicked_key)
        if not clicked_v:
            await query.answer("گوینده یافت نشد.", show_alert=True)
            return

        tab = clicked_v["gender"]
        prev_sel = bot_state.admin_sort_selected.get(user_id)
        if prev_sel == clicked_key:
            bot_state.admin_sort_selected.pop(user_id, None)
            text, markup = await _render_admin_sort_view(tab, page=pg, selected_key=None)
            try:
                await query.answer("انتخاب لغو شد.")
                await query.message.edit_text(text, parse_mode=ParseMode.HTML, reply_markup=markup)
            except TelegramError:
                pass
            return

        if prev_sel and (prev_v := get_voice_by_key(prev_sel)) and prev_v["gender"] == tab:
            moved, new_pos = place_voice_at_target_mem(prev_sel, clicked_key)
            bot_state.admin_sort_selected.pop(user_id, None)
            if moved:
                _fire_and_forget(persist_catalog())
            new_pg = new_pos // ADMIN_SORT_PAGE_SIZE
            text, markup = await _render_admin_sort_view(tab, page=new_pg, selected_key=None)
            try:
                await query.answer(f"«{prev_v['name']}» به ردیف {new_pos + 1} منتقل شد ✅")
                await query.message.edit_text(text, parse_mode=ParseMode.HTML, reply_markup=markup)
            except TelegramError:
                pass
            return

        bot_state.admin_sort_selected[user_id] = clicked_key
        text, markup = await _render_admin_sort_view(tab, page=pg, selected_key=clicked_key)
        try:
            await query.answer(f"📍 «{clicked_v['name']}» انتخاب شد؛ ردیف مقصد را بزنید.")
            await query.message.edit_text(text, parse_mode=ParseMode.HTML, reply_markup=markup)
        except TelegramError:
            pass
        return

    if action == "vmove" and len(parts) > 3:
        dir_map = {"u": "up", "d": "down", "top": "top"}
        direction = dir_map.get(parts[2])
        vkey = parts[3]
        pg = int(parts[4]) if (len(parts) > 4 and parts[4].isdigit()) else 0
        v = get_voice_by_key(vkey)
        if not direction or not v:
            await query.answer()
            return

        moved, new_pos = move_voice_in_gender_mem(vkey, direction)
        if direction == "top":
            bot_state.admin_sort_selected.pop(user_id, None)
        if moved:
            _fire_and_forget(persist_catalog())
            new_pg = new_pos // ADMIN_SORT_PAGE_SIZE
            toast = f"«{v['name']}» به ردیف اول رفت 🔝" if direction == "top" else f"ردیف جدید: #{new_pos + 1}"
            text, markup = await _render_admin_sort_view(
                v["gender"], page=new_pg, selected_key=bot_state.admin_sort_selected.get(user_id)
            )
            try:
                await query.answer(toast)
                await query.message.edit_text(text, parse_mode=ParseMode.HTML, reply_markup=markup)
            except TelegramError:
                pass
        else:
            await query.answer("امکان جابه‌جایی بیشتر در این جهت نیست.")
        return

    if action == "defgen" and len(parts) > 2:
        target_g = "female" if parts[2] == "f" else "male"
        new_g, saved = await set_global_default_gender(target_g)
        text, markup = await _render_admin_voices_list(new_g)
        toast = f"پیش‌فرض کاربران جدید روی {gender_label(new_g)} ثبت شد ✅" if saved else "تغییر انجام شد (خطای Redis)"
        try:
            await query.answer(toast)
            await query.message.edit_text(text, parse_mode=ParseMode.HTML, reply_markup=markup)
        except TelegramError:
            pass
        return

    if action == "vopen" and len(parts) > 2:
        bot_state.admin_input_states.pop(user_id, None)
        text, markup = await _render_admin_voice_detail(parts[2])
        try:
            await query.answer()
            await query.message.edit_text(text, parse_mode=ParseMode.HTML, reply_markup=markup)
        except TelegramError:
            pass
        return

    if action == "vtop" and len(parts) > 2:
        v = get_voice_by_key(parts[2])
        if not v:
            await query.answer("گوینده یافت نشد.", show_alert=True)
            return
        moved, _ = move_voice_in_gender_mem(v["key"], "top")
        if moved:
            saved = await persist_catalog()
            notice = f"«{v['name']}» به ردیف اول لیست دستی {gender_label(v['gender'])}ها منتقل شد." if saved else "منتقل شد (خطای Redis)"
        else:
            notice = f"«{v['name']}» هم‌اکنون در ردیف اول است."
        text, markup = await _render_admin_voice_detail(v["key"], notice=notice)
        try:
            await query.answer("منتقل شد به ردیف اول 🔝" if moved else "هم‌اکنون نفر اول است")
            await query.message.edit_text(text, parse_mode=ParseMode.HTML, reply_markup=markup)
        except TelegramError:
            pass
        return

    if action == "vhide" and len(parts) > 2:
        v, ok, msg_res = await toggle_voice_hidden(parts[2])
        if not v:
            await query.answer(msg_res, show_alert=True)
            return
        text, markup = await _render_admin_voice_detail(v["key"], notice=msg_res)
        try:
            await query.answer(msg_res, show_alert=not ok)
            await query.message.edit_text(text, parse_mode=ParseMode.HTML, reply_markup=markup)
        except TelegramError:
            pass
        return

    if action == "vnew" and len(parts) > 2:
        v, ok, msg_res = await toggle_voice_new_badge(parts[2])
        if not v:
            await query.answer(msg_res, show_alert=True)
            return
        text, markup = await _render_admin_voice_detail(v["key"], notice=msg_res)
        try:
            await query.answer(msg_res)
            await query.message.edit_text(text, parse_mode=ParseMode.HTML, reply_markup=markup)
        except TelegramError:
            pass
        return

    if action == "vdef" and len(parts) > 2:
        v, saved = await set_gender_default_in_catalog(parts[2])
        if not v:
            await query.answer("گوینده یافت نشد.", show_alert=True)
            return
        notice = f"«{v['name']}» به‌عنوان پیش‌فرض {gender_label(v['gender'])}ها ثبت شد." if saved else "خطا در ذخیره Redis"
        text, markup = await _render_admin_voice_detail(v["key"], notice=notice)
        try:
            await query.answer("ثبت شد ⭐")
            await query.message.edit_text(text, parse_mode=ParseMode.HTML, reply_markup=markup)
        except TelegramError:
            pass
        return

    if action == "vswap" and len(parts) > 2:
        cur = get_voice_by_key(parts[2])
        if not cur:
            await query.answer("گوینده یافت نشد.", show_alert=True)
            return
        new_g = "male" if cur["gender"] == "female" else "female"
        v, saved = await update_voice_in_catalog(cur["key"], gender=new_g)
        notice = f"جنسیت به «{gender_label(new_g)}» تغییر یافت." if saved else "خطا در ذخیره Redis"
        text, markup = await _render_admin_voice_detail(v["key"], notice=notice)
        try:
            await query.answer(f"منتقل شد به {gender_label(new_g)}ها ✅")
            await query.message.edit_text(text, parse_mode=ParseMode.HTML, reply_markup=markup)
        except TelegramError:
            pass
        return

    if action == "vsmp" and len(parts) > 2:
        await ensure_voices_loaded()
        v = get_voice_by_key(parts[2])
        if not v:
            await query.answer("گوینده یافت نشد.", show_alert=True)
            return
        try:
            await query.answer(f"🎧 در حال تولید/ارسال نمونه صدای {v['name']}...")
            await _send_voice_sample(context.bot, chat_id, user_id, v)
        except Exception as exc:
            logger.error("خطا در تست نمونه صدا از پنل مدیریت: %s", exc)
            await context.bot.send_message(chat_id=chat_id, text=f"⚠️ خطا در تست نمونه صدا:\n{str(exc)[:220]}")
        return

    if action == "vdel" and len(parts) > 2:
        v = get_voice_by_key(parts[2])
        if not v:
            await query.answer("گوینده یافت نشد.", show_alert=True)
            return
        confirm_text = (
            f"⚠️ <b>تأیید حذف گوینده</b>\n\n"
            f"آیا از حذف دائمی گوینده <b>{html.escape(v['name'])}</b> ({gender_label(v['gender'])}) مطمئن هستید؟"
        )
        markup = InlineKeyboardMarkup([
            [
                InlineKeyboardButton("❌ انصراف", callback_data=f"adm:vopen:{v['key']}"),
                InlineKeyboardButton("🗑 بله، حذف شود", callback_data=f"adm:vdelok:{v['key']}"),
            ]
        ])
        try:
            await query.answer()
            await query.message.edit_text(confirm_text, parse_mode=ParseMode.HTML, reply_markup=markup)
        except TelegramError:
            pass
        return

    if action == "vdelok" and len(parts) > 2:
        cur = get_voice_by_key(parts[2])
        tab = cur["gender"] if cur else "female"
        ok, msg_res = await delete_voice_from_catalog(parts[2])
        text, markup = await _render_admin_voices_list(tab)
        try:
            await query.answer(msg_res, show_alert=not ok)
            await query.message.edit_text(
                f"{'✅' if ok else '⚠️'} <i>{html.escape(msg_res)}</i>\n\n" + text,
                parse_mode=ParseMode.HTML,
                reply_markup=markup,
            )
        except TelegramError:
            pass
        return

    if action == "vadd" and len(parts) > 2:
        gender = "female" if parts[2] == "f" else "male"
        state = {"mode": "add", "step": "name", "gender": gender}
        bot_state.admin_input_states[user_id] = state
        await query.answer()
        await _prompt_admin_add_step(context.bot, chat_id, state, edit_msg=query.message)
        return

    if action == "wskip" and len(parts) > 2:
        state = bot_state.admin_input_states.get(user_id)
        if not state or state.get("mode") != "add":
            await query.answer("این مرحله منقضی شده است.", show_alert=True)
            return
        if parts[2] == "style" and state.get("step") == "style":
            state["style"] = ""
            state["step"] = "ref"
            await query.answer()
            await _prompt_admin_add_step(context.bot, chat_id, state, edit_msg=query.message)
            return
        if parts[2] == "sample" and state.get("step") == "sample":
            state["sample_text"] = ""
            await query.answer("در حال ذخیره...")
            await _finalize_admin_add_voice(context.bot, chat_id, user_id, state, edit_msg=query.message)
            return
        await query.answer()
        return

    if action == "vedit" and len(parts) > 3:
        field = parts[2]
        vkey = parts[3]
        v = get_voice_by_key(vkey)
        if not v:
            await query.answer("گوینده یافت نشد.", show_alert=True)
            return

        prompts = {
            "name": (
                f"✏️ <b>تغییر نام گوینده «{html.escape(v['name'])}»</b>\n\n"
                "نام جدید را بنویسید و ارسال کنید:"
            ),
            "style": (
                f"🏷 <b>تغییر سبک گوینده «{html.escape(v['name'])}»</b>\n"
                f"سبک فعلی: <code>{html.escape(v.get('style') or 'ندارد')}</code>\n\n"
                "سبک جدید را بفرستید (برای حذف سبک، خط تیره <code>-</code> بفرستید):"
            ),
            "sample": (
                f"📝 <b>تغییر متن نمونه «{html.escape(v['name'])}»</b>\n"
                f"متن فعلی:\n«{html.escape(v.get('sample_text', ''))}»\n\n"
                "متن نمونه جدید را بفرستید (با تغییر متن، کش نمونه قبلی خودکار بروز می‌شود):"
            ),
            "ref": (
                f"🔑 <b>تغییر آیدی Fish Audio برای «{html.escape(v['name'])}»</b>\n"
                f"آیدی فعلی:\n<code>{html.escape(v.get('reference_id') or 'ندارد')}</code>\n\n"
                "آیدی 32 کاراکتری جدید یا <b>کل لینک صفحه صدا</b> را بفرستید:"
            ),
        }
        if field not in prompts:
            await query.answer()
            return

        bot_state.admin_input_states[user_id] = {"mode": "edit", "field": field, "key": vkey}
        markup = InlineKeyboardMarkup([[InlineKeyboardButton("❌ انصراف", callback_data=f"adm:vopen:{vkey}")]])
        try:
            await query.answer()
            await query.message.edit_text(prompts[field], parse_mode=ParseMode.HTML, reply_markup=markup)
        except TelegramError:
            pass
        return

    if action == "cancel":
        state = bot_state.admin_input_states.pop(user_id, None)
        tab = state.get("gender", "female") if state else "female"
        text, markup = await _render_admin_voices_list(tab)
        try:
            await query.answer("عملیات لغو شد.")
            await query.message.edit_text(text, parse_mode=ParseMode.HTML, reply_markup=markup)
        except TelegramError:
            pass
        return

    await query.answer()


async def _handle_admin_input(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg = update.message
    user_id = update.effective_user.id
    chat_id = update.effective_chat.id
    state = bot_state.admin_input_states.get(user_id)
    if not state:
        return

    mode = state.get("mode")

    if str(mode).startswith("m_"):
        try:
            await _handle_admin_menu_input(msg, user_id, state)
        except Exception as exc:
            logger.exception("Admin menu input failed: %s", exc)
            await msg.reply_text(f"⚠️ خطا: {str(exc)[:200]}\nدوباره بفرستید یا /cancel بزنید.")
        return

    if mode == "restore_backup":
        if not msg.document or (msg.document.file_size or 0) > 2 * 1024 * 1024:
            await msg.reply_text("⚠️ لطفاً فایل بکاپ <code>.json</code> را ارسال کنید (یا /cancel بزنید).", parse_mode=ParseMode.HTML)
            return
        try:
            raw_bytes = await download_tg_bytes(msg.document)
            ok, res_msg = await restore_catalog_from_backup_bytes(raw_bytes)
            if ok:
                bot_state.admin_input_states.pop(user_id, None)
                text, markup = await _render_admin_voices_list("female")
                await msg.reply_text(
                    f"✅ <i>{html.escape(res_msg)}</i>\n\n" + text,
                    parse_mode=ParseMode.HTML,
                    reply_markup=markup,
                )
            else:
                await msg.reply_text(f"⚠️ {res_msg}\nفایل صحیح را بفرستید یا /cancel بزنید.")
        except Exception as exc:
            await msg.reply_text(f"⚠️ خطا در خواندن فایل بکاپ: {str(exc)[:180]}")
        return

    raw = (msg.text or "").strip()
    if not raw:
        await msg.reply_text("لطفاً یک پیام متنی ارسال کنید یا /cancel را بزنید.")
        return

    if mode == "fx_manual":
        digits = str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩٫", "01234567890123456789.")
        cleaned = re.sub(r"[,،٬\s]", "", raw.translate(digits))
        val = float(cleaned) if re.fullmatch(r"\d+(?:\.\d+)?", cleaned) else 0.0
        if val < 1000:
            await msg.reply_text("⚠️ یک عدد معتبر به تومان (حداقل 1000) بفرستید یا /cancel بزنید.")
            return
        await set_manual_usd_toman(val)
        bot_state.admin_input_states.pop(user_id, None)
        text, markup = await _render_admin_home()
        await msg.reply_text(
            f"✅ <i>نرخ دستی دلار ثبت شد: {val:,.0f} تومان</i>\n\n" + text,
            parse_mode=ParseMode.HTML,
            reply_markup=markup,
        )
        return

    if mode == "add":
        step = state.get("step")
        if step == "name":
            if len(raw) > 30:
                await msg.reply_text("⚠️ نام گوینده نباید بیشتر از 30 کاراکتر باشد؛ کوتاه‌تر بنویسید:")
                return
            state["name"] = raw
            state["step"] = "style"
            await _prompt_admin_add_step(context.bot, chat_id, state)
            return

        if step == "style":
            state["style"] = "" if raw in ("-", "ندارد") else raw[:25]
            state["step"] = "ref"
            await _prompt_admin_add_step(context.bot, chat_id, state)
            return

        if step == "ref":
            model_id = extract_fish_model_id(raw)
            if not model_id:
                await msg.reply_text(
                    "⚠️ شناسه 32 کاراکتری Fish Audio در پیام شما پیدا نشد.\n"
                    "لطفاً کد 32 کاراکتری یا لینک کامل صفحه صدا در سایت Fish Audio را بفرستید (یا /cancel بزنید):"
                )
                return
            state["reference_id"] = model_id
            state["step"] = "sample"
            await _prompt_admin_add_step(context.bot, chat_id, state)
            return

        if step == "sample":
            state["sample_text"] = raw[:350]
            await _finalize_admin_add_voice(context.bot, chat_id, user_id, state)
            return

    if mode == "edit":
        field = state.get("field")
        vkey = state.get("key", "")

        if field == "name":
            if len(raw) > 30:
                await msg.reply_text("⚠️ نام نباید بیشتر از 30 کاراکتر باشد؛ دوباره ارسال کنید:")
                return
            v, saved = await update_voice_in_catalog(vkey, name=raw)
            notice = "نام گوینده با موفقیت تغییر کرد." if saved else "تغییر انجام شد (خطای Redis)."
        elif field == "style":
            new_style = "" if raw in ("-", "ندارد") else raw[:25]
            v, saved = await update_voice_in_catalog(vkey, style=new_style)
            notice = "سبک گوینده بروزرسانی شد." if saved else "تغییر انجام شد (خطای Redis)."
        elif field == "sample":
            v, saved = await update_voice_in_catalog(vkey, sample_text=raw[:350])
            notice = "متن نمونه بروزرسانی شد (در تست بعدی صدای جدید ساخته می‌شود)." if saved else "تغییر انجام شد (خطای Redis)."
        elif field == "ref":
            model_id = extract_fish_model_id(raw)
            if not model_id:
                await msg.reply_text(
                    "⚠️ شناسه 32 کاراکتری Fish Audio معتبر نبود.\n"
                    "لطفاً کد 32 کاراکتری یا لینک کامل صفحه صدا را دوباره بفرستید (یا /cancel بزنید):"
                )
                return
            v, saved = await update_voice_in_catalog(vkey, reference_id=model_id)
            notice = "آیدی Fish Audio با موفقیت تغییر کرد." if saved else "تغییر انجام شد (خطای Redis)."
        else:
            bot_state.admin_input_states.pop(user_id, None)
            return

        bot_state.admin_input_states.pop(user_id, None)
        if not v:
            await msg.reply_text("⚠️ گوینده مورد نظر یافت نشد.")
            return
        text, markup = await _render_admin_voice_detail(v["key"], notice=notice)
        await msg.reply_text(text, parse_mode=ParseMode.HTML, reply_markup=markup)
