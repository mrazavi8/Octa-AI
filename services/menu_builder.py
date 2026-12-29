import asyncio
import copy
import html
import json
import logging
import re
import time
from typing import Any

import httpx
from telegram import InlineKeyboardButton, InlineKeyboardMarkup

from config import BRAND_NAME, clean_env

logger = logging.getLogger(__name__)

UPSTASH_URL = clean_env("UPSTASH_REDIS_REST_URL").rstrip("/")
UPSTASH_TOKEN = clean_env("UPSTASH_REDIS_REST_TOKEN")
MENU_REDIS_KEY = "octa:menu_schema"
MAX_MENU_DEPTH = 4
MAX_MENU_NODES = 80

# اکشن‌های داخلی پشتیبانی‌شده در ربات
AVAILABLE_ACTIONS: dict[str, str] = {
    "img_gen": "✨ ساخت عکس با هوش مصنوعی",
    "img_edit": "🪄 ویرایش عکس",
    "img_search": "🔎 جستجوی عکس واقعی",
    "video_gen": "🎬 ساخت ویدیو (به‌زودی)",
    "tts_input": "🔊 تبدیل متن به ویس فارسی",
    "music_gen": "🎵 ساخت موزیک اختصاصی (AI)",
    "music_search": "🎧 جستجو و تشخیص موزیک واقعی",
    "setvoice": "🎭 انتخاب گوینده (/setvoice)",
    "currency": "💱 ارزها، طلا، سکه و کریپتو",
    "translate": "🌐 ترجمه هوشمند",
    "credits": "🔋 سهمیه دانلودر (/credits)",
    "reset_chat": "🧹 پاک‌سازی حافظه گفت‌وگو",
}

NODE_TYPES: dict[str, str] = {
    "submenu": "📂 زیرمنو",
    "action": "⚡ ابزار داخلی",
    "text": "💬 پیام آماده",
    "url": "🔗 لینک خارجی",
}

DEFAULT_MENU_HEADERS: dict[str, str] = {
    "root": (
        "🏠 <b>منوی اصلی {brand}</b>\n\n"
        "بخش مورد نظرت را انتخاب کن، یا مثل همیشه مستقیم پیام، عکس، ویس یا لینک شبکه‌های اجتماعی را بفرست:"
    ),
    "content": (
        "🎨 <b>بخش تولید محتوا</b>\n\n"
        "نوع محتوایی که می‌خوای بسازی را انتخاب کن:"
    ),
    "c_image": (
        "🖼 <b>بخش تصویر</b>\n\n"
        "چه کاری روی تصویر انجام دهیم؟"
    ),
    "c_audio": (
        "🎧 <b>بخش صدا و موزیک</b>\n\n"
        "گزینه مورد نظرت را انتخاب کن:"
    ),
}

DEFAULT_MENU_NODES: list[dict[str, Any]] = [
    # منوی اصلی
    {"id": "content", "parent_id": "root", "title": "🎨 تولید محتوا", "type": "submenu", "target": "", "width": "full", "hidden": False},
    {"id": "currency", "parent_id": "root", "title": "💱 ارزها", "type": "action", "target": "currency", "width": "half", "hidden": False},
    {"id": "translate", "parent_id": "root", "title": "🌐 ترجمه", "type": "action", "target": "translate", "width": "half", "hidden": False},
    {"id": "voices", "parent_id": "root", "title": "🎙 انتخاب گوینده", "type": "action", "target": "setvoice", "width": "full", "hidden": False},
    # زیرمنوی تولید محتوا
    {"id": "c_image", "parent_id": "content", "title": "🖼 تصویر", "type": "submenu", "target": "", "width": "full", "hidden": False},
    {"id": "c_audio", "parent_id": "content", "title": "🎧 صدا", "type": "submenu", "target": "", "width": "half", "hidden": False},
    {"id": "c_video", "parent_id": "content", "title": "🎬 ویدیو", "type": "action", "target": "video_gen", "width": "half", "hidden": False},
    # زیرمنوی تصویر
    {"id": "b_imggen", "parent_id": "c_image", "title": "✨ ساخت عکس با AI", "type": "action", "target": "img_gen", "width": "full", "hidden": False},
    {"id": "b_imgedt", "parent_id": "c_image", "title": "🪄 ویرایش عکس", "type": "action", "target": "img_edit", "width": "half", "hidden": False},
    {"id": "b_imgsrch", "parent_id": "c_image", "title": "🔎 جستجوی عکس واقعی", "type": "action", "target": "img_search", "width": "half", "hidden": False},
    # زیرمنوی صدا
    {"id": "b_tts", "parent_id": "c_audio", "title": "🔊 تبدیل متن به ویس", "type": "action", "target": "tts_input", "width": "full", "hidden": False},
    {"id": "b_mgen", "parent_id": "c_audio", "title": "🎵 ساخت موزیک AI", "type": "action", "target": "music_gen", "width": "half", "hidden": False},
    {"id": "b_msrch", "parent_id": "c_audio", "title": "🎧 جستجو/تشخیص موزیک", "type": "action", "target": "music_search", "width": "half", "hidden": False},
    {"id": "b_vc", "parent_id": "c_audio", "title": "🎭 تغییر گوینده", "type": "action", "target": "setvoice", "width": "full", "hidden": False},
]

