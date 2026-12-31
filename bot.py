import asyncio
import logging

from telegram import Update
from telegram.error import BadRequest, NetworkError, TimedOut
from telegram.ext import (
    ApplicationBuilder,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

from config import BRAND_NAME, TELEGRAM_BOT_TOKEN, close_ai_clients
from handlers.admin_broadcast import broadcast_command
from handlers.admin_panel import (
    admin_callback_handler,
    admin_command,
    cancel_admin_input_command,
    debug_command,
    worker_command,
)
from handlers.guest import handle_guest_message
from handlers.menu_ui import (
    currency_callback_handler,
    currency_command,
    menu_callback_handler,
    menu_command,
    reset_command,
    start_command,
    translate_command,
    translator_callback_handler,
)
from handlers.messages import handle_message
from handlers.music_ui import music_search_callback_handler
from handlers.state import bot_state
from handlers.utils import _maybe_await, close_qa_cache_http
from handlers.voice_ui import (
    setvoice_callback_handler,
    setvoice_command,
    tts_callback_handler,
    voice_action_callback_handler,
)
from services.audio import close_audio_http
from services.currency import close_currency_http
from services.image_search import close_image_search_http
from services.media import close_media_http
from services.menu_builder import close_menu_http
from services.music_recognize import close_music_recognize_http
from services.music_search import close_music_search_http
from services.social_worker import (
    close_social_worker_http,
    handle_credits_command,
    handle_social_callback,
)
from services.storage import close_storage_http
from services.translator import close_translator_http
from services.user_state import close_user_state_http
from services.voices import close_voices_http

logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)
logger = logging.getLogger(__name__)


async def _post_shutdown(application) -> None:
    """بستن تمیز تمام کلاینت‌های HTTP در هنگام خاموشی یا ری‌استارت ربات"""
    if bot_state.draft_http and not bot_state.draft_http.is_closed:
        try:
            await bot_state.draft_http.aclose()
        except Exception:
            pass
    bot_state.draft_http = None
    bot_state.draft_http_loop_id = None
    await asyncio.gather(
        close_storage_http(),
        close_media_http(),
        close_voices_http(),
        close_social_worker_http(),
        close_music_search_http(),
        close_audio_http(),
        close_image_search_http(),
        close_music_recognize_http(),
        close_ai_clients(),
        close_user_state_http(),
        close_menu_http(),
        close_currency_http(),
        close_translator_http(),
        _maybe_await(close_qa_cache_http()),
        return_exceptions=True,
    )


async def _global_error_handler(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    err = context.error
    if isinstance(err, (NetworkError, TimedOut)) and not isinstance(err, BadRequest):
        logger.warning("خطای موقت شبکه تلگرام: %s", err)
        return
    logger.exception("خطای مدیریت‌نشده در هندلر تلگرام: %s", err)


def main() -> None:
    if not TELEGRAM_BOT_TOKEN:
        raise RuntimeError("متغیر TELEGRAM_BOT_TOKEN تعریف نشده است.")

    app = (
        ApplicationBuilder()
        .token(TELEGRAM_BOT_TOKEN)
        .concurrent_updates(True)
        .http_version("1.1")
        .get_updates_http_version("1.1")
        .connect_timeout(30.0)
        .read_timeout(60.0)
        .write_timeout(120.0)
        .pool_timeout(30.0)
        .post_shutdown(_post_shutdown)
        .build()
    )
    # بسیار مهم: ثبت هندلر Guest Mode قبل از تمام هندلرها تا در PTB 22.8 وارد CommandHandler یا handle_message نشود
    app.add_handler(
        MessageHandler(filters.UpdateType.GUEST_MESSAGE, handle_guest_message)
    )
    app.add_handler(CommandHandler("start", start_command))
    app.add_handler(CommandHandler("reset", reset_command))
    app.add_handler(CommandHandler(["menu", "home"], menu_command))
    app.add_handler(CommandHandler("debug", debug_command))
    app.add_handler(CommandHandler("worker", worker_command))
    app.add_handler(CommandHandler(["credits", "quota"], handle_credits_command))
    app.add_handler(CommandHandler(["broadcast", "brodcast"], broadcast_command))
    app.add_handler(CommandHandler(["setvoice", "speaker", "setvc"], setvoice_command))
    app.add_handler(CommandHandler(["admin", "panel", "adminvoices"], admin_command))
    app.add_handler(CommandHandler("cancel", cancel_admin_input_command))
    app.add_handler(CommandHandler(["currency", "arz", "fx"], currency_command))
    app.add_handler(CommandHandler(["translate", "tr"], translate_command))
    app.add_handler(CallbackQueryHandler(currency_callback_handler, pattern="^fx:"))
    app.add_handler(CallbackQueryHandler(translator_callback_handler, pattern="^tr:"))
    app.add_handler(CallbackQueryHandler(tts_callback_handler, pattern="^tts_this$"))
    app.add_handler(CallbackQueryHandler(setvoice_callback_handler, pattern="^sv:"))
    app.add_handler(CallbackQueryHandler(voice_action_callback_handler, pattern="^vc:"))
    app.add_handler(CallbackQueryHandler(admin_callback_handler, pattern="^adm:"))
    app.add_handler(CallbackQueryHandler(menu_callback_handler, pattern="^mn:"))
    app.add_handler(CallbackQueryHandler(music_search_callback_handler, pattern="^ms:"))
    app.add_handler(
        CallbackQueryHandler(
            handle_social_callback,
            pattern=r"^soc_(rec|cap|hd|cancel|720|1080|mp3|mretry):",
        )
    )
    supported_filters = (
        (
            filters.TEXT
            | filters.PHOTO
            | filters.CAPTION
            | filters.Document.ALL
            | filters.VOICE
            | filters.AUDIO
            | filters.VIDEO
            | filters.VIDEO_NOTE
        )
        & ~filters.COMMAND
        & ~filters.UpdateType.GUEST_MESSAGE
    )
    app.add_handler(MessageHandler(supported_filters, handle_message))
    app.add_error_handler(_global_error_handler)

    logger.info("ربات چندرسانه‌ای %s با موفقیت اجرا شد.", BRAND_NAME)
    app.run_polling(drop_pending_updates=True, allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()

# END_OF_BOT_FILE
