"""
ماژول کلاینت اتصال @AIOctabot به میکروسرویس Octa-Downloader (Worker API).

هماهنگ‌شده با معماری درخواستی هوشمند ۳حالته و کیبورد متوازن ۵۰/۵۰:
- خواندن وضعیت دکمه موزیک (official / detect / none) از Worker API بدون مصرف اضافه
- کیبورد هم‌وزن ۵۰/۵۰ با پیشوندهای اختصاصی soc_rec: و soc_cap: (بدون بیرون‌زدگی از کادر ویدیو)
- پشتیبانی از ریپلای دستی روی لینک یا ویدیوهای ارسالی ربات با force_audio_scan=True
- بیدار کردن خودکار سرور دانلودر در حالت App Sleeping (Retry هوشمند روی 502/503/504)
- تحویل چندحالته رسانه (کش اختصاصی bot_tag="main" در Redis، کانال پل با copy_message، لینک مستقیم و temp_url)
- ارسال اسلایدشو با sendRichMessage بومی تلگرام + Fallback قطعی به sendMediaGroup
"""

from __future__ import annotations

import asyncio
import html
import json
import logging
import os
import re
import time
from typing import Any, Dict, List, Optional, Tuple

import httpx
from telegram import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InputMediaPhoto,
    InputMediaVideo,
    Message,
    Update,
)
from telegram.constants import ChatAction, ParseMode
from telegram.error import BadRequest, TelegramError
from telegram.ext import ContextTypes

log = logging.getLogger("aioctabot.social_worker")


# =========================================================
# ۱. تنظیمات اتصال، آستانه هوشمند موزیک و الگوهای تشخیص
# =========================================================

BOT_TAG = "main"
SMART_MUSIC_MAX_DURATION_SEC = 90
SOCIAL_CACHE_TTL = int(os.getenv("SOCIAL_CACHE_TTL_SECONDS", str(30 * 86400)))
MUSIC_CACHE_TTL = int(os.getenv("MUSIC_CACHE_TTL_SECONDS", str(60 * 86400)))

SOCIAL_URL_RE = re.compile(
    r"(https?://(?:www\.|m\.|mobile\.|vt\.|vm\.|d\.)?"
    r"(?:instagram\.com|instagr\.am|ddinstagram\.com|kkinstagram\.com|vxinstagram\.com|"
    r"eeinstagram\.com|zzinstagram\.com|"
    r"tiktok\.com|youtube\.com|youtu\.be|x\.com|twitter\.com|fxtwitter\.com|vxtwitter\.com|"
    r"pin\.it|pinterest\.com|aparat\.com|reddit\.com|redd\.it|facebook\.com|fb\.watch|"
    r"threads\.net|threads\.com|soundcloud\.com|vimeo\.com|dailymotion\.com|twitch\.tv)"
    r"[^\s<>\"'\)\]]+)",
    re.IGNORECASE,
)

MUSIC_INTENT_RE = re.compile(
    r"(آهنگ|اهنگ|موزیک|موزیك|موسيقى|موسیقی|ترانه|اسمش\s*چیه|اسم\s*آهنگ|اسم\s*اهنگ|"
    r"آهنگشو|اهنگشو|آهنگش|اهنگش|شزم|شازم|shazam|song|music|track)",
    re.IGNORECASE,
)

_http_client: Optional[httpx.AsyncClient] = None
_http_loop_id: Optional[int] = None


def _worker_url() -> str:
    return os.getenv("DOWNLOADER_WORKER_URL", "").strip().rstrip("/")


def _worker_secret() -> str:
    return os.getenv("DOWNLOADER_WORKER_SECRET", "").strip()


def _brand_tag() -> str:
    tag = os.getenv("DOWNLOADER_BRAND_TAG", "@AIOctabot").strip() or "@AIOctabot"
    return tag if tag.startswith("@") else f"@{tag}"


def _brand_footer() -> str:
    return f"📥 دانلود شده توسط {_brand_tag()}"


def is_worker_configured() -> bool:
    return bool(_worker_url() and _worker_secret())


def extract_social_url(text: str) -> Optional[str]:
    if not text:
        return None
    m = SOCIAL_URL_RE.search(text)
    if not m:
        return None
    return m.group(1).rstrip(".,;:!?\"'»)]}")


def has_music_intent(text: str) -> bool:
    return bool(text and MUSIC_INTENT_RE.search(text))


def _is_original_audio_label(title: str) -> bool:
    low = (title or "").strip().lower()
    if not low:
        return True
    return any(
        marker in low
        for marker in ("original audio", "original sound", "صدای اصلی", "صوت اصلی")
    )


def _resolve_music_button_mode(source: Optional[Dict[str, Any]]) -> str:
    """
    تعیین حالت دکمه موزیک از پاسخ Worker API یا متادیتای کش‌شده در Redis:
    - "official": موزیک رسمی در متادیتا ← دکمه «🎵 دانلود موزیک»
    - "detect": ویدیوی Original Audio کوتاه (≤۹۰ث) ← دکمه «🎵 تشخیص موزیک»
    - "none": مصاحبه/ویدیوی بالای ۹۰ث یا پست بدون ویدیو و موزیک ← مخفی
    """
    if not isinstance(source, dict):
        return "none"

    saved_mode = str(source.get("music_button_mode") or "").strip().lower()
    if saved_mode in ("official", "detect", "none"):
        return saved_mode

    music_title = str(source.get("music_title") or "").strip()
    if music_title and not _is_original_audio_label(music_title):
        return "official"

    if not bool(source.get("has_video")):
        return "none"

    max_dur = int(source.get("max_video_duration") or 0)
    if max_dur > SMART_MUSIC_MAX_DURATION_SEC:
        return "none"

    return "detect"