_nodes: list[dict[str, Any]] = []
_node_by_id: dict[str, dict[str, Any]] = {}
_loaded_from_redis: bool = False
_load_lock: asyncio.Lock | None = None
_load_lock_loop_id: int | None = None
_http: httpx.AsyncClient | None = None
_http_loop_id: int | None = None


def _is_redis_configured() -> bool:
    return bool(UPSTASH_URL and UPSTASH_TOKEN)


def _get_load_lock() -> asyncio.Lock:
    global _load_lock, _load_lock_loop_id
    loop_id = id(asyncio.get_running_loop())
    if _load_lock is None or _load_lock_loop_id != loop_id:
        _load_lock = asyncio.Lock()
        _load_lock_loop_id = loop_id
    return _load_lock


def _get_http() -> httpx.AsyncClient:
    global _http, _http_loop_id
    loop_id = id(asyncio.get_running_loop())
    if _http is None or _http.is_closed or _http_loop_id != loop_id:
        _http = httpx.AsyncClient(
            timeout=httpx.Timeout(8.0, connect=4.0),
            limits=httpx.Limits(max_keepalive_connections=6, max_connections=12),
        )
        _http_loop_id = loop_id
    return _http


async def close_menu_http() -> None:
    global _http, _http_loop_id
    if _http and not _http.is_closed:
        try:
            await _http.aclose()
        except Exception:
            pass
    _http = None
    _http_loop_id = None


async def _redis_cmd(*args: str) -> tuple[bool, Any]:
    if not _is_redis_configured():
        return False, None
    headers = {
        "Authorization": f"Bearer {UPSTASH_TOKEN}",
        "Content-Type": "application/json",
    }
    for attempt in range(2):
        try:
            resp = await _get_http().post(UPSTASH_URL, headers=headers, json=list(args))
            if resp.status_code == 200:
                data = resp.json()
                if isinstance(data, dict):
                    if data.get("error"):
                        logger.warning("Menu Redis error: %s", str(data["error"])[:140])
                        return False, None
                    return True, data.get("result")
                return False, None
            if attempt == 0 and resp.status_code >= 500:
                await asyncio.sleep(0.15)
                continue
            return False, None
        except Exception as exc:
            if attempt == 0:
                await asyncio.sleep(0.15)
                continue
            logger.warning("Menu Redis transient error: %s", exc)
            return False, None
    return False, None


def is_valid_menu_url(url: str) -> bool:
    u = (url or "").strip().lower()
    return u.startswith(("https://", "http://", "tg://"))


def _sanitize_node_id(raw: str, fallback: str) -> str:
    cleaned = re.sub(r"[^a-zA-Z0-9_-]", "", str(raw or "")).strip("_-")[:16]
    if not cleaned or cleaned in ("root", "clr", "home", "noop", "close"):
        return fallback
    return cleaned


