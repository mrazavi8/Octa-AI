from __future__ import annotations

import html
import inspect
import io
import logging
import time

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Message
from telegram.constants import ParseMode
from telegram.error import TelegramError

from config import BRAND_NAME
from handlers.state import bot_state
from handlers.utils import (
    _build_rtl_pagination_row,
    _maybe_await,
    _tg_retry,
    download_tg_bytes,
)
from services.menu_builder import (
    AVAILABLE_ACTIONS,
    add_menu_node,
    delete_menu_node,
    ensure_menu_loaded,
    export_menu_backup_bytes,
    get_all_menu_nodes,
    get_menu_children,
    get_menu_node,
    is_valid_menu_url,
    move_menu_node_mem,
    persist_menu,
    place_menu_node_at_target_mem,
    render_user_menu,
    reset_menu_to_defaults,
    restore_menu_from_backup_bytes,
    toggle_menu_node_hidden,
    toggle_menu_node_width,
    update_menu_node,
)

logger = logging.getLogger(__name__)

ADMIN_SORT_PAGE_SIZE = 10
_MENU_TYPE_ICONS = {"submenu": "📂", "url": "🔗", "action": "⚡", "text": "💬"}
_MENU_TYPE_LABELS = {"submenu": "زیرمنو", "action": "ابزار", "url": "لینک", "text": "متن"}


def _all_menu_nodes() -> list[dict]:
    nodes = get_all_menu_nodes()
    return list(nodes.values() if isinstance(nodes, dict) else nodes)


def _menu_children(parent_id: str) -> list[dict]:
    """فرزندان یک سطح، شامل دکمه‌های مخفی"""
    if "include_hidden" in inspect.signature(get_menu_children).parameters:
        return list(get_menu_children(parent_id, include_hidden=True))
    return list(get_menu_children(parent_id))


def _menu_action_items() -> list[tuple[str, str]]:
    if isinstance(AVAILABLE_ACTIONS, dict):
        return [
            (k, v if isinstance(v, str) else v.get("label") or v.get("title") or k)
            for k, v in AVAILABLE_ACTIONS.items()
        ]
    items = []
    for a in AVAILABLE_ACTIONS:
        if isinstance(a, str):
            items.append((a, a))
        elif isinstance(a, dict):
            key = a.get("key") or a.get("id")
            items.append((key, a.get("label") or a.get("title") or key))
        else:
            items.append((a[0], a[1]))
    return items


def _menu_cancel_markup(callback: str = "adm:mcancel") -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[InlineKeyboardButton("❌ انصراف", callback_data=callback)]])


def _menu_width_markup() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton("◧ دوتایی", callback_data="adm:mwwid:half"),
            InlineKeyboardButton("▬ تمام‌عرض", callback_data="adm:mwwid:full"),
        ],
        [InlineKeyboardButton("❌ انصراف", callback_data="adm:mcancel")],
    ])