def _get_http() -> httpx.AsyncClient:
    global _http_client, _http_loop_id
    loop_id = id(asyncio.get_running_loop())
    if _http_client is None or _http_client.is_closed or _http_loop_id != loop_id:
        _http_client = httpx.AsyncClient(
            http2=True,
            timeout=httpx.Timeout(120.0, connect=15.0),
            limits=httpx.Limits(max_connections=30, max_keepalive_connections=10),
        )
        _http_loop_id = loop_id
    return _http_client


# =========================================================
# ۲. ارتباط سبک با Upstash Redis مشترک (کش اختصاصی bot_tag="main")
# =========================================================

def _redis_creds() -> Tuple[str, str]:
    url = os.getenv("UPSTASH_REDIS_REST_URL", "").strip().rstrip("/")
    token = os.getenv("UPSTASH_REDIS_REST_TOKEN", "").strip()
    return url, token


async def _redis_cmd(cmd: List[Any]) -> Optional[Any]:
    url, token = _redis_creds()
    if not url or not token:
        return None
    try:
        resp = await _get_http().post(
            url,
            headers={
                "Authorization": f"Bearer {token}",
                "Content-Type": "application/json",
            },
            json=cmd,
            timeout=8.0,
        )
        if resp.status_code == 200:
            data = resp.json()
            if isinstance(data, dict) and not data.get("error"):
                return data.get("result")
    except Exception as exc:
        log.debug("Upstash command error: %s", exc)
    return None


async def _redis_get_json(key: str) -> Optional[Dict[str, Any]]:
    raw = await _redis_cmd(["GET", key])
    if not raw:
        return None
    try:
        parsed = json.loads(str(raw))
        return parsed if isinstance(parsed, dict) else None
    except Exception:
        return None


async def _redis_set_json(key: str, payload: Dict[str, Any], ttl_sec: int) -> None:
    try:
        encoded = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
        await _redis_cmd(["SET", key, encoded, "EX", int(ttl_sec)])
    except Exception as exc:
        log.debug("Upstash set_json error for %s: %s", key, exc)


async def _save_main_social_cache(url_hash: str, payload: Dict[str, Any]) -> None:
    if not url_hash:
        return
    body = {**payload, "ts": int(time.time())}
    await _redis_set_json(f"octa:soc:{BOT_TAG}:{url_hash}", body, SOCIAL_CACHE_TTL)


async def _save_main_music_cache(track_hash: str, payload: Dict[str, Any]) -> None:
    if not track_hash:
        return
    body = {**payload, "ts": int(time.time())}
    await _redis_set_json(f"octa:music_fid:{BOT_TAG}:{track_hash}", body, MUSIC_CACHE_TTL)


async def _resolve_url_by_hash(url_hash: str) -> Optional[str]:
    if not url_hash:
        return None
    ref = await _redis_get_json(f"octa:cb:{url_hash}")
    target_url = str((ref or {}).get("url") or "").strip()
    if target_url:
        return target_url
    meta = await _redis_get_json(f"octa:socmeta:{url_hash}")
    target_url = str((meta or {}).get("canonical_url") or "").strip()
    return target_url or None


async def resolve_url_from_reply_message(reply_msg: Optional[Message]) -> Optional[str]:
    """
    یافتن لینک شبکه اجتماعی از پیام ریپلای‌شده:
    ۱) ابتدا در متن یا کپشن پیام ریپلای‌شده جستجو می‌کند.
    ۲) اگر کاربر روی ویدیوی ارسالی خود @AIOctabot ریپلای کرده بود، هش را از دکمه شیشه‌ای می‌خواند.
    """
    if not reply_msg:
        return None

    replied_text = (reply_msg.text or reply_msg.caption or "").strip()
    direct_url = extract_social_url(replied_text)
    if direct_url:
        return direct_url

    markup = reply_msg.reply_markup
    if markup and getattr(markup, "inline_keyboard", None):
        for row in markup.inline_keyboard:
            for btn in row:
                cb = str(getattr(btn, "callback_data", "") or "")
                if cb.startswith(("soc_cap:", "soc_rec:", "cap:", "rec:")):
                    url_hash = cb.split(":", 1)[1].strip()
                    resolved = await _resolve_url_by_hash(url_hash)
                    if resolved:
                        return resolved
    return None


# =========================================================
# ۳. فراخوانی Worker API با بیدار کردن خودکار (App Sleeping Retry)
# =========================================================