def _sanitize_node(item: dict[str, Any], idx: int) -> dict[str, Any] | None:
    if not isinstance(item, dict):
        return None
    title = str(item.get("title") or "").strip()[:48]
    if not title:
        return None
    ntype = str(item.get("type") or "text").strip().lower()
    if ntype not in NODE_TYPES:
        ntype = "text"
    target = str(item.get("target") or "").strip()
    if ntype == "action" and target not in AVAILABLE_ACTIONS:
        return None
    if ntype == "url" and not is_valid_menu_url(target):
        return None
    if ntype == "text":
        target = target[:2000]
    width = "half" if str(item.get("width") or "full").strip().lower() == "half" else "full"
    parent_id = str(item.get("parent_id") or "root").strip()
    if parent_id != "root":
        parent_id = re.sub(r"[^a-zA-Z0-9_-]", "", parent_id)[:16] or "root"
    nid = _sanitize_node_id(str(item.get("id") or ""), f"btn{idx}")
    return {
        "id": nid,
        "parent_id": parent_id,
        "title": title,
        "type": ntype,
        "target": target,
        "width": width,
        "hidden": bool(item.get("hidden", False)),
    }


def _set_menu_memory(raw_nodes: list[dict[str, Any]]) -> None:
    global _nodes, _node_by_id
    cleaned: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    for idx, raw in enumerate(raw_nodes, start=1):
        node = _sanitize_node(raw, idx)
        if not node:
            continue
        if node["id"] in seen_ids:
            base = node["id"][:12]
            suffix = idx
            while f"{base}{suffix}" in seen_ids:
                suffix += 1
            node["id"] = f"{base}{suffix}"
        seen_ids.add(node["id"])
        cleaned.append(node)
        if len(cleaned) >= MAX_MENU_NODES:
            break

    if not cleaned:
        cleaned = copy.deepcopy(DEFAULT_MENU_NODES)

    submenu_ids = {n["id"] for n in cleaned if n["type"] == "submenu"}
    for n in cleaned:
        if n["parent_id"] != "root" and (
            n["parent_id"] not in submenu_ids or n["parent_id"] == n["id"]
        ):
            n["parent_id"] = "root"

    # جلوگیری از حلقه والد-فرزند
    by_id = {n["id"]: n for n in cleaned}
    for n in cleaned:
        visited = {n["id"]}
        cur = n["parent_id"]
        depth = 0
        while cur != "root" and cur in by_id and depth < MAX_MENU_DEPTH + 4:
            if cur in visited:
                n["parent_id"] = "root"
                break
            visited.add(cur)
            cur = by_id[cur]["parent_id"]
            depth += 1

    root_nodes = [n for n in cleaned if n["parent_id"] == "root"]
    if root_nodes and all(n.get("hidden") for n in root_nodes):
        root_nodes[0]["hidden"] = False

    _nodes = cleaned
    _node_by_id = {n["id"]: n for n in _nodes}


# مقداردهی اولیه در حافظه
_set_menu_memory(copy.deepcopy(DEFAULT_MENU_NODES))


async def ensure_menu_loaded() -> None:
    global _loaded_from_redis
    if _loaded_from_redis:
        return
    if not _is_redis_configured():
        _loaded_from_redis = True
        return
    async with _get_load_lock():
        if _loaded_from_redis:
            return
        ok, raw = await _redis_cmd("GET", MENU_REDIS_KEY)
        if not ok:
            return
        if isinstance(raw, str) and raw.strip():
            try:
                data = json.loads(raw)
                if isinstance(data, dict) and isinstance(data.get("nodes"), list) and data["nodes"]:
                    _set_menu_memory(data["nodes"])
                    logger.info("منوی شیشه‌ای از Redis بارگذاری شد (%d دکمه).", len(_nodes))
                _loaded_from_redis = True
            except Exception as exc:
                logger.warning("خطا در خواندن منوی Redis (از بازنویسی جلوگیری می‌شود): %s", exc)
        else:
            _loaded_from_redis = True


async def persist_menu(force: bool = False) -> bool:
    global _loaded_from_redis
    if _is_redis_configured() and not _loaded_from_redis and not force:
        logger.error("محافظ ایمنی منو فعال شد: از ذخیره قبل از لود موفق Redis جلوگیری شد.")
        return False
    payload = {"version": 1, "nodes": _nodes}
    ok, _ = await _redis_cmd("SET", MENU_REDIS_KEY, json.dumps(payload, ensure_ascii=False))
    if ok and force:
        _loaded_from_redis = True
    return ok


def get_menu_node(node_id: str) -> dict[str, Any] | None:
    return _node_by_id.get(node_id)


def get_all_menu_nodes() -> list[dict[str, Any]]:
    return list(_nodes)


