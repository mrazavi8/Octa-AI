from __future__ import annotations

import asyncio
import html
import io
import logging

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Message
from telegram.constants import ParseMode
from telegram.error import TelegramError

from handlers.state import bot_state
from handlers.utils import _build_rtl_pagination_row, _safe_delete, _safe_status, _tg_retry
from services.audio import generate_persian_voice
from services.voices import (
    add_voice_to_catalog,
    ensure_voices_loaded,
    gender_emoji,
    gender_label,
    get_global_default_gender,
    get_sample_file_id,
    get_top_popular_keys,
    get_voice_by_key,
    get_voice_catalog,
    get_voice_page_size,
    get_voice_usage_count,
    get_voices_by_gender,
    is_voice_new,
    save_sample_file_id,
    voice_display_name,
)

logger = logging.getLogger(__name__)

ADMIN_SORT_PAGE_SIZE = 10


async def _render_admin_voices_list(tab: str = "female") -> tuple[str, InlineKeyboardMarkup]:
    await ensure_voices_loaded()
    f_list = get_voices_by_gender("female")
    m_list = get_voices_by_gender("male")
    if tab not in ("female", "male"):
        tab = "female"

    g_def = get_global_default_gender()
    ps = get_voice_page_size()
    tab_code = "f" if tab == "female" else "m"
    f_tab_lbl = f"👩 خانم‌ها ({len(f_list)}) ▾" if tab == "female" else f"👩 خانم‌ها ({len(f_list)})"
    m_tab_lbl = f"👨 آقایان ({len(m_list)}) ▾" if tab == "male" else f"👨 آقایان ({len(m_list)})"

    text = (
        "🎙 <b>مدیریت گوینده‌های ربات</b>\n\n"
        "• ترتیب نمایش به کاربر: <b>1) 2 صدای محبوب (🔥) ← 2) صداهای جدید (🆕) ← 3) ترتیب دستی شما</b>\n"
        f"• پیش‌فرض کاربران جدید: <b>{gender_label(g_def)}</b> | هر صفحه: <b>{ps} صدا</b>\n"
        "• روی نام هر گوینده بزنید تا ویرایش، تست، مخفی یا به ردیف اول منتقلش کنید:"
    )

    rows: list[list[InlineKeyboardButton]] = [
        [
            InlineKeyboardButton(m_tab_lbl, callback_data="adm:vlist:m"),
            InlineKeyboardButton(f_tab_lbl, callback_data="adm:vlist:f"),
        ]
    ]

    group = f_list if tab == "female" else m_list
    pop_keys = set(get_top_popular_keys(tab, limit=2))
    if group:
        for idx, v in enumerate(group, start=1):
            marks = ""
            if v.get("hidden"):
                marks += "🙈 "
            if v.get("default"):
                marks += "⭐ "
            if v["key"] in pop_keys and not v.get("hidden"):
                marks += "🔥 "
            if is_voice_new(v) and not v.get("hidden"):
                marks += "🆕 "
            uses = get_voice_usage_count(v["key"])
            use_tag = f" ({uses})" if uses > 0 else ""
            rows.append([
                InlineKeyboardButton(
                    f"{idx}. {marks}{voice_display_name(v)}{use_tag}",
                    callback_data=f"adm:vopen:{v['key']}",
                )
            ])
    else:
        rows.append([InlineKeyboardButton("— هیچ گوینده‌ای در این دسته نیست —", callback_data="adm:noop")])

    rows.append([
        InlineKeyboardButton("➕ افزودن صدای آقا", callback_data="adm:vadd:m"),
        InlineKeyboardButton("➕ افزودن صدای خانم", callback_data="adm:vadd:f"),
    ])
    rows.append([
        InlineKeyboardButton("📊 چیدمان با محبوبیت", callback_data=f"adm:vpop:{tab_code}"),
        InlineKeyboardButton("↕️ تغییر ترتیب نمایش", callback_data=f"adm:vsort:{tab_code}:0"),
    ])
    rows.append([
        InlineKeyboardButton("⚡ کش کردن نمونه‌ها", callback_data="adm:prewarm"),
        InlineKeyboardButton(f"📄 هر صفحه: {ps} صدا", callback_data=f"adm:psize:{tab_code}"),
    ])
    rows.append([
        InlineKeyboardButton("📥 بازیابی بکاپ", callback_data="adm:restore"),
        InlineKeyboardButton("💾 دریافت بکاپ JSON", callback_data="adm:backup"),
    ])
    next_g = "m" if g_def == "female" else "f"
    next_g_lbl = "آقا" if g_def == "female" else "خانم"
    rows.append([
        InlineKeyboardButton("👀 پیش‌نمایش کاربر", callback_data="adm:preview"),
        InlineKeyboardButton(f"🔄 پیش‌فرض: {gender_label(g_def)}→{next_g_lbl}", callback_data=f"adm:defgen:{next_g}"),
    ])
    rows.append([InlineKeyboardButton("🔙 بازگشت به پنل مدیریت", callback_data="adm:home")])
    return text, InlineKeyboardMarkup(rows)