async def _call_worker(
    method: str,
    path: str,
    payload: Optional[Dict[str, Any]] = None,
    timeout: float = 115.0,
) -> Dict[str, Any]:
    base = _worker_url()
    secret = _worker_secret()
    if not base or not secret:
        return {"ok": False, "error": "سرویس دانلودر هنوز پیکربندی نشده است."}

    url = f"{base}{path}"
    headers = {
        "X-Worker-Secret": secret,
        "Content-Type": "application/json",
    }
    client = _get_http()

    for attempt in range(2):
        try:
            if method.upper() == "GET":
                resp = await client.get(url, headers=headers, timeout=timeout)
            else:
                resp = await client.post(url, headers=headers, json=payload or {}, timeout=timeout)

            if resp.status_code in (502, 503, 504) and attempt == 0:
                log.info("Worker sleeping (HTTP %s); waking via /health...", resp.status_code)
                try:
                    await client.get(f"{base}/health", timeout=15.0)
                except Exception:
                    pass
                await asyncio.sleep(2.0)
                continue

            if resp.status_code == 401:
                return {"ok": False, "error": "خطای احراز هویت با سرور دانلودر (عدم تطابق Worker Secret)."}

            try:
                data = resp.json()
                if isinstance(data, dict):
                    return data
            except Exception:
                pass
            return {"ok": False, "error": f"پاسخ نامعتبر از سرور دانلودر (HTTP {resp.status_code})."}
        except (httpx.ConnectError, httpx.ConnectTimeout, httpx.RemoteProtocolError) as exc:
            if attempt == 0:
                log.info("Worker connection retry after cold start (%s)...", type(exc).__name__)
                try:
                    await client.get(f"{base}/health", timeout=15.0)
                except Exception:
                    pass
                await asyncio.sleep(2.0)
                continue
            return {"ok": False, "error": "ارتباط با سرور دانلودر برقرار نشد. لطفاً لحظاتی بعد دوباره تلاش کنید."}
        except httpx.ReadTimeout:
            return {"ok": False, "error": "زمان پردازش این لینک بیش از حد مجاز طول کشید."}
        except Exception as exc:
            log.exception("Unexpected worker call error: %s", exc)
            return {"ok": False, "error": "خطای داخلی در ارتباط با سرور دانلودر."}

    return {"ok": False, "error": "سرور دانلودر در دسترس نیست."}


# =========================================================
# ۴. ساخت کیبورد متوازن ۵۰/۵۰ و ابزارهای استخراج file_id
# =========================================================

def _build_inline_keyboard(
    url_hash: str,
    has_caption: bool,
    music_button_mode: str = "none",
) -> Optional[InlineKeyboardMarkup]:
    """
    چیدمان هم‌وزن ۵۰/۵۰ در یک ردیف افقی (بدون بیرون‌زدگی از کادر ویدیوی عمودی):
    - سمت چپ: «🎵 دانلود موزیک» یا «🎵 تشخیص موزیک» (soc_rec:)
    - سمت راست: «📝 دریافت کپشن» (soc_cap:)
    """
    row: List[InlineKeyboardButton] = []

    if music_button_mode == "official":
        row.append(
            InlineKeyboardButton("🎵 دانلود موزیک", callback_data=f"soc_rec:{url_hash}")
        )
    elif music_button_mode == "detect":
        row.append(
            InlineKeyboardButton("🎵 تشخیص موزیک", callback_data=f"soc_rec:{url_hash}")
        )

    if has_caption:
        row.append(
            InlineKeyboardButton("📝 دریافت کپشن", callback_data=f"soc_cap:{url_hash}")
        )

    return InlineKeyboardMarkup([row]) if row else None


def _keyboard_to_dict(markup: Optional[InlineKeyboardMarkup]) -> Optional[Dict[str, Any]]:
    return markup.to_dict() if markup else None


def _extract_file_id_from_ptb_msg(msg: Optional[Message]) -> Tuple[str, str]:
    if not msg:
        return "", ""
    if msg.video:
        return "video", msg.video.file_id
    if msg.photo:
        return "photo", msg.photo[-1].file_id
    if msg.animation:
        return "video", msg.animation.file_id
    if msg.audio:
        return "audio", msg.audio.file_id
    return "", ""


def _extract_slides_file_ids_from_rich_json(msg: Dict[str, Any]) -> List[Dict[str, str]]:
    extracted: List[Dict[str, str]] = []
    if not isinstance(msg, dict):
        return extracted

    def _walk(node: Any) -> None:
        if isinstance(node, dict):
            btype = (node.get("type") or "").lower()
            if btype == "photo":
                p = node.get("photo")
                if isinstance(p, list) and p:
                    fid = p[-1].get("file_id")
                    if fid:
                        extracted.append({"media_type": "photo", "file_id": str(fid)})
                elif isinstance(p, dict):
                    if p.get("file_id"):
                        extracted.append({"media_type": "photo", "file_id": str(p["file_id"])})
                    elif isinstance(p.get("photo"), list) and p["photo"]:
                        fid = p["photo"][-1].get("file_id")
                        if fid:
                            extracted.append({"media_type": "photo", "file_id": str(fid)})
            elif btype in ("video", "animation"):
                v = node.get("video") or node.get("animation")
                if isinstance(v, dict) and v.get("file_id"):
                    extracted.append({"media_type": "video", "file_id": str(v["file_id"])})
            for val in node.values():
                if isinstance(val, (dict, list)):
                    _walk(val)
        elif isinstance(node, list):
            for item in node:
                _walk(item)

    _walk(msg.get("rich_message") or msg)
    return extracted


# =========================================================
# ۵. ارسال رسانه (تکی، اسلایدر بومی sendRichMessage، آلبوم و کانال پل)
# =========================================================

