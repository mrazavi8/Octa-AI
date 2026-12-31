from __future__ import annotations

import asyncio
import logging
import re

from telegram import Message, MessageEntity, Update
from telegram.constants import ParseMode
from telegram.error import BadRequest, Forbidden, RetryAfter, TelegramError
from telegram.ext import ContextTypes

from config import ADMIN_USER_ID
from handlers.state import bot_state
from handlers.utils import _is_admin, _safe_status, _tg_retry
from services.storage import get_all_users, remove_user

logger = logging.getLogger(__name__)


def _extract_broadcast_text_and_entities(msg: Message) -> tuple[str, list[MessageEntity]]:
    raw_text = msg.text or ""
    m = re.match(r"^/\S+\s*", raw_text)
    if not m:
        return "", []

    prefix = m.group(0)
    direct_text = raw_text[m.end():].rstrip()
    if not direct_text:
        return "", []

    prefix_u16 = len(prefix.encode("utf-16-le")) // 2
    text_u16 = len(direct_text.encode("utf-16-le")) // 2
    shifted: list[MessageEntity] = []

    for ent in (msg.entities or ()):
        if ent.type == "bot_command" and ent.offset == 0:
            continue
        start = ent.offset - prefix_u16
        end = start + ent.length
        if end <= 0 or start >= text_u16:
            continue
        new_start = max(0, start)
        new_end = min(text_u16, end)
        new_len = new_end - new_start
        if new_len <= 0:
            continue
        shifted.append(
            MessageEntity(
                type=ent.type,
                offset=new_start,
                length=new_len,
                url=ent.url,
                user=ent.user,
                language=ent.language,
                custom_emoji_id=ent.custom_emoji_id,
            )
        )
    return direct_text, shifted


BROADCAST_GUIDE_HTML = (
    "📢 <b>راهنمای ارسال همگانی:</b>\n\n"
    "• <b>روش 1 (کپی تمیز بدون نام فرستنده — عکس، موزیک و متن فرمت‌شده):</b>\n"
    "  پیام را بفرستید، رویش <b>ریپلای</b> کنید و بنویسید <code>/broadcast</code>\n\n"
    "• <b>روش 2 (حفظ کامل اموجی‌های متحرک پرمیوم):</b>\n"
    "  روی پیام (یا پست فورواردی از کانالتان) <b>ریپلای</b> کنید و بنویسید <code>/broadcast forward</code>\n\n"
    "• <b>روش 3 (ارسال مستقیم با حفظ بولد/ایتالیک/لینک):</b>\n"
    "  بنویسید: <code>/broadcast متن فرمت‌شده شما...</code>"
)


async def broadcast_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg = update.message
    if not msg:
        return

    if not ADMIN_USER_ID:
        await msg.reply_text(
            "⚠️ برای امنیت ربات، ابتدا متغیر ADMIN_USER_ID را با آیدی عددی خود در Railway تنظیم کنید.",
            reply_to_message_id=msg.message_id,
        )
        return

    if not _is_admin(update.effective_user.id):
        await msg.reply_text(
            "⛔ این دستور فقط برای مدیر ربات فعال است.",
            reply_to_message_id=msg.message_id,
        )
        return

    if bot_state.broadcast_running:
        await msg.reply_text(
            "⏳ یک ارسال همگانی هم‌اکنون در حال انجام است؛ لطفاً تا پایان آن صبر کنید.",
            reply_to_message_id=msg.message_id,
        )
        return

    replied = msg.reply_to_message
    direct_text, direct_entities = _extract_broadcast_text_and_entities(msg)
    use_forward = bool(replied and direct_text.lower() in ("forward", "fwd", "f"))

    # «/broadcast forward» بدون ریپلای نباید خود کلمه forward را برای همه بفرستد
    if not replied and (not direct_text or direct_text.lower() in ("forward", "fwd", "f")):
        await msg.reply_text(
            BROADCAST_GUIDE_HTML,
            parse_mode=ParseMode.HTML,
            reply_to_message_id=msg.message_id,
        )
        return

    status_msg: Message | None = None
    bot_state.broadcast_running = True
    try:
        users = await get_all_users()
        if not users:
            await msg.reply_text(
                "هنوز هیچ کاربری در دیتابیس ثبت نشده است.",
                reply_to_message_id=msg.message_id,
            )
            return

        mode_label = "فوروارد (با اموجی پرمیوم)" if use_forward else ("کپی پیام" if replied else "متن فرمت‌شده")
        status_msg = await _tg_retry(
            lambda: msg.reply_text(
                f"📢 شروع ارسال همگانی ({mode_label}) برای <b>{len(users)}</b> کاربر...",
                parse_mode=ParseMode.HTML,
                reply_to_message_id=msg.message_id,
            )
        )

        sent = 0
        blocked = 0
        failed = 0

        for idx, uid in enumerate(users, start=1):
            for attempt in range(2):
                try:
                    if replied:
                        if use_forward:
                            await context.bot.forward_message(
                                chat_id=uid,
                                from_chat_id=msg.chat_id,
                                message_id=replied.message_id,
                            )
                        else:
                            await context.bot.copy_message(
                                chat_id=uid,
                                from_chat_id=msg.chat_id,
                                message_id=replied.message_id,
                            )
                    else:
                        await context.bot.send_message(
                            chat_id=uid,
                            text=direct_text,
                            entities=direct_entities or None,
                        )
                    sent += 1
                    break
                except RetryAfter as exc:
                    wait_sec = float(getattr(exc, "retry_after", 3)) + 1.0
                    logger.warning("Telegram flood limit: sleeping %.1fs", wait_sec)
                    await asyncio.sleep(wait_sec)
                except (Forbidden, BadRequest) as exc:
                    err_low = str(exc).lower()
                    if isinstance(exc, Forbidden) or "chat not found" in err_low or "blocked" in err_low or "deactivated" in err_low:
                        blocked += 1
                        await remove_user(uid)
                    else:
                        failed += 1
                        logger.warning("Broadcast error for %s: %s", uid, exc)
                    break
                except TelegramError as exc:
                    if attempt == 0:
                        await asyncio.sleep(1.0)
                        continue
                    failed += 1
                    logger.warning("Broadcast error for %s: %s", uid, exc)
                    break
            else:
                # هر دو تلاش به محدودیت سرعت خورد و پیام نرسید
                failed += 1

            await asyncio.sleep(0.05)

            if idx % 25 == 0 or idx == len(users):
                await _safe_status(
                    status_msg,
                    f"📢 در حال ارسال... ({idx} از {len(users)})\n"
                    f"✅ موفق: {sent} | 🚫 بلاک‌شده: {blocked} | ⚠️ خطا: {failed}",
                )

        await _tg_retry(
            lambda: status_msg.edit_text(
                f"✅ <b>ارسال همگانی با موفقیت تمام شد!</b>\n\n"
                f"• کل لیست: <b>{len(users)}</b> نفر\n"
                f"• ارسال موفق: <b>{sent}</b> نفر\n"
                f"• بلاک‌شده (حذف از لیست): <b>{blocked}</b> نفر\n"
                f"• خطای سایر: <b>{failed}</b> نفر",
                parse_mode=ParseMode.HTML,
            )
        )
    except Exception as exc:
        logger.exception("خطا در ارسال همگانی: %s", exc)
        err_text = f"⚠️ خطا در ارسال همگانی:\n{str(exc)[:220]}"
        if status_msg:
            await _safe_status(status_msg, err_text)
        else:
            await msg.reply_text(err_text, reply_to_message_id=msg.message_id)
    finally:
        bot_state.broadcast_running = False