async def _render_admin_sort_view(
    tab: str = "female",
    page: int = 0,
    selected_key: str | None = None,
) -> tuple[str, InlineKeyboardMarkup]:
    await ensure_voices_loaded()
    if tab not in ("female", "male"):
        tab = "female"
    tab_code = "f" if tab == "female" else "m"
    group = get_voices_by_gender(tab)
    total = len(group)

    pages = [group[i : i + ADMIN_SORT_PAGE_SIZE] for i in range(0, total, ADMIN_SORT_PAGE_SIZE)] or [[]]
    cur_page = max(0, min(len(pages) - 1, page))
    page_items = pages[cur_page]
    offset = cur_page * ADMIN_SORT_PAGE_SIZE

    sel_voice = get_voice_by_key(selected_key) if selected_key else None
    if sel_voice and sel_voice["gender"] != tab:
        sel_voice = None

    sel_banner = ""
    if sel_voice:
        sel_banner = (
            f"\n📍 <b>«{html.escape(sel_voice['name'])}» انتخاب شده است:</b>\n"
            "• روی نام هر ردیف دیگری بزنید تا مستقیم به همان ردیف منتقل شود، یا دکمه «🔝 انتقال به ردیف اول» را بزنید.\n"
        )

    text = (
        f"↕️ <b>مرتب‌سازی دستی گوینده‌های {gender_label(tab)} ({total})</b>\n"
        "• با ⬆️ و ⬇️ یک پله جابه‌جا کنید.\n"
        "• برای پرش مستقیم، اول روی <b>نام گوینده</b> بزنید و سپس ردیف مقصد (یا 🔝 نفر اول) را انتخاب کنید."
        f"{sel_banner}"
    )

    rows: list[list[InlineKeyboardButton]] = []
    if sel_voice:
        rows.append([
            InlineKeyboardButton("❌ لغو انتخاب", callback_data=f"adm:vsel:clr:{tab_code}:{cur_page}"),
            InlineKeyboardButton(
                f"🔝 انتقال «{sel_voice['name']}» به ردیف اول",
                callback_data=f"adm:vmove:top:{sel_voice['key']}:{cur_page}",
            ),
        ])

    for local_i, v in enumerate(page_items):
        abs_idx = offset + local_i
        is_sel = bool(sel_voice and sel_voice["key"] == v["key"])
        prefix = "📍 " if is_sel else f"{abs_idx + 1}. "
        marks = ("🙈 " if v.get("hidden") else "") + ("⭐ " if v.get("default") else "")
        name_lbl = f"{prefix}{marks}{v['name']}"

        down_btn = (
            InlineKeyboardButton("⬇️", callback_data=f"adm:vmove:d:{v['key']}:{cur_page}")
            if abs_idx < total - 1
            else InlineKeyboardButton("—", callback_data="adm:noop")
        )
        up_btn = (
            InlineKeyboardButton("⬆️", callback_data=f"adm:vmove:u:{v['key']}:{cur_page}")
            if abs_idx > 0
            else InlineKeyboardButton("🔝", callback_data="adm:noop")
        )
        name_btn = InlineKeyboardButton(name_lbl, callback_data=f"adm:vsel:{v['key']}:{cur_page}")
        rows.append([down_btn, up_btn, name_btn])

    if len(pages) > 1:
        nav = _build_rtl_pagination_row(
            pages,
            cur_page,
            next_cb=f"adm:vsort:{tab_code}:{cur_page + 1}",
            prev_cb=f"adm:vsort:{tab_code}:{cur_page - 1}",
            noop_cb="adm:noop",
        )
        if nav:
            rows.append(nav)

    rows.append([InlineKeyboardButton("✅ پایان مرتب‌سازی و بازگشت", callback_data=f"adm:vlist:{tab_code}")])
    return text, InlineKeyboardMarkup(rows)