def get_menu_children(parent_id: str = "root", include_hidden: bool = False) -> list[dict[str, Any]]:
    return [
        n
        for n in _nodes
        if n["parent_id"] == parent_id and (include_hidden or not n.get("hidden"))
    ]


def get_menu_depth(parent_id: str) -> int:
    depth = 0
    cur = parent_id
    visited: set[str] = set()
    while cur != "root" and cur in _node_by_id and cur not in visited and depth < 10:
        visited.add(cur)
        cur = _node_by_id[cur]["parent_id"]
        depth += 1
    return depth


def get_menu_title(parent_id: str = "root", brand_name: str | None = None) -> str:
    bname = html.escape(brand_name or BRAND_NAME)
    if parent_id == "root":
        return DEFAULT_MENU_HEADERS["root"].format(brand=bname)
    node = _node_by_id.get(parent_id)
    if parent_id in DEFAULT_MENU_HEADERS:
        return DEFAULT_MENU_HEADERS[parent_id].format(brand=bname)
    if node:
        return f"<b>{html.escape(node['title'])}</b>\n\nگزینه مورد نظرت را انتخاب کن:"
    return DEFAULT_MENU_HEADERS["root"].format(brand=bname)


def _node_to_user_button(node: dict[str, Any]) -> InlineKeyboardButton:
    if node["type"] == "url":
        return InlineKeyboardButton(node["title"], url=node["target"])
    return InlineKeyboardButton(node["title"], callback_data=f"mn:o:{node['id']}")


def render_user_menu(parent_id: str = "root", brand_name: str | None = None) -> tuple[str, InlineKeyboardMarkup]:
    if parent_id != "root" and (
        parent_id not in _node_by_id
        or _node_by_id[parent_id]["type"] != "submenu"
        or _node_by_id[parent_id].get("hidden")
    ):
        parent_id = "root"

    children = get_menu_children(parent_id, include_hidden=False)
    rows: list[list[InlineKeyboardButton]] = []
    half_buf: list[InlineKeyboardButton] = []

    def _flush_half() -> None:
        if not half_buf:
            return
        # چیدمان RTL: اولین دکمه سمت راست قرار می‌گیرد
        if len(half_buf) == 2:
            rows.append([half_buf[1], half_buf[0]])
        else:
            rows.append([half_buf[0]])
        half_buf.clear()

    for n in children:
        btn = _node_to_user_button(n)
        if n["width"] == "half":
            half_buf.append(btn)
            if len(half_buf) == 2:
                _flush_half()
        else:
            _flush_half()
            rows.append([btn])
    _flush_half()

    if parent_id != "root":
        parent_node = _node_by_id.get(parent_id)
        upper_id = parent_node["parent_id"] if parent_node else "root"
        if upper_id == "root":
            rows.append([InlineKeyboardButton("🏠 بازگشت به منوی اصلی", callback_data="mn:home")])
        else:
            rows.append([
                InlineKeyboardButton("🏠 منوی اصلی", callback_data="mn:home"),
                InlineKeyboardButton("↩️ بازگشت", callback_data=f"mn:b:{upper_id}"),
            ])
    else:
        rows.append([InlineKeyboardButton("❌ بستن منو", callback_data="mn:close")])

    return get_menu_title(parent_id, brand_name=brand_name), InlineKeyboardMarkup(rows)


def _generate_node_id(prefix: str = "m") -> str:
    idx = 1
    while f"{prefix}{idx}" in _node_by_id:
        idx += 1
    return f"{prefix}{idx}"


def _collect_descendants(node_id: str) -> set[str]:
    found: set[str] = set()
    stack = [node_id]
    while stack:
        cur = stack.pop()
        for n in _nodes:
            if n["parent_id"] == cur and n["id"] not in found:
                found.add(n["id"])
                if n["type"] == "submenu":
                    stack.append(n["id"])
    return found