async def _send_rich_slideshow_api(
    bot_token: str,
    chat_id: int,
    items: List[Dict[str, str]],
    caption: str,
    reply_markup: Optional[InlineKeyboardMarkup],
    reply_to_id: Optional[int],
) -> Tuple[bool, List[Dict[str, str]], str]:
    blocks: List[Dict[str, Any]] = []
    for item in items[:20]:
        mtype = item.get("media_type") or "photo"
        media_ref = item.get("value") or ""
        if not media_ref:
            continue
        if mtype == "photo":
            blocks.append({"type": "photo", "photo": {"type": "photo", "media": media_ref}})
        else:
            blocks.append(
                {
                    "type": "video",
                    "video": {"type": "video", "media": media_ref, "supports_streaming": True},
                }
            )

    if len(blocks) < 2:
        return False, [], "NOT_ENOUGH_SLIDES"

    slideshow_block: Dict[str, Any] = {"type": "slideshow", "blocks": blocks}
    if caption:
        slideshow_block["caption"] = {"text": caption[:1024]}

    payload: Dict[str, Any] = {
        "chat_id": chat_id,
        "rich_message": {"is_rtl": True, "blocks": [slideshow_block]},
    }
    if reply_to_id:
        payload["reply_parameters"] = {
            "message_id": reply_to_id,
            "allow_sending_without_reply": True,
        }
    if reply_markup:
        payload["reply_markup"] = _keyboard_to_dict(reply_markup)

    try:
        resp = await _get_http().post(
            f"https://api.telegram.org/bot{bot_token}/sendRichMessage",
            json=payload,
            timeout=70.0,
        )
        data = resp.json()
        if isinstance(data, dict) and data.get("ok"):
            fids = _extract_slides_file_ids_from_rich_json(data.get("result") or {})
            return True, fids, ""
        err = str((data or {}).get("description") or f"HTTP {resp.status_code}")
        log.info("Main bot sendRichMessage rejected: %s", err)
        return False, [], err
    except Exception as exc:
        return False, [], f"{type(exc).__name__}: {exc}"


async def _send_media_group_fallback(
    context: ContextTypes.DEFAULT_TYPE,
    chat_id: int,
    items: List[Dict[str, str]],
    caption: str,
    reply_markup: Optional[InlineKeyboardMarkup],
    reply_to_id: Optional[int],
) -> Tuple[bool, List[Dict[str, str]], str]:
    collected: List[Dict[str, str]] = []
    any_sent = False
    last_err = ""

    for start in range(0, len(items), 10):
        chunk = items[start : start + 10]
        if len(chunk) == 1:
            one = chunk[0]
            try:
                if one["media_type"] == "photo":
                    m = await context.bot.send_photo(
                        chat_id=chat_id,
                        photo=one["value"],
                        caption=caption if start == 0 else None,
                        reply_to_message_id=reply_to_id if start == 0 else None,
                        allow_sending_without_reply=True,
                    )
                else:
                    m = await context.bot.send_video(
                        chat_id=chat_id,
                        video=one["value"],
                        caption=caption if start == 0 else None,
                        supports_streaming=True,
                        reply_to_message_id=reply_to_id if start == 0 else None,
                        allow_sending_without_reply=True,
                    )
                any_sent = True
                mt, fid = _extract_file_id_from_ptb_msg(m)
                if fid:
                    collected.append({"media_type": mt or one["media_type"], "file_id": fid})
            except TelegramError as exc:
                last_err = str(exc)
            continue

        media_objs = []
        for idx, item in enumerate(chunk):
            cap_arg = caption[:1024] if (start == 0 and idx == 0 and caption) else None
            if item["media_type"] == "photo":
                media_objs.append(InputMediaPhoto(media=item["value"], caption=cap_arg))
            else:
                media_objs.append(
                    InputMediaVideo(
                        media=item["value"],
                        caption=cap_arg,
                        supports_streaming=True,
                    )
                )

        try:
            msgs = await context.bot.send_media_group(
                chat_id=chat_id,
                media=media_objs,
                reply_to_message_id=reply_to_id if start == 0 else None,
                allow_sending_without_reply=True,
                read_timeout=75.0,
                write_timeout=75.0,
            )
            any_sent = True
            for m in msgs:
                mt, fid = _extract_file_id_from_ptb_msg(m)
                if fid:
                    collected.append({"media_type": mt, "file_id": fid})
        except TelegramError as exc:
            last_err = str(exc)

    if any_sent and reply_markup:
        try:
            await context.bot.send_message(
                chat_id=chat_id,
                text="⬇️ گزینه‌های این پست:",
                reply_markup=reply_markup,
            )
        except Exception:
            pass

    return any_sent, collected, last_err


async def _send_single_from_ref(
    context: ContextTypes.DEFAULT_TYPE,
    chat_id: int,
    media_type: str,
    media_ref: str,
    caption: str,
    reply_markup: Optional[InlineKeyboardMarkup],
    reply_to_id: Optional[int],
    width: int = 0,
    height: int = 0,
    duration: int = 0,
) -> Tuple[bool, str, str]:
    try:
        if media_type == "photo":
            msg = await context.bot.send_photo(
                chat_id=chat_id,
                photo=media_ref,
                caption=caption[:1024],
                reply_markup=reply_markup,
                reply_to_message_id=reply_to_id,
                allow_sending_without_reply=True,
                read_timeout=60.0,
                write_timeout=60.0,
            )
        else:
            kwargs: Dict[str, Any] = {
                "chat_id": chat_id,
                "video": media_ref,
                "caption": caption[:1024],
                "supports_streaming": True,
                "reply_markup": reply_markup,
                "reply_to_message_id": reply_to_id,
                "allow_sending_without_reply": True,
                "read_timeout": 75.0,
                "write_timeout": 75.0,
            }
            if width:
                kwargs["width"] = int(width)
            if height:
                kwargs["height"] = int(height)
            if duration:
                kwargs["duration"] = int(duration)
            msg = await context.bot.send_video(**kwargs)

        _, fid = _extract_file_id_from_ptb_msg(msg)
        return True, fid, ""
    except TelegramError as exc:
        return False, "", str(exc)