async def _render_admin_voice_detail(voice_key: str, notice: str = "") -> tuple[str, InlineKeyboardMarkup]:
    await ensure_voices_loaded()
    v = get_voice_by_key(voice_key)
    if not v:
        return await _render_admin_voices_list("female")

    tab_code = "f" if v["gender"] == "female" else "m"
    group = get_voices_by_gender(v["gender"])
    rank = next((i + 1 for i, item in enumerate(group) if item["key"] == v["key"]), 1)
    uses = get_voice_usage_count(v["key"])
    star_txt = "بله ⭐ (پیش‌فرض این جنسیت)" if v.get("default") else "خیر"
    vis_txt = "🙈 مخفی (پیش‌نویس)" if v.get("hidden") else "👁 منتشرشده برای کاربران"
    new_txt = "🆕 روشن" if is_voice_new(v) else "خاموش"
    ref_display = v.get("reference_id") or "تنظیم نشده (صدای پیش‌فرض Fish)"
    notice_block = f"✅ <i>{html.escape(notice)}</i>\n\n" if notice else ""

    text = (
        f"{notice_block}"
        f"🎙 <b>مشخصات گوینده — {html.escape(v['name'])}</b>\n\n"
        f"• <b>شناسه:</b> <code>{html.escape(v['key'])}</code> | <b>ردیف دستی:</b> #{rank} از {len(group)}\n"
        f"• <b>جنسیت:</b> {gender_emoji(v['gender'])} {gender_label(v['gender'])} | <b>سبک:</b> {html.escape(v.get('style') or 'ندارد')}\n"
        f"• <b>وضعیت:</b> {vis_txt} | <b>نشان جدید:</b> {new_txt}\n"
        f"• <b>تعداد استفاده کاربران:</b> <b>{uses}</b> بار\n"
        f"• <b>پیش‌فرض این جنسیت:</b> {star_txt}\n"
        f"• <b>آیدی Fish Audio:</b>\n<code>{html.escape(ref_display)}</code>\n"
        f"• <b>متن نمونه:</b>\n«{html.escape(v.get('sample_text', ''))}»"
    )

    swap_lbl = "🔄 انتقال به آقایان" if v["gender"] == "female" else "🔄 انتقال به خانم‌ها"
    hide_lbl = "👁 انتشار برای کاربران" if v.get("hidden") else "🙈 مخفی (پیش‌نویس)"
    new_lbl = "🆕 برداشتن نشان جدید" if is_voice_new(v) else "🆕 افزودن نشان جدید"

    rows = [
        [
            InlineKeyboardButton("🏷 تغییر سبک", callback_data=f"adm:vedit:style:{v['key']}"),
            InlineKeyboardButton("✏️ تغییر نام", callback_data=f"adm:vedit:name:{v['key']}"),
        ],
        [
            InlineKeyboardButton("🔑 تغییر آیدی صدا", callback_data=f"adm:vedit:ref:{v['key']}"),
            InlineKeyboardButton("📝 تغییر متن نمونه", callback_data=f"adm:vedit:sample:{v['key']}"),
        ],
        [
            InlineKeyboardButton(new_lbl, callback_data=f"adm:vnew:{v['key']}"),
            InlineKeyboardButton(hide_lbl, callback_data=f"adm:vhide:{v['key']}"),
        ],
        [
            InlineKeyboardButton(swap_lbl, callback_data=f"adm:vswap:{v['key']}"),
            InlineKeyboardButton("⭐ پیش‌فرض این جنسیت", callback_data=f"adm:vdef:{v['key']}"),
        ],
        [
            InlineKeyboardButton("🔝 انتقال به ردیف اول", callback_data=f"adm:vtop:{v['key']}"),
            InlineKeyboardButton("🎧 تست نمونه صدا", callback_data=f"adm:vsmp:{v['key']}"),
        ],
        [
            InlineKeyboardButton("🗑 حذف گوینده", callback_data=f"adm:vdel:{v['key']}"),
            InlineKeyboardButton("🔙 بازگشت به لیست", callback_data=f"adm:vlist:{tab_code}"),
        ],
    ]
    return text, InlineKeyboardMarkup(rows)