async def add_menu_node(
    parent_id: str,
    title: str,
    node_type: str,
    target: str = "",
    width: str = "full",
) -> tuple[dict[str, Any] | None, bool, str]:
    await ensure_menu_loaded()
    if len(_nodes) >= MAX_MENU_NODES:
        return None, False, f"حداکثر سقف مجاز ({MAX_MENU_NODES} دکمه) پر شده است."
    if parent_id != "root":
        pnode = _node_by_id.get(parent_id)
        if not pnode or pnode["type"] != "submenu":
            parent_id = "root"
    if node_type == "submenu" and get_menu_depth(parent_id) >= MAX_MENU_DEPTH - 1:
        return None, False, f"حداکثر عمق زیرمنوها ({MAX_MENU_DEPTH} سطح) مجاز است."

    clean_title = title.strip()[:48]
    if not clean_title:
        return None, False, "عنوان دکمه نمی‌تواند خالی باشد."
    if node_type == "action" and target not in AVAILABLE_ACTIONS:
        return None, False, "اکشن انتخاب‌شده نامعتبر است."
    if node_type == "url" and not is_valid_menu_url(target):
        return None, False, "لینک باید با https:// یا http:// یا tg:// شروع شود."

    new_node = {
        "id": _generate_node_id("s" if node_type == "submenu" else "b"),
        "parent_id": parent_id,
        "title": clean_title,
        "type": node_type,
        "target": target.strip()[:2000] if node_type == "text" else target.strip(),
        "width": "half" if width == "half" else "full",
        "hidden": False,
    }
    _set_menu_memory(list(_nodes) + [new_node])
    saved = await persist_menu()
    msg = "دکمه جدید اضافه و ذخیره شد." if saved else "دکمه اضافه شد (هشدار: ذخیره Redis ناموفق بود)."
    return _node_by_id.get(new_node["id"]), saved, msg


async def update_menu_node(node_id: str, **fields: Any) -> tuple[dict[str, Any] | None, bool, str]:
    await ensure_menu_loaded()
    if node_id not in _node_by_id:
        return None, False, "دکمه یافت نشد."

    updated: list[dict[str, Any]] = []
    for n in _nodes:
        item = dict(n)
        if item["id"] == node_id:
            if "title" in fields and str(fields["title"]).strip():
                item["title"] = str(fields["title"]).strip()[:48]
            if "target" in fields:
                new_t = str(fields["target"] or "").strip()
                if item["type"] == "url" and not is_valid_menu_url(new_t):
                    return _node_by_id[node_id], False, "لینک نامعتبر است (باید با https:// یا http:// شروع شود)."
                if item["type"] == "action" and new_t not in AVAILABLE_ACTIONS:
                    return _node_by_id[node_id], False, "اکشن انتخاب‌شده نامعتبر است."
                item["target"] = new_t[:2000] if item["type"] == "text" else new_t
            if "width" in fields and fields["width"] in ("full", "half"):
                item["width"] = fields["width"]
            if "hidden" in fields:
                item["hidden"] = bool(fields["hidden"])
        updated.append(item)

    _set_menu_memory(updated)
    saved = await persist_menu()
    msg = "تغییرات ذخیره شد." if saved else "تغییرات انجام شد (هشدار: خطای Redis)."
    return _node_by_id.get(node_id), saved, msg


async def toggle_menu_node_hidden(node_id: str) -> tuple[dict[str, Any] | None, bool, str]:
    await ensure_menu_loaded()
    cur = _node_by_id.get(node_id)
    if not cur:
        return None, False, "دکمه یافت نشد."
    want_hide = not bool(cur.get("hidden"))
    if want_hide and cur["parent_id"] == "root":
        vis_root = get_menu_children("root", include_hidden=False)
        if len(vis_root) <= 1:
            return cur, False, "حداقل یک دکمه در منوی اصلی باید قابل مشاهده بماند."
    node, saved, _ = await update_menu_node(node_id, hidden=want_hide)
    msg = "دکمه مخفی شد (پیش‌نویس)." if want_hide else "دکمه منتشر شد و برای کاربران نمایش داده می‌شود."
    if not saved:
        msg += " (هشدار: خطای Redis)"
    return node, True, msg


async def toggle_menu_node_width(node_id: str) -> tuple[dict[str, Any] | None, bool, str]:
    await ensure_menu_loaded()
    cur = _node_by_id.get(node_id)
    if not cur:
        return None, False, "دکمه یافت نشد."
    next_w = "half" if cur["width"] == "full" else "full"
    node, saved, _ = await update_menu_node(node_id, width=next_w)
    lbl = "نصف‌عرض (دوتایی کنار هم)" if next_w == "half" else "تمام‌عرض (تکی در ردیف)"
    msg = f"عرض دکمه روی «{lbl}» تنظیم شد." + ("" if saved else " (هشدار: خطای Redis)")
    return node, True, msg


