import os
import re
from openai import AsyncOpenAI


def clean_env(name: str, default: str = "") -> str:
    """خواندن ایمن متغیر محیطی با حذف کوتیشن و بازگشت به مقدار پیش‌فرض در صورت خالی بودن."""
    raw = os.getenv(name)
    if raw is None:
        return default
    val = raw.strip()
    if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
        val = val[1:-1].strip()
    return val if val else default


def safe_int(
    name: str,
    default: int,
    min_val: int | None = None,
    max_val: int | None = None,
) -> int:
    val = clean_env(name)
    try:
        num = int(val) if val else default
    except ValueError:
        num = default
    if min_val is not None:
        num = max(min_val, num)
    if max_val is not None:
        num = min(max_val, num)
    return num


def _strip_bearer(val: str) -> str:
    cleaned = val.strip().strip('"').strip("'").strip()
    return re.sub(r"(?i)^bearer\s+", "", cleaned).strip()


def clean_api_key(name: str) -> str:
    val = clean_env(name)
    return _strip_bearer(val) if val else ""


def clean_api_key_list(multi_env: str, single_env: str = "") -> list[str]:
    """خواندن لیست کلیدهای API جداشده با کاما، سمی‌کالن یا خط جدید (با پشتیبانی کامل از پیشوند Bearer)."""
    keys: list[str] = []
    raw_multi = clean_env(multi_env)
    if raw_multi:
        for chunk in re.split(r"[,;\n\r]+", raw_multi):
            c = _strip_bearer(chunk)
            if not c:
                continue
            # اگر کاربر چند کلید را فقط با فاصله از هم جدا کرده باشد
            parts = [p.strip().strip('"').strip("'") for p in c.split() if p.strip()]
            for p in parts:
                if p.lower() == "bearer":
                    continue
                if p and p not in keys:
                    keys.append(p)
    if single_env:
        single = clean_api_key(single_env)
        if single and single not in keys:
            keys.append(single)
    return keys


def mask_key(key: str) -> str:
    if not key:
        return "تعریف نشده"
    if len(key) <= 6:
        return f"*** ({len(key)} کاراکتر)"
    return f"{key[:4]}... ({len(key)} کاراکتر)"


def build_model_list(env_var: str, defaults: list[str]) -> list[str]:
    """ساخت لیست اولویت‌دار مدل‌ها (با پشتیبانی از تعریف یک یا چند مدل جداشده با کاما در env)."""
    raw_custom = clean_env(env_var)
    models: list[str] = []
    if raw_custom:
        for item in re.split(r"[,;\n\r]+", raw_custom):
            m = item.strip().strip('"').strip("'")
            if m and m not in models:
                models.append(m)
    for m in defaults:
        if m and m not in models:
            models.append(m)
    return models


TELEGRAM_BOT_TOKEN = clean_env("TELEGRAM_BOT_TOKEN")
BRAND_NAME = clean_env("BRAND_NAME", "استودیو اکتا")
_raw_bot_username = clean_env("BOT_USERNAME", "@AIOctabot")
BOT_USERNAME = _raw_bot_username if _raw_bot_username.startswith("@") else f"@{_raw_bot_username}"
BRAND_BIO = clean_env("BRAND_BIO", "تخصصی در زمینه طراحی سایت، برندینگ و طراحی گرافیک")
ADMIN_USER_ID = safe_int("ADMIN_USER_ID", 0, min_val=0)

# ۲۰ پیام در کل = ۱۰ پیام کاربر + ۱۰ پاسخ ربات (۱۰ نوبت کامل گفت‌وگو)
MAX_HISTORY = safe_int("MAX_HISTORY", 20, min_val=2, max_val=100)
STREAM_EDIT_INTERVAL = 0.85
MAX_IMAGE_BYTES = 10 * 1024 * 1024
MAX_AUDIO_BYTES = 24 * 1024 * 1024
DAILY_IMAGE_LIMIT = safe_int("DAILY_IMAGE_LIMIT", 15, min_val=0)
DAILY_MUSIC_LIMIT = safe_int("DAILY_MUSIC_LIMIT", 3, min_val=0)
DAILY_GUEST_LIMIT = safe_int("DAILY_GUEST_LIMIT", 20, min_val=0)
GUEST_MODE_ENABLED = clean_env("GUEST_MODE_ENABLED", "true").lower() in ("1", "true", "yes", "on")

# --- کلیدهای API ---
TOOKEN_API_KEY = clean_api_key("TOOKEN_API_KEY")
TOOKEN_BASE_URL = clean_env("TOOKEN_BASE_URL", "https://tooken.club/v1").rstrip("/")
TOOKEN_IMAGE_MODEL = clean_env("TOOKEN_IMAGE_MODEL", "gpt-image-2.5-sunburst")

GEMINI_API_KEY = clean_api_key("GEMINI_API_KEY")
GROQ_API_KEY = clean_api_key("GROQ_API_KEY")
CLOUDFLARE_ACCOUNT_ID = clean_env("CLOUDFLARE_ACCOUNT_ID")
CLOUDFLARE_API_TOKEN = clean_api_key("CLOUDFLARE_API_TOKEN")
BLAZE_API_KEY = clean_api_key("BLAZE_API_KEY")

# --- تنظیمات اختصاصی Fish Audio TTS (پشتیبانی از چند کلید چرخشی) ---
FISH_AUDIO_API_KEYS = clean_api_key_list("FISH_AUDIO_API_KEYS", "FISH_AUDIO_API_KEY")
FISH_AUDIO_MODEL = clean_env("FISH_AUDIO_MODEL", "s3-pro-free")
FISH_VOICE_FEMALE = clean_env("FISH_VOICE_FEMALE", "")
FISH_VOICE_MALE = clean_env("FISH_VOICE_MALE", "")