async def _render_admin_menu_list(parent_id: str = "root") -> tuple[str, InlineKeyboardMarkup]:
    await ensure_menu_loaded()
    parent = None if parent_id == "root" else get_menu_node(parent_id)
    if parent_id != "root" and not parent:
        parent_id = "root"
    title = html.escape(parent["title"]) if parent else "منوی اصلی"
    items = _menu_children(parent_id)

    text = (
        f"🧩 <b>مدیریت منوی شیشه‌ای — {title}</b> ({len(items)})\n\n"
        "🙈 مخفی | 📂 زیرمنو | 🔗 لینک | ⚡ ابزار | 💬 متن | ◧ دوتایی | ▬ تمام‌عرض\n"
        "برای ویرایش روی هر دکمه بزنید:"
    )
    rows: list[list[InlineKeyboardButton]] = []
    for n in items:
        marks = ("🙈 " if n.get("hidden") else "") + _MENU_TYPE_ICONS.get(n.get("type"), "")
        width = "◧" if n.get("width") == "half" else "▬"
        rows.append([InlineKeyboardButton(f"{marks} {n['title']} {width}", callback_data=f"adm:mopen:{n['id']}")])
    if not items:
        rows.append([InlineKeyboardButton("— هنوز دکمه‌ای نیست —", callback_data="adm:noop")])

    rows.append([InlineKeyboardButton("↕️ تغییر جای دکمه‌ها", callback_data=f"adm:msort:{parent_id}:0")])
    rows.append([
        InlineKeyboardButton("➕ افزودن دکمه جدید", callback_data=f"adm:madd:{parent_id}"),
        InlineKeyboardButton("👀 پیش‌نمایش", callback_data=f"adm:mprev:{parent_id}"),
    ])
    rows.append([
        InlineKeyboardButton("📥 بازیابی", callback_data="adm:mrst"),
        InlineKeyboardButton("💾 بکاپ", callback_data="adm:mbkp"),
    ])
    if parent_id == "root":
        rows.append([InlineKeyboardButton("♻️ بازنشانی پیش‌فرض", callback_data="adm:mdef")])
    else:
        rows.append([InlineKeyboardButton("↩️ بازگشت به دکمه والد", callback_data=f"adm:mopen:{parent_id}")])
        rows.append([InlineKeyboardButton("🧩 منوی ریشه", callback_data="adm:mlist:root")])
    rows.append([InlineKeyboardButton("🔙 بازگشت به پنل مدیریت", callback_data="adm:home")])
    return text, InlineKeyboardMarkup(rows)


async def _render_admin_menu_detail(node_id: str, notice: str = "") -> tuple[str, InlineKeyboardMarkup]:
    await ensure_menu_loaded()
    n = get_menu_node(node_id)
    if not n:
        return await _render_admin_menu_list("root")

    ntype = n.get("type", "")
    notice_block = f"✅ <i>{html.escape(notice)}</i>\n\n" if notice else ""
    target = str(n.get("target") or "—")
    if len(target) > 700:
        target = target[:700] + "…"
    text = (
        f"{notice_block}🧩 <b>{html.escape(n['title'])}</b>\n\n"
        f"• نوع: {_MENU_TYPE_ICONS.get(ntype, '')} {_MENU_TYPE_LABELS.get(ntype, ntype)}\n"
        f"• وضعیت: {'🙈 مخفی' if n.get('hidden') else '👁 منتشرشده'}\n"
        f"• عرض: {'◧ دوتایی' if n.get('width') == 'half' else '▬ تمام‌عرض'}"
    )
    if ntype != "submenu":
        text += f"\n• مقصد: <code>{html.escape(target)}</code>"

    rows: list[list[InlineKeyboardButton]] = []
    if ntype == "submenu":
        rows.append([InlineKeyboardButton("📂 مدیریت زیرمنو", callback_data=f"adm:mlist:{node_id}")])
    edit_row = [InlineKeyboardButton("✏️ تغییر عنوان", callback_data=f"adm:medit:title:{node_id}")]
    if ntype in ("url", "text"):
        edit_row.append(InlineKeyboardButton("📝 تغییر مقصد", callback_data=f"adm:medit:target:{node_id}"))
    rows.append(edit_row)
    rows.append([
        InlineKeyboardButton("↔️ تغییر عرض", callback_data=f"adm:mwid:{node_id}"),
        InlineKeyboardButton("👁 انتشار" if n.get("hidden") else "🙈 مخفی", callback_data=f"adm:mhid:{node_id}"),
    ])
    rows.append([InlineKeyboardButton("🗑 حذف", callback_data=f"adm:mdel:{node_id}")])
    rows.append([InlineKeyboardButton("🔙 بازگشت به لیست", callback_data=f"adm:mlist:{n.get('parent_id', 'root')}")])
    return text, InlineKeyboardMarkup(rows)