def move_menu_node_mem(node_id: str, direction: str) -> tuple[bool, int]:
    target = _node_by_id.get(node_id)
    if not target:
        return False, 0
    pid = target["parent_id"]
    p_indices = [i for i, n in enumerate(_nodes) if n["parent_id"] == pid]
    p_items = [_nodes[i] for i in p_indices]
    pos = next((i for i, n in enumerate(p_items) if n["id"] == node_id), -1)
    if pos < 0:
        return False, 0

    if direction == "up":
        if pos == 0:
            return False, 0
        new_pos = pos - 1
    elif direction == "down":
        if pos >= len(p_items) - 1:
            return False, pos
        new_pos = pos + 1
    elif direction == "top":
        if pos == 0:
            return False, 0
        new_pos = 0
    else:
        return False, pos

    moved = p_items.pop(pos)
    p_items.insert(new_pos, moved)
    for slot_i, item in zip(p_indices, p_items):
        _nodes[slot_i] = item
    return True, new_pos


def place_menu_node_at_target_mem(src_id: str, dst_id: str) -> tuple[bool, int]:
    src = _node_by_id.get(src_id)
    dst = _node_by_id.get(dst_id)
    if not src or not dst or src["parent_id"] != dst["parent_id"] or src_id == dst_id:
        return False, 0
    pid = src["parent_id"]
    p_indices = [i for i, n in enumerate(_nodes) if n["parent_id"] == pid]
    p_items = [_nodes[i] for i in p_indices]
    src_pos = next((i for i, n in enumerate(p_items) if n["id"] == src_id), -1)
    dst_pos = next((i for i, n in enumerate(p_items) if n["id"] == dst_id), -1)
    if src_pos < 0 or dst_pos < 0:
        return False, 0

    moved = p_items.pop(src_pos)
    p_items.insert(dst_pos, moved)
    for slot_i, item in zip(p_indices, p_items):
        _nodes[slot_i] = item
    return True, dst_pos


async def delete_menu_node(node_id: str) -> tuple[bool, str, str]:
    await ensure_menu_loaded()
    cur = _node_by_id.get(node_id)
    if not cur:
        return False, "دکمه یافت نشد.", "root"

    parent_id = cur["parent_id"]
    to_remove = _collect_descendants(node_id) | {node_id}
    remaining = [dict(n) for n in _nodes if n["id"] not in to_remove]
    if not any(n["parent_id"] == "root" and not n.get("hidden") for n in remaining):
        return False, "حداقل یک دکمه قابل مشاهده باید در منوی اصلی باقی بماند.", parent_id

    title = cur["title"]
    _set_menu_memory(remaining)
    saved = await persist_menu()
    extra = f" (همراه با {len(to_remove) - 1} زیرمجموعه)" if len(to_remove) > 1 else ""
    msg = f"دکمه «{title}»{extra} حذف شد." + ("" if saved else " (هشدار: خطای Redis)")
    return True, msg, parent_id


async def reset_menu_to_defaults() -> bool:
    await ensure_menu_loaded()
    _set_menu_memory(copy.deepcopy(DEFAULT_MENU_NODES))
    return await persist_menu(force=True)


async def export_menu_backup_bytes() -> bytes:
    await ensure_menu_loaded()
    payload = {
        "version": 1,
        "exported_at": int(time.time()),
        "nodes": _nodes,
    }
    return json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")


async def restore_menu_from_backup_bytes(raw_bytes: bytes) -> tuple[bool, str]:
    try:
        data = json.loads(raw_bytes.decode("utf-8"))
    except Exception as exc:
        return False, f"فایل JSON معتبر نیست: {exc}"

    raw_nodes = data if isinstance(data, list) else (data.get("nodes") if isinstance(data, dict) else None)
    if not isinstance(raw_nodes, list) or not raw_nodes:
        return False, "ساختار فایل بکاپ منو نامعتبر است (کلید nodes یافت نشد)."

    _set_menu_memory(raw_nodes)
    saved = await persist_menu(force=True)
    return True, f"بکاپ منو با موفقیت بازیابی شد ({len(_nodes)} دکمه)." + ("" if saved else " (هشدار: خطای Redis)")