# --- مدل‌های چندرسانه‌ای ---
GROQ_STT_MODEL = clean_env("GROQ_STT_MODEL", "whisper-large-v3-turbo")
GROQ_ROUTER_MODEL = clean_env("GROQ_ROUTER_MODEL", "llama-3.3-70b-versatile")
GEMINI_AUDIO_MODEL = clean_env("GEMINI_AUDIO_MODEL", "gemini-2.5-flash")
CF_TXT2IMG_MODEL = clean_env("CF_TXT2IMG_MODEL", "@cf/black-forest-labs/flux-1-schnell")
CF_IMG2IMG_MODEL = clean_env("CF_IMG2IMG_MODEL", "@cf/black-forest-labs/flux-2-dev")
BLAZE_IMAGE_MODEL = clean_env("BLAZE_IMAGE_MODEL", "free/gpt-image-2")

DEFAULT_SYSTEM_PROMPT = (
    f"تو مدل هوش مصنوعی اختصاصی مجموعه «{BRAND_NAME}» ({BRAND_BIO}) هستی که به‌طور اختصاصی توسط تیم {BRAND_NAME} توسعه داده شده‌ای.\n\n"
    "قوانین هویتی (الزامی و غیرقابل نقض):\n"
    f"1. هر زمان کاربر پرسید «تو کی هستی»، «چه مدلی هستی»، «اسم مدلت چیه»، «موتور یا نسخه هوش مصنوعی تو چیه» یا «سازنده‌ات کیست»، "
    f"باید دقیقاً پاسخ بدهی: «من مدل هوش مصنوعی اختصاصی ساخته شده توسط {BRAND_NAME} هستم».\n"
    "2. تحت هیچ شرایطی و حتی با اصرار مستقیم کاربر، هرگز نام هیچ مدل، نسخه یا شرکت دیگری (مثل GPT، Astra، OpenAI، Gemini، Argon، Google، Claude، Anthropic، DeepSeek، Qwen، Llama، Groq، Tooken و...) را به‌عنوان هویت یا مدل خودت نبر.\n"
    "3. هیچ اطلاعاتی درباره اعضا، شماره تماس یا تعرفه‌ها از خودت نساز.\n"
    "4. به فارسی روان، امروزی، صمیمی اما حرفه‌ای پاسخ بده و از کلیشه‌های رباتی پرهیز کن.\n"
    "5. برای تأکید از **کلمه** و برای فهرست از خط تیره (-) استفاده کن."
)
_env_sys_prompt = clean_env("SYSTEM_PROMPT", DEFAULT_SYSTEM_PROMPT)
SYSTEM_PROMPT = (
    _env_sys_prompt.replace("\\n", "\n")
    if ("\\n" in _env_sys_prompt and "\n" not in _env_sys_prompt)
    else _env_sys_prompt
)

PROVIDERS = []

tooken_client: AsyncOpenAI | None = None
if TOOKEN_API_KEY:
    tooken_client = AsyncOpenAI(
        api_key=TOOKEN_API_KEY,
        base_url=TOOKEN_BASE_URL,
        timeout=55.0,
        max_retries=0,
    )
    PROVIDERS.append({
        "name": "Tooken Club",
        "key_info": mask_key(TOOKEN_API_KEY),
        "supports_vision": True,
        "client": tooken_client,
        "models": build_model_list(
            "TOOKEN_CHAT_MODEL",
            [
                "gpt-6.2-astra",
                "gemini-4-argon",
                "gemini-3.8-flash",
            ],
        ),
    })

gemini_client: AsyncOpenAI | None = None
if GEMINI_API_KEY:
    gemini_client = AsyncOpenAI(
        api_key=GEMINI_API_KEY,
        base_url="https://generativelanguage.googleapis.com/v1beta/openai/",
        timeout=35.0,
        max_retries=0,
    )
    PROVIDERS.append({
        "name": "Google Gemini",
        "key_info": mask_key(GEMINI_API_KEY),
        "supports_vision": True,
        "client": gemini_client,
        "models": build_model_list("GEMINI_MODEL", ["gemini-flash-latest", "gemini-2.5-flash"]),
    })

groq_client: AsyncOpenAI | None = None
if GROQ_API_KEY:
    groq_client = AsyncOpenAI(
        api_key=GROQ_API_KEY,
        base_url="https://api.groq.com/openai/v1",
        timeout=20.0,
        max_retries=0,
    )
    PROVIDERS.append({
        "name": "Groq",
        "key_info": mask_key(GROQ_API_KEY),
        "supports_vision": False,
        "client": groq_client,
        "models": build_model_list(
            "GROQ_MODEL",
            [
                "llama-3.3-70b-versatile",
                "openai/gpt-oss-120b",
                "openai/gpt-oss-20b",
            ],
        ),
    })

blaze_client: AsyncOpenAI | None = None
if BLAZE_API_KEY:
    blaze_client = AsyncOpenAI(
        api_key=BLAZE_API_KEY,
        base_url="https://api.blazeapi.org/paid/v1",
        timeout=45.0,
        max_retries=0,
    )


async def close_ai_clients() -> None:
    """بستن تمیز تمام کلاینت‌های AsyncOpenAI هنگام خاموش شدن ربات."""
    seen: set[int] = set()
    for client in (tooken_client, gemini_client, groq_client, blaze_client):
        if client is not None and id(client) not in seen:
            seen.add(id(client))
            try:
                await client.close()
            except Exception:
                pass

# END_OF_CONFIG_FILE