async def _run_prewarm_samples(bot, chat_id: int) -> None:
    bot_state.prewarm_running = True
    status = None
    try:
        await ensure_voices_loaded()
        catalog = get_voice_catalog()
        status = await bot.send_message(
            chat_id=chat_id,
            text=f"⚡ در حال بررسی کش نمونه صداها (کل: {len(catalog)} گوینده)...",
        )
        already_cached = 0
        generated = 0
        failed = 0

        for idx, v in enumerate(catalog, start=1):
            fid = await get_sample_file_id(v)
            if fid:
                already_cached += 1
                continue

            await _safe_status(
                status,
                f"⚡ در حال ساخت و کش کردن نمونه ({idx} از {len(catalog)}): {v['name']}...",
            )
            try:
                ogg_bytes, _ = await generate_persian_voice(
                    v["sample_text"],
                    gender=v["gender"],
                    voice_id=v.get("reference_id", ""),
                )
                temp_sent = await _tg_retry(
                    lambda b=ogg_bytes: bot.send_voice(
                        chat_id=chat_id,
                        voice=io.BytesIO(b),
                        disable_notification=True,
                        write_timeout=60,
                        read_timeout=60,
                    )
                )
                if temp_sent.voice and temp_sent.voice.file_id:
                    await save_sample_file_id(v, temp_sent.voice.file_id)
                    generated += 1
                await _safe_delete(temp_sent)
                await asyncio.sleep(0.4)
            except Exception as exc:
                failed += 1
                logger.warning("Prewarm failed for %s: %s", v["name"], exc)

        await _tg_retry(
            lambda: status.edit_text(
                f"✅ <b>کش نمونه صداها تکمیل شد!</b>\n\n"
                f"• ساخته و کش‌شده جدید: <b>{generated}</b>\n"
                f"• از قبل کش‌شده: <b>{already_cached}</b>\n"
                f"• ناموفق: <b>{failed}</b>",
                parse_mode=ParseMode.HTML,
            )
        )
    except Exception as exc:
        logger.error("Prewarm error: %s", exc)
        if status:
            await _safe_status(status, f"⚠️ خطا در کش کردن نمونه‌ها: {str(exc)[:180]}")
    finally:
        bot_state.prewarm_running = False


async def _prompt_admin_add_step(bot, chat_id: int, state: dict, edit_msg: Message | None = None) -> None:
    step = state["step"]
    g_lbl = gender_label(state["gender"])
    rows: list[list[InlineKeyboardButton]] = []

    if step == "name":
        prompt = (
            f"➕ <b>افزودن گوینده جدید ({g_lbl}) — مرحله 1 از 4</b>\n\n"
            "نام گوینده را بنویسید و ارسال کنید (مثلاً: <code>مریم</code> یا <code>کیان</code>):"
        )
    elif step == "style":
        prompt = (
            f"➕ <b>افزودن «{html.escape(state['name'])}» ({g_lbl}) — مرحله 2 از 4</b>\n\n"
            "سبک یا لحن گوینده را بفرستید (مثلاً: <code>صمیمی</code>، <code>رسمی</code>، <code>داستانی</code>، <code>پادکستی</code>)\n"
            "یا اگر سبک خاصی نمی‌خواهید، دکمه رد شدن را بزنید:"
        )
        rows.append([InlineKeyboardButton("⏭ بدون سبک (رد شدن)", callback_data="adm:wskip:style")])
    elif step == "ref":
        prompt = (
            f"➕ <b>افزودن «{html.escape(state['name'])}» ({g_lbl}) — مرحله 3 از 4</b>\n\n"
            "شناسه 32 کاراکتری Fish Audio (یا <b>کل لینک صفحه صدا در سایت Fish Audio</b>) را بفرستید؛\n"
            "ربات به‌صورت خودکار آیدی صدا را استخراج می‌کند:"
        )
    else:
        prompt = (
            f"➕ <b>افزودن «{html.escape(state['name'])}» ({g_lbl}) — مرحله 4 از 4</b>\n\n"
            "متن نمونه‌ای که می‌خواهید با زدن دکمه «🎧 نمونه» خوانده شود را بفرستید\n"
            "یا برای استفاده از متن پیش‌فرض دکمه زیر را بزنید:"
        )
        rows.append([InlineKeyboardButton("✨ استفاده از متن پیش‌فرض", callback_data="adm:wskip:sample")])

    rows.append([InlineKeyboardButton("❌ انصراف", callback_data="adm:cancel")])
    markup = InlineKeyboardMarkup(rows)

    if edit_msg:
        try:
            await edit_msg.edit_text(prompt, parse_mode=ParseMode.HTML, reply_markup=markup)
            return
        except TelegramError:
            pass
    await bot.send_message(chat_id=chat_id, text=prompt, parse_mode=ParseMode.HTML, reply_markup=markup)


async def _finalize_admin_add_voice(bot, chat_id: int, user_id: int, state: dict, edit_msg: Message | None = None) -> None:
    bot_state.admin_input_states.pop(user_id, None)
    new_v, saved = await add_voice_to_catalog(
        name=state["name"],
        gender=state["gender"],
        reference_id=state["reference_id"],
        style=state.get("style", ""),
        sample_text=state.get("sample_text", ""),
    )
    notice = "گوینده جدید با نشان 🆕 اضافه و در Redis ذخیره شد!" if saved else "گوینده اضافه شد (هشدار: ذخیره Redis ناموفق بود)."
    text, markup = await _render_admin_voice_detail(new_v["key"], notice=notice)
    if edit_msg:
        try:
            await edit_msg.edit_text(text, parse_mode=ParseMode.HTML, reply_markup=markup)
            return
        except TelegramError:
            pass
    await bot.send_message(chat_id=chat_id, text=text, parse_mode=ParseMode.HTML, reply_markup=markup)