async def _render_admin_menu_sort(
    parent_id: str = "root",
    page: int = 0,
    selected_id: str | None = None,
) -> tuple[str, InlineKeyboardMarkup]:
    await ensure_menu_loaded()
    items = _menu_children(parent_id)
    total = len(items)
    size = ADMIN_SORT_PAGE_SIZE
    pages = [items[i : i + size] for i in range(0, total, size)] or [[]]
    cur = max(0, min(len(pages) - 1, page))
    sel = next((n for n in items if n["id"] == selected_id), None)

    text = (
        f"↕️ <b>تغییر جای دکمه‌ها ({total})</b>\n"
        "• با ⬆️ و ⬇️ یک پله جابه‌جا کنید.\n"
        "• برای پرش مستقیم، اول نام دکمه و سپس ردیف مقصد را بزنید."
    )
    rows: list[list[InlineKeyboardButton]] = []
    if sel:
        text += f"\n\n📍 <b>«{html.escape(sel['title'])}» انتخاب شده است.</b>"
        rows.append([
            InlineKeyboardButton("❌ لغو انتخاب", callback_data=f"adm:msel:clr:{parent_id}:{cur}"),
            InlineKeyboardButton("🔝 انتقال به اول", callback_data=f"adm:mmv:top:{sel['id']}:{cur}"),
        ])

    for local_i, n in enumerate(pages[cur]):
        idx = cur * size + local_i
        prefix = "📍 " if sel and sel["id"] == n["id"] else f"{idx + 1}. "
        mark = "🙈 " if n.get("hidden") else ""
        down = (
            InlineKeyboardButton("⬇️", callback_data=f"adm:mmv:d:{n['id']}:{cur}")
            if idx < total - 1
            else InlineKeyboardButton("—", callback_data="adm:noop")
        )
        up = (
            InlineKeyboardButton("⬆️", callback_data=f"adm:mmv:u:{n['id']}:{cur}")
            if idx > 0
            else InlineKeyboardButton("🔝", callback_data="adm:noop")
        )
        rows.append([
            down,
            up,
            InlineKeyboardButton(f"{prefix}{mark}{n['title']}", callback_data=f"adm:msel:{n['id']}:{cur}"),
        ])

    if len(pages) > 1:
        nav = _build_rtl_pagination_row(
            pages,
            cur,
            next_cb=f"adm:msort:{parent_id}:{cur + 1}",
            prev_cb=f"adm:msort:{parent_id}:{cur - 1}",
            noop_cb="adm:noop",
        )
        if nav:
            rows.append(nav)
    rows.append([InlineKeyboardButton("✅ پایان و بازگشت", callback_data=f"adm:mlist:{parent_id}")])
    return text, InlineKeyboardMarkup(rows)