async def _deliver_from_bridge(
    context: ContextTypes.DEFAULT_TYPE,
    chat_id: int,
    bridge_items: List[Dict[str, Any]],
    caption: str,
    reply_markup: Optional[InlineKeyboardMarkup],
    reply_to_id: Optional[int],
) -> Tuple[bool, str]:
    if not bridge_items:
        return False, "اطلاعات کانال پل خالی است."

    if len(bridge_items) == 1:
        item = bridge_items[0]
        try:
            await context.bot.copy_message(
                chat_id=chat_id,
                from_chat_id=int(item["channel_id"]),
                message_id=int(item["message_id"]),
                caption=caption[:1024],
                reply_markup=reply_markup,
                reply_to_message_id=reply_to_id,
                allow_sending_without_reply=True,
            )
            return True, ""
        except TelegramError as exc:
            log.warning("Bridge copy_message failed: %s", exc)
            return False, (
                "خطا در انتقال فایل سنگین از کانال پل (اطمینان حاصل کنید @AIOctabot در کانال پل ادمین باشد)."
            )

    sent_any = False
    for idx, item in enumerate(bridge_items):
        try:
            await context.bot.copy_message(
                chat_id=chat_id,
                from_chat_id=int(item["channel_id"]),
                message_id=int(item["message_id"]),
                caption=caption[:1024] if idx == 0 else "",
                reply_to_message_id=reply_to_id if idx == 0 else None,
                allow_sending_without_reply=True,
            )
            sent_any = True
        except TelegramError as exc:
            log.warning("Bridge multi copy_message item %d failed: %s", idx, exc)

    if sent_any and reply_markup:
        try:
            await context.bot.send_message(
                chat_id=chat_id,
                text="⬇️ گزینه‌های این پست:",
                reply_markup=reply_markup,
            )
        except Exception:
            pass
    return sent_any, "" if sent_any else "خطا در ارسال اسلایدها از کانال پل."


def _slides_to_items(slides: List[Dict[str, Any]]) -> List[Dict[str, str]]:
    items: List[Dict[str, str]] = []
    for s in slides:
        ref = s.get("temp_url") if s.get("delivery") == "temp_url" else s.get("direct_url")
        if ref:
            items.append({"media_type": s.get("media_type") or "photo", "value": str(ref)})
    return items


async def _deliver_slideshow_with_fallback(
    context: ContextTypes.DEFAULT_TYPE,
    chat_id: int,
    items: List[Dict[str, str]],
    caption: str,
    reply_markup: Optional[InlineKeyboardMarkup],
    reply_to_id: Optional[int],
) -> Tuple[bool, List[Dict[str, str]], str]:
    ok, fids, _ = await _send_rich_slideshow_api(
        context.bot.token, chat_id, items, caption, reply_markup, reply_to_id
    )
    if ok:
        return True, fids, ""
    return await _send_media_group_fallback(
        context, chat_id, items, caption, reply_markup, reply_to_id
    )


# =========================================================
# ۶. هندلر اصلی دانلود لینک شبکه‌های اجتماعی برای @AIOctabot
# =========================================================

async def handle_social_link_message(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    raw_url: str,
    want_music_directly: bool = False,
) -> bool:
    """
    پردازش لینک شبکه اجتماعی ارسال‌شده توسط کاربر در @AIOctabot.
    اگر سرویس دانلودر تنظیم نشده باشد False برمی‌گرداند.
    """
    if not is_worker_configured() or not update.effective_chat or not update.effective_message:
        return False

    chat_id = update.effective_chat.id
    reply_to_id = update.effective_message.message_id

    if want_music_directly:
        await _run_music_recognition_flow(
            context=context,
            chat_id=chat_id,
            reply_to_id=reply_to_id,
            raw_url=raw_url,
            force_audio_scan=True,
        )
        return True

    try:
        await context.bot.send_chat_action(chat_id=chat_id, action=ChatAction.UPLOAD_VIDEO)
    except Exception:
        pass

    status_msg = await context.bot.send_message(
        chat_id=chat_id,
        text="⏳ در حال دریافت محتوا از لینک...",
        reply_to_message_id=reply_to_id,
        allow_sending_without_reply=True,
    )

    data = await _call_worker(
        "POST",
        "/api/download",
        payload={
            "url": raw_url,
            "bot_tag": BOT_TAG,
            "brand_tag": _brand_tag(),
            "use_bridge": True,
        },
        timeout=115.0,
    )

    if not data.get("ok"):
        await _safe_edit(
            status_msg, f"❌ {data.get('error') or 'دریافت محتوا از این لینک ناموفق بود.'}"
        )
        return True

    mode = data.get("mode") or "extracted"
    url_hash = str(data.get("url_hash") or "")
    canonical_url = str(data.get("canonical_url") or raw_url)
    caption_footer = _brand_footer()

    # حالت ۱: ارسال فوری از کش اختصاصی @AIOctabot در Redis
    if mode == "redis_cache" and isinstance(data.get("cached_media"), dict):
        cached = data["cached_media"]
        meta = data.get("meta") or {}
        kb = _build_inline_keyboard(
            url_hash=url_hash,
            has_caption=bool(meta.get("caption")),
            music_button_mode=_resolve_music_button_mode(meta),
        )

        if cached.get("is_slideshow") and cached.get("slides"):
            items = [
                {"media_type": s.get("media_type", "photo"), "value": s.get("file_id", "")}
                for s in cached["slides"]
                if s.get("file_id")
            ]
            if items:
                ok, _, _ = await _deliver_slideshow_with_fallback(
                    context, chat_id, items, caption_footer, kb, reply_to_id
                )
                if ok:
                    await _safe_delete(status_msg)
                    return True
        elif cached.get("file_id"):
            ok, _, _ = await _send_single_from_ref(
                context=context,
                chat_id=chat_id,
                media_type=str(cached.get("media_type") or "video"),
                media_ref=str(cached["file_id"]),
                caption=caption_footer,
                reply_markup=kb,
                reply_to_id=reply_to_id,
            )
            if ok:
                await _safe_delete(status_msg)
                return True

        # اگر file_id کش‌شده منقضی شده بود، درخواست استخراج تازه می‌فرستیم
        data = await _call_worker(
            "POST",
            "/api/download",
            payload={
                "url": canonical_url,
                "bot_tag": BOT_TAG,
                "brand_tag": _brand_tag(),
                "force_download_indices": [0],
                "use_bridge": True,
            },
            timeout=115.0,
        )
        if not data.get("ok"):
            await _safe_edit(status_msg, f"❌ {data.get('error') or 'خطا در دریافت مجدد محتوا.'}")
            return True
        mode = data.get("mode") or "extracted"

    # حالت ۲: ارسال فوری فایل سنگین از کانال خصوصی پل (bridge_cache)
    if mode == "bridge_cache" and isinstance(data.get("bridge"), dict):
        meta = data.get("meta") or {}
        kb = _build_inline_keyboard(
            url_hash=url_hash,
            has_caption=bool(meta.get("caption")),
            music_button_mode=_resolve_music_button_mode(meta),
        )
        ok_br, err_br = await _deliver_from_bridge(
            context=context,
            chat_id=chat_id,
            bridge_items=data["bridge"].get("items") or [],
            caption=caption_footer,
            reply_markup=kb,
            reply_to_id=reply_to_id,
        )
        if ok_br:
            await _safe_delete(status_msg)
            return True
        await _safe_edit(status_msg, f"❌ {err_br}")
        return True

    # حالت ۳: فایل استخراج‌شده جدید (extracted)
    slides: List[Dict[str, Any]] = data.get("slides") or []
    if not slides:
        await _safe_edit(status_msg, "❌ رسانه‌ای در این لینک پیدا نشد.")
        return True

    kb = _build_inline_keyboard(
        url_hash=url_hash,
        has_caption=bool(data.get("caption")),
        music_button_mode=_resolve_music_button_mode(data),
    )

    valid_slides = [s for s in slides if s.get("delivery") != "too_large"]
    if not valid_slides:
        await _safe_edit(status_msg, "❌ حجم فایل‌های این پست بیش از سقف مجاز تلگرام (۵۰ مگابایت) است.")
        return True

    # ۳-الف: پست تک‌رسانه‌ای
    if len(valid_slides) == 1:
        s0 = valid_slides[0]
        delivery = s0.get("delivery") or "direct_url"

        if delivery == "bridge" and s0.get("bridge"):
            ok_br, err_br = await _deliver_from_bridge(
                context, chat_id, [s0["bridge"]], caption_footer, kb, reply_to_id
            )
            if ok_br:
                await _safe_delete(status_msg)
                return True
            await _safe_edit(status_msg, f"❌ {err_br}")
            return True

        media_ref = s0.get("temp_url") if delivery == "temp_url" else s0.get("direct_url")
        ok, fid, err = await _send_single_from_ref(
            context=context,
            chat_id=chat_id,
            media_type=s0.get("media_type") or "video",
            media_ref=str(media_ref or ""),
            caption=caption_footer,
            reply_markup=kb,
            reply_to_id=reply_to_id,
            width=int(s0.get("width") or 0),
            height=int(s0.get("height") or 0),
            duration=int(s0.get("duration") or 0),
        )

        # اگر direct_url توسط تلگرام رد شد، از Worker لینک موقت یا کانال پل می‌گیریم
        if not ok and delivery == "direct_url":
            log.info("Single direct_url rejected by Telegram (%s); requesting /api/prepare_temp...", err)
            prep = await _call_worker(
                "POST",
                "/api/prepare_temp",
                payload={
                    "url": canonical_url,
                    "slide_indices": [int(s0.get("index") or 0)],
                    "use_bridge": True,
                },
                timeout=120.0,
            )
            prep_slides = (prep.get("slides") or []) if prep.get("ok") else []
            if prep_slides:
                ps0 = prep_slides[0]
                if ps0.get("delivery") == "bridge" and ps0.get("bridge"):
                    ok_br, err_br = await _deliver_from_bridge(
                        context, chat_id, [ps0["bridge"]], caption_footer, kb, reply_to_id
                    )
                    if ok_br:
                        await _safe_delete(status_msg)
                        return True
                    err = err_br
                elif ps0.get("temp_url"):
                    ok, fid, err = await _send_single_from_ref(
                        context=context,
                        chat_id=chat_id,
                        media_type=ps0.get("media_type") or "video",
                        media_ref=str(ps0["temp_url"]),
                        caption=caption_footer,
                        reply_markup=kb,
                        reply_to_id=reply_to_id,
                        width=int(ps0.get("width") or 0),
                        height=int(ps0.get("height") or 0),
                        duration=int(ps0.get("duration") or 0),
                    )

        if ok:
            await _safe_delete(status_msg)
            if fid:
                await _save_main_social_cache(
                    url_hash,
                    {
                        "is_slideshow": False,
                        "media_type": s0.get("media_type") or "video",
                        "file_id": fid,
                    },
                )
            return True

        await _safe_edit(status_msg, f"❌ ارسال فایل ناموفق بود: {err or 'خطای موقت تلگرام'}")
        return True

    # ۳-ب: پست چنداسلایدی (Slideshow)
    bridge_only = [
        s["bridge"] for s in valid_slides if s.get("delivery") == "bridge" and s.get("bridge")
    ]
    if len(bridge_only) == len(valid_slides):
        ok_br, err_br = await _deliver_from_bridge(
            context, chat_id, bridge_only, caption_footer, kb, reply_to_id
        )
        if ok_br:
            await _safe_delete(status_msg)
            return True
        await _safe_edit(status_msg, f"❌ {err_br}")
        return True

    slide_items = _slides_to_items(valid_slides)
    ok_sl, fids_sl, err_sl = await _deliver_slideshow_with_fallback(
        context, chat_id, slide_items, caption_footer, kb, reply_to_id
    )

    if not ok_sl and any(s.get("delivery") == "direct_url" for s in valid_slides):
        indices = [int(s.get("index", i)) for i, s in enumerate(valid_slides)]
        prep = await _call_worker(
            "POST",
            "/api/prepare_temp",
            payload={"url": canonical_url, "slide_indices": indices, "use_bridge": True},
            timeout=130.0,
        )
        if prep.get("ok") and prep.get("slides"):
            prep_valid = [s for s in prep["slides"] if s.get("delivery") != "too_large"]
            prep_items = _slides_to_items(prep_valid)
            if prep_items:
                ok_sl, fids_sl, err_sl = await _deliver_slideshow_with_fallback(
                    context, chat_id, prep_items, caption_footer, kb, reply_to_id
                )

    if ok_sl:
        await _safe_delete(status_msg)
        if fids_sl:
            await _save_main_social_cache(url_hash, {"is_slideshow": True, "slides": fids_sl})
        return True

    await _safe_edit(
        status_msg, f"❌ خطا در ارسال پست اسلایدی: {err_sl or 'مشکل موقت در ارتباط با تلگرام'}"
    )
    return True