async def _handle_admin_menu_callback(query, user_id: int, chat_id: int, parts: list[str], bot) -> None:
    await ensure_menu_loaded()
    action = parts[1]
    arg = parts[2] if len(parts) > 2 else ""

    def _page(i: int) -> int:
        return int(parts[i]) if len(parts) > i and parts[i].isdigit() else 0

    async def _show(view: tuple[str, InlineKeyboardMarkup], toast: str | None = None) -> None:
        try:
            await query.answer(toast)
        except TelegramError:
            pass
        await query.message.edit_text(view[0], parse_mode=ParseMode.HTML, reply_markup=view[1])

    async def _missing() -> None:
        await _show(await _render_admin_menu_list("root"), "دکمه یافت نشد.")

    if action == "mlist":
        bot_state.admin_input_states.pop(user_id, None)
        bot_state.admin_menu_sort_selected.pop(user_id, None)
        await _show(await _render_admin_menu_list(arg or "root"))

    elif action == "mopen":
        bot_state.admin_input_states.pop(user_id, None)
        await _show(await _render_admin_menu_detail(arg))

    elif action == "mprev":
        text, markup = render_user_menu(arg or "root", BRAND_NAME)
        await query.answer("👀 پیش‌نمایش ارسال شد.")
        await bot.send_message(chat_id=chat_id, text=text, parse_mode=ParseMode.HTML, reply_markup=markup)

    elif action in ("mhid", "mwid"):
        if not get_menu_node(arg):
            await _missing()
            return
        toggle = toggle_menu_node_hidden if action == "mhid" else toggle_menu_node_width
        await _maybe_await(toggle(arg))
        await _show(await _render_admin_menu_detail(arg), "ثبت شد ✅")

    elif action == "msort":
        bot_state.admin_input_states.pop(user_id, None)
        sel = bot_state.admin_menu_sort_selected.get(user_id)
        await _show(await _render_admin_menu_sort(arg or "root", _page(3), sel))

    elif action == "msel":
        if arg == "clr":
            bot_state.admin_menu_sort_selected.pop(user_id, None)
            pid = parts[3] if len(parts) > 3 else "root"
            await _show(await _render_admin_menu_sort(pid, _page(4)), "انتخاب لغو شد.")
            return
        node = get_menu_node(arg)
        if not node:
            await _missing()
            return
        pid = node.get("parent_id", "root")
        prev = bot_state.admin_menu_sort_selected.get(user_id)
        prev_node = get_menu_node(prev) if prev else None
        if prev == arg:
            bot_state.admin_menu_sort_selected.pop(user_id, None)
            await _show(await _render_admin_menu_sort(pid, _page(3)), "انتخاب لغو شد.")
        elif prev_node and prev_node.get("parent_id") == pid:
            moved, new_pos = await _maybe_await(place_menu_node_at_target_mem(prev, arg))
            bot_state.admin_menu_sort_selected.pop(user_id, None)
            if moved:
                await _maybe_await(persist_menu())
            await _show(
                await _render_admin_menu_sort(pid, new_pos // ADMIN_SORT_PAGE_SIZE),
                f"به ردیف {new_pos + 1} منتقل شد ✅",
            )
        else:
            bot_state.admin_menu_sort_selected[user_id] = arg
            await _show(await _render_admin_menu_sort(pid, _page(3), arg), "📍 انتخاب شد؛ ردیف مقصد را بزنید.")

    elif action == "mmv":
        direction = {"u": "up", "d": "down", "top": "top"}.get(arg)
        nid = parts[3] if len(parts) > 3 else ""
        node = get_menu_node(nid)
        if not direction or not node:
            await _missing()
            return
        moved, new_pos = await _maybe_await(move_menu_node_mem(nid, direction))
        if direction == "top":
            bot_state.admin_menu_sort_selected.pop(user_id, None)
        if not moved:
            await query.answer("امکان جابه‌جایی بیشتر در این جهت نیست.")
            return
        await _maybe_await(persist_menu())
        await _show(
            await _render_admin_menu_sort(
                node.get("parent_id", "root"),
                new_pos // ADMIN_SORT_PAGE_SIZE,
                bot_state.admin_menu_sort_selected.get(user_id),
            ),
            f"ردیف جدید: #{new_pos + 1}",
        )

    elif action == "mdel":
        node = get_menu_node(arg)
        if not node:
            await _missing()
            return
        warn = f"⚠️ <b>حذف «{html.escape(node['title'])}»</b>\n\nمطمئن هستید؟"
        if node.get("type") == "submenu":
            warn += "\n❗️ تمام دکمه‌های داخل این زیرمنو هم حذف می‌شوند."
        markup = InlineKeyboardMarkup([[
            InlineKeyboardButton("❌ انصراف", callback_data=f"adm:mopen:{arg}"),
            InlineKeyboardButton("🗑 بله، حذف شود", callback_data=f"adm:mdelok:{arg}"),
        ]])
        await _show((warn, markup))

    elif action == "mdelok":
        node = get_menu_node(arg)
        if not node:
            await _missing()
            return
        pid = node.get("parent_id", "root")
        await _maybe_await(delete_menu_node(arg))
        toast = "حذف شد ✅" if not get_menu_node(arg) else "حذف انجام نشد."
        await _show(await _render_admin_menu_list(pid), toast)

    elif action == "mdef":
        markup = InlineKeyboardMarkup([[
            InlineKeyboardButton("❌ انصراف", callback_data="adm:mlist:root"),
            InlineKeyboardButton("♻️ بله، بازنشانی", callback_data="adm:mdefok"),
        ]])
        await _show(("⚠️ تمام تغییرات منو حذف و چیدمان پیش‌فرض برگردانده می‌شود. مطمئن هستید؟", markup))

    elif action == "mdefok":
        await _maybe_await(reset_menu_to_defaults())
        bot_state.admin_menu_sort_selected.pop(user_id, None)
        await _show(await _render_admin_menu_list("root"), "منوی پیش‌فرض بازگردانده شد ✅")

    elif action == "mbkp":
        try:
            await query.answer("💾 در حال آماده‌سازی بکاپ...")
            raw_json = await _maybe_await(export_menu_backup_bytes())
            fname = f"octa_menu_backup_{time.strftime('%Y%m%d_%H%M')}.json"
            await _tg_retry(
                lambda: bot.send_document(chat_id=chat_id, document=io.BytesIO(raw_json), filename=fname)
            )
        except Exception as exc:
            logger.error("Menu backup export error: %s", exc)
            await bot.send_message(chat_id=chat_id, text=f"⚠️ خطا در ساخت بکاپ: {str(exc)[:180]}")

    elif action == "mrst":
        bot_state.admin_input_states[user_id] = {"mode": "m_restore", "parent_id": "root"}
        await _show(("📥 فایل بکاپ <code>.json</code> منو را ارسال کنید:", _menu_cancel_markup()))

    elif action == "medit":
        nid = parts[3] if len(parts) > 3 else ""
        node = get_menu_node(nid)
        if arg not in ("title", "target") or not node:
            await _missing()
            return
        bot_state.admin_input_states[user_id] = {
            "mode": "m_edit", "field": arg, "id": nid, "parent_id": node.get("parent_id", "root"),
        }
        prompt = "✏️ عنوان جدید دکمه را بفرستید:" if arg == "title" else "📝 مقصد جدید (لینک یا متن) را بفرستید:"
        await _show((prompt, _menu_cancel_markup(f"adm:mopen:{nid}")))

    elif action == "madd":
        bot_state.admin_input_states[user_id] = {"mode": "m_add", "step": "title", "parent_id": arg or "root"}
        await _show(("➕ عنوان دکمه جدید را بفرستید:", _menu_cancel_markup()))

    elif action == "mcancel":
        state = bot_state.admin_input_states.pop(user_id, None) or {}
        await _show(await _render_admin_menu_list(state.get("parent_id", "root")), "لغو شد.")

    elif action in ("mwtype", "mwact", "mwwid"):
        state = bot_state.admin_input_states.get(user_id)
        if not state or state.get("mode") != "m_add" or not state.get("title"):
            await query.answer("این فرایند منقضی شده؛ دوباره شروع کنید.", show_alert=True)
            return

        if action == "mwtype":
            state["type"] = arg
            state["target"] = ""
            if arg == "submenu":
                state["step"] = "width"
                await _show(("عرض دکمه را انتخاب کنید:", _menu_width_markup()))
            elif arg == "action":
                state["step"] = "action"
                rows = [
                    [InlineKeyboardButton(label, callback_data=f"adm:mwact:{key}")]
                    for key, label in _menu_action_items()
                ]
                rows.append([InlineKeyboardButton("❌ انصراف", callback_data="adm:mcancel")])
                await _show(("⚡ ابزار مورد نظر را انتخاب کنید:", InlineKeyboardMarkup(rows)))
            elif arg in ("url", "text"):
                state["step"] = "target"
                prompt = "🔗 لینک را بفرستید:" if arg == "url" else "💬 متن را بفرستید:"
                await _show((prompt, _menu_cancel_markup()))
            else:
                await query.answer()

        elif action == "mwact":
            state["target"] = arg
            state["step"] = "width"
            await _show(("عرض دکمه را انتخاب کنید:", _menu_width_markup()))

        else:
            if state.get("step") != "width" or arg not in ("full", "half"):
                await query.answer()
                return
            pid = state.get("parent_id", "root")
            await _maybe_await(
                add_menu_node(
                    parent_id=pid,
                    title=state["title"],
                    node_type=state["type"],
                    target=state.get("target", ""),
                    width=arg,
                )
            )
            bot_state.admin_input_states.pop(user_id, None)
            await _show(await _render_admin_menu_list(pid), "دکمه اضافه شد ✅")

    else:
        await query.answer()


async def _handle_admin_menu_input(msg: Message, user_id: int, state: dict) -> None:
    mode = state["mode"]

    async def _reply(view: tuple[str, InlineKeyboardMarkup]) -> None:
        await msg.reply_text(view[0], parse_mode=ParseMode.HTML, reply_markup=view[1])

    if mode == "m_restore":
        doc = msg.document
        if not doc or not (doc.file_name or "").lower().endswith(".json") or (doc.file_size or 0) > 2 * 1024 * 1024:
            await msg.reply_text("⚠️ یک فایل .json (حداکثر ۲ مگابایت) بفرستید یا /cancel بزنید.")
            return
        try:
            raw_bytes = await download_tg_bytes(doc)
            ok, res_msg = await _maybe_await(restore_menu_from_backup_bytes(raw_bytes))
        except Exception as exc:
            await msg.reply_text(f"⚠️ خطا در خواندن فایل بکاپ: {str(exc)[:180]}")
            return
        if not ok:
            await msg.reply_text(f"⚠️ {res_msg}\nفایل صحیح را بفرستید یا /cancel بزنید.")
            return
        bot_state.admin_input_states.pop(user_id, None)
        await _reply(await _render_admin_menu_list("root"))
        return

    raw_t = (msg.text or "").strip()
    if not raw_t:
        await msg.reply_text("لطفاً یک پیام متنی بفرستید یا /cancel را بزنید.")
        return

    if mode == "m_add":
        if state.get("step") == "title":
            state["title"] = raw_t
            state["step"] = "type"
            rows = [
                [InlineKeyboardButton(f"{_MENU_TYPE_ICONS[t]} {_MENU_TYPE_LABELS[t]}", callback_data=f"adm:mwtype:{t}")]
                for t in ("submenu", "action", "url", "text")
            ]
            rows.append([InlineKeyboardButton("❌ انصراف", callback_data="adm:mcancel")])
            await msg.reply_text("نوع دکمه را انتخاب کنید:", reply_markup=InlineKeyboardMarkup(rows))
        elif state.get("step") == "target":
            if state.get("type") == "url" and not is_valid_menu_url(raw_t):
                await msg.reply_text("⚠️ لینک معتبر نیست؛ دوباره بفرستید یا /cancel بزنید.")
                return
            state["target"] = raw_t
            state["step"] = "width"
            await msg.reply_text("عرض دکمه را انتخاب کنید:", reply_markup=_menu_width_markup())
        else:
            await msg.reply_text("لطفاً از دکمه‌های پیام قبل انتخاب کنید یا /cancel بزنید.")
        return

    if mode == "m_edit":
        nid = state.get("id", "")
        field = state.get("field", "title")
        node = get_menu_node(nid)
        if not node:
            bot_state.admin_input_states.pop(user_id, None)
            await msg.reply_text("⚠️ دکمه یافت نشد.")
            return
        if field == "target" and node.get("type") == "url" and not is_valid_menu_url(raw_t):
            await msg.reply_text("⚠️ لینک معتبر نیست؛ دوباره بفرستید یا /cancel بزنید.")
            return
        await _maybe_await(update_menu_node(nid, **{field: raw_t}))
        bot_state.admin_input_states.pop(user_id, None)
        await _reply(await _render_admin_menu_detail(nid, notice="ذخیره شد."))