# =========================================================
# ۷. تشخیص موزیک و ارسال فایل MP3 (با کش اختصاصی @AIOctabot)
# =========================================================

async def _run_music_recognition_flow(
    context: ContextTypes.DEFAULT_TYPE,
    chat_id: int,
    reply_to_id: Optional[int],
    raw_url: str,
    force_audio_scan: bool = False,
) -> None:
    try:
        await context.bot.send_chat_action(chat_id=chat_id, action=ChatAction.UPLOAD_VOICE)
    except Exception:
        pass

    status_msg = await context.bot.send_message(
        chat_id=chat_id,
        text="🎵 در حال تحلیل صدا و دریافت موزیک...",
        reply_to_message_id=reply_to_id,
        allow_sending_without_reply=True,
    )

    res = await _call_worker(
        "POST",
        "/api/recognize",
        payload={
            "url": raw_url,
            "bot_tag": BOT_TAG,
            "brand_tag": _brand_tag(),
            "download_mp3": True,
            "force_audio_scan": force_audio_scan,
        },
        timeout=135.0,
    )

    if not res.get("ok"):
        await _safe_edit(
            status_msg, f"❌ {res.get('error') or 'موزیک مشخصی در این محتوا شناسایی نشد.'}"
        )
        return

    recognized = res.get("recognized") or {}
    music = res.get("music") or {}
    artist = str(music.get("artist") or recognized.get("artist") or "").strip()
    title = str(music.get("title") or recognized.get("title") or "").strip()
    display = (
        f"{artist} - {title}"
        if (artist and title)
        else (title or artist or str(recognized.get("lyrics_query") or "موزیک"))
    )

    if not music.get("ok"):
        await _safe_edit(
            status_msg,
            f"🎵 نام آهنگ شناسایی‌شده:\n<b>{html.escape(display)}</b>\n\n⚠️ فایل کامل MP3 این آهنگ در منابع پیدا نشد.",
            parse_mode=ParseMode.HTML,
        )
        return

    caption_audio = f"🎵 <b>{html.escape(display)}</b>\n{_brand_footer()}"
    track_hash = str(music.get("track_hash") or "")
    duration = int(music.get("duration") or 0) or None

    # حالت الف: ارسال فوری از کش اختصاصی @AIOctabot
    cached_fid = str(music.get("cached_file_id") or "")
    if cached_fid:
        try:
            await context.bot.send_audio(
                chat_id=chat_id,
                audio=cached_fid,
                caption=caption_audio,
                parse_mode=ParseMode.HTML,
                reply_to_message_id=reply_to_id,
                allow_sending_without_reply=True,
            )
            await _safe_delete(status_msg)
            return
        except TelegramError as exc:
            log.info("Cached main music file_id failed (%s); falling back to temp_url", exc)

    # حالت ب: ارسال از لینک موقت امضاشده سرور دانلودر (بدون دانلود روی سرور اصلی)
    temp_url = str(music.get("temp_url") or "")
    if temp_url:
        try:
            sent_msg = await context.bot.send_audio(
                chat_id=chat_id,
                audio=temp_url,
                caption=caption_audio,
                parse_mode=ParseMode.HTML,
                title=title or display,
                performer=artist or _brand_tag(),
                duration=duration,
                reply_to_message_id=reply_to_id,
                allow_sending_without_reply=True,
                read_timeout=90.0,
                write_timeout=90.0,
            )
            await _safe_delete(status_msg)
            _, new_fid = _extract_file_id_from_ptb_msg(sent_msg)
            if new_fid and track_hash:
                await _save_main_music_cache(
                    track_hash,
                    {
                        "file_id": new_fid,
                        "artist": artist,
                        "title": title,
                        "duration": duration or 0,
                        "cover_url": str(music.get("cover_url") or ""),
                    },
                )
            return
        except TelegramError as exc:
            log.info("Direct send_audio(temp_url) failed (%s); retrying via memory bytes", exc)
            try:
                dl_resp = await _get_http().get(temp_url, timeout=60.0)
                if dl_resp.status_code == 200 and len(dl_resp.content) > 4096:
                    sent_msg = await context.bot.send_audio(
                        chat_id=chat_id,
                        audio=dl_resp.content,
                        filename=str(music.get("filename") or "music.mp3"),
                        caption=caption_audio,
                        parse_mode=ParseMode.HTML,
                        title=title or display,
                        performer=artist or _brand_tag(),
                        duration=duration,
                        reply_to_message_id=reply_to_id,
                        allow_sending_without_reply=True,
                        read_timeout=90.0,
                        write_timeout=90.0,
                    )
                    await _safe_delete(status_msg)
                    _, new_fid = _extract_file_id_from_ptb_msg(sent_msg)
                    if new_fid and track_hash:
                        await _save_main_music_cache(
                            track_hash,
                            {
                                "file_id": new_fid,
                                "artist": artist,
                                "title": title,
                                "duration": duration or 0,
                            },
                        )
                    return
            except Exception as exc2:
                log.warning("Fallback audio bytes upload failed: %s", exc2)

    await _safe_edit(
        status_msg,
        f"🎵 <b>{html.escape(display)}</b>\n❌ خطا در ارسال فایل صوتی.",
        parse_mode=ParseMode.HTML,
    )


# =========================================================
# ۸. هندلر دکمه‌های شیشه‌ای (soc_cap: و soc_rec:) و دستور تست (/worker)
# =========================================================

async def handle_social_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if not query or not query.data:
        return

    data = query.data
    chat_id = (
        query.message.chat_id
        if query.message
        else (update.effective_chat.id if update.effective_chat else 0)
    )
    reply_to_id = query.message.message_id if query.message else None
    if not chat_id:
        await query.answer()
        return

    if data.startswith("soc_cap:"):
        url_hash = data.split(":", 1)[1].strip()
        await query.answer("در حال ارسال کپشن...")
        meta = await _redis_get_json(f"octa:socmeta:{url_hash}")
        caption = str((meta or {}).get("caption") or "").strip()
        if not caption:
            await context.bot.send_message(
                chat_id=chat_id,
                text="📝 این پست کپشنی ندارد یا کپشن آن در دسترس نیست.",
                reply_to_message_id=reply_to_id,
                allow_sending_without_reply=True,
            )
            return

        full_text = f"📝 کپشن پست:\n\n{caption}"
        for i in range(0, len(full_text), 3800):
            await context.bot.send_message(
                chat_id=chat_id,
                text=full_text[i : i + 3800],
                reply_to_message_id=reply_to_id if i == 0 else None,
                allow_sending_without_reply=True,
            )
        return

    if data.startswith("soc_rec:"):
        url_hash = data.split(":", 1)[1].strip()
        target_url = await _resolve_url_by_hash(url_hash)
        if not target_url:
            await query.answer(
                "اطلاعات این لینک منقضی شده؛ لطفاً لینک را دوباره بفرستید.",
                show_alert=True,
            )
            return

        await query.answer("در حال دریافت موزیک...")
        await _run_music_recognition_flow(
            context=context,
            chat_id=chat_id,
            reply_to_id=reply_to_id,
            raw_url=target_url,
            force_audio_scan=False,
        )
        return

    await query.answer()


async def handle_worker_status_command(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    """دستور تست سلامت اتصال @AIOctabot به سرور دانلودر (/worker)."""
    if not update.effective_message:
        return
    if not is_worker_configured():
        await update.effective_message.reply_text(
            "❌ متغیرهای DOWNLOADER_WORKER_URL یا DOWNLOADER_WORKER_SECRET تنظیم نشده‌اند."
        )
        return

    wait_msg = await update.effective_message.reply_text("⏳ در حال تست ارتباط با سرور دانلودر...")
    res = await _call_worker("GET", "/api/status?ping=true", timeout=25.0)
    if not res.get("ok"):
        await _safe_edit(wait_msg, f"❌ خطا در اتصال به Worker:\n{res.get('error')}")
        return

    uptime_min = int((res.get("uptime_sec") or 0) // 60)
    redis_info = res.get("redis") or {}
    txt = (
        f"✅ <b>اتصال {_brand_tag()} به سرور دانلودر برقرار است</b>\n\n"
        f"🌐 Worker: <code>{html.escape(_worker_url())}</code>\n"
        f"⏱ آپتایم سرور دانلودر: <code>{uptime_min}</code> دقیقه\n"
        f"🗄 اکانت‌های سالم Redis: <code>{redis_info.get('healthy_accounts', 0)}/{redis_info.get('total_accounts', 0)}</code>\n"
        f"🌉 کانال پل: {'✅ فعال' if (res.get('config') or {}).get('bridge_channel_enabled') else '⚪ غیرفعال'}"
    )
    await _safe_edit(wait_msg, txt, parse_mode=ParseMode.HTML)


async def _safe_delete(msg: Optional[Message]) -> None:
    if not msg:
        return
    try:
        await msg.delete()
    except Exception:
        pass


async def _safe_edit(
    msg: Optional[Message], text: str, parse_mode: Optional[str] = None
) -> None:
    if not msg:
        return
    try:
        await msg.edit_text(text[:4096], parse_mode=parse_mode)
    except BadRequest:
        pass
    except Exception:
        pass
