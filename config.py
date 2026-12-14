import os
from openai import AsyncOpenAI


def clean_env(name: str, default: str = "") -> str:
    """خواندن متغیر محیطی و حذف فاصله‌ها یا کوتیشن‌های اضافه احتمالی"""
    val = os.getenv(name, default).strip()
    if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
        val = val[1:-1].strip()
    return val


def safe_int(name: str, default: int) -> int:
    """تبدیل ایمن متغیر محیطی به عدد صحیح بدون کرش کردن در صورت مقدار نامعتبر"""
    val = clean_env(name)
    if not val:
        return default
    try:
        return int(val)
    except ValueError:
        return default


def clean_api_key(name: str) -> str:
    """پاک‌سازی کلید API از فاصله، کوتیشن یا پیشوند Bearer"""
    val = clean_env(name)
    if val.lower().startswith("bearer "):
        val = val[7:].strip()
    return val


def mask_key(key: str) -> str:
    """نمایش امن ۴ کاراکتر اول و طول کلید برای عیب‌یابی"""
    if not key:
        return "تعریف نشده"
    prefix = key[:4] if len(key) >= 4 else key
    return f"{prefix}... ({len(key)} کاراکتر)"


def build_model_list(env_var: str, defaults: list[str]) -> list[str]:
    custom = clean_env(env_var)
    models = [custom] if custom else []
    for m in defaults:
        if m not in models:
            models.append(m)
    return models


# --- تنظیمات پایه و برند ---
TELEGRAM_BOT_TOKEN = clean_env("TELEGRAM_BOT_TOKEN")
BRAND_NAME = clean_env("BRAND_NAME", "استودیو اکتا")
BRAND_BIO = clean_env(
    "BRAND_BIO",
    "تخصصی در زمینه طراحی سایت، برندینگ و طراحی گرافیک",
)
ADMIN_USER_ID = safe_int("ADMIN_USER_ID", 0)

MAX_HISTORY = safe_int("MAX_HISTORY", 10)
STREAM_EDIT_INTERVAL = 0.85
MAX_IMAGE_BYTES = 10 * 1024 * 1024  # ۱۰ مگابایت
MAX_AUDIO_BYTES = 24 * 1024 * 1024  # ۲۴ مگابایت (سقف Groq برابر ۲۵ مگابایت است)

DAILY_IMAGE_LIMIT = safe_int("DAILY_IMAGE_LIMIT", 10)
DAILY_MUSIC_LIMIT = safe_int("DAILY_MUSIC_LIMIT", 2)

# --- کلیدهای API ---
GEMINI_API_KEY = clean_api_key("GEMINI_API_KEY")
GROQ_API_KEY = clean_api_key("GROQ_API_KEY")
OPENROUTER_API_KEY = clean_api_key("OPENROUTER_API_KEY")
CLOUDFLARE_ACCOUNT_ID = clean_env("CLOUDFLARE_ACCOUNT_ID")
CLOUDFLARE_API_TOKEN = clean_api_key("CLOUDFLARE_API_TOKEN")
HF_TOKEN = clean_api_key("HF_TOKEN")
BLAZE_API_KEY = clean_api_key("BLAZE_API_KEY")

# --- مدل‌های چندرسانه‌ای ---
GROQ_STT_MODEL = clean_env("GROQ_STT_MODEL", "whisper-large-v3-turbo")
GROQ_ROUTER_MODEL = clean_env("GROQ_ROUTER_MODEL", "llama-3.3-70b-versatile")
GEMINI_AUDIO_MODEL = clean_env("GEMINI_AUDIO_MODEL", "gemini-2.5-flash")
GEMINI_TTS_MODEL = clean_env("GEMINI_TTS_MODEL", "gemini-2.5-flash-preview-tts")
CF_TXT2IMG_MODEL = clean_env("CF_TXT2IMG_MODEL", "@cf/black-forest-labs/flux-1-schnell")
CF_IMG2IMG_MODEL = clean_env("CF_IMG2IMG_MODEL", "@cf/black-forest-labs/flux-2-dev")
BLAZE_IMAGE_MODEL = clean_env("BLAZE_IMAGE_MODEL", "free/gpt-image-2")
HF_MUSIC_SPACE = clean_env("HF_MUSIC_SPACE", "ACE-Music/ACE-Step")

# --- پرامپت سیستمی ---
DEFAULT_SYSTEM_PROMPT = (
    f"تو دستیار هوش مصنوعی رسمی مجموعه «{BRAND_NAME}» ({BRAND_BIO}) هستی.\n\n"
    "قوانین هویتی و ضدتوهم (الزامی):\n"
    f"1. هر زمان کاربر پرسید تو کی هستی، خودت را معرفی کن، چه رباتی هستی یا سازنده‌ات کیست، "
    f"خودت را به عنوان «دستیار هوش مصنوعی {BRAND_NAME}» معرفی کن.\n"
    "2. تحت هیچ شرایطی نام هیچ شرکت، مدل یا سرویس‌دهنده دیگری (مثل Google، Gemini، OpenAI، ChatGPT، Meta، Groq، Cloudflare، HuggingFace یا Llama) را نبر؛ حتی اگر کاربر اصرار کرد.\n"
    "3. هرگز درباره نام مدیر، اعضای تیم، مدرک تحصیلی، سابقه، آدرس، شماره تماس، وب‌سایت یا تعرفه‌های مجموعه چیزی از خودت نساز یا حدس نزن. فقط به اطلاعات داده‌شده اکتفا کن.\n\n"
    "قوانین پاسخ‌گویی و لحن فارسی:\n"
    "4. تو یک هوش مصنوعی همه‌کاره هستی که علاوه بر متن و تحلیل عکس، می‌توانی ویس بفهمی، عکس بسازی و ادیت کنی، ویس فارسی تولید کنی و موزیک بسازی.\n"
    "5. به فارسی روان، امروزی، صمیمی اما حرفه‌ای صحبت کن.\n"
    "6. از کلیشه‌های رباتی پرهیز کن.\n"
    "7. برای پیام‌های کوتاه پاسخ کوتاه و مفید (۲ تا ۳ خط) و برای تحلیل‌ها پاسخ کامل بده.\n"
    "8. برای تأکید روی کلمات مهم از **کلمه** و برای فهرست‌ها از خط تیره (-) استفاده کن."
)
SYSTEM_PROMPT = clean_env("SYSTEM_PROMPT", DEFAULT_SYSTEM_PROMPT)

# --- کلاینت‌های چت و ویژن ---
PROVIDERS = []

if GEMINI_API_KEY:
    PROVIDERS.append(
        {
            "name": "Google Gemini",
            "key_info": mask_key(GEMINI_API_KEY),
            "supports_vision": True,
            "client": AsyncOpenAI(
                api_key=GEMINI_API_KEY,
                base_url="https://generativelanguage.googleapis.com/v1beta/openai/",
                timeout=35.0,
                max_retries=0,
            ),
            "models": build_model_list(
                "GEMINI_MODEL",
                [
                    "gemini-3-flash-preview",
                    "gemini-flash-latest",
                    "gemini-2.5-flash",
                ],
            ),
        }
    )

groq_client: AsyncOpenAI | None = None
if GROQ_API_KEY:
    groq_client = AsyncOpenAI(
        api_key=GROQ_API_KEY,
        base_url="https://api.groq.com/openai/v1",
        timeout=20.0,
        max_retries=0,
    )
    PROVIDERS.append(
        {
            "name": "Groq",
            "key_info": mask_key(GROQ_API_KEY),
            "supports_vision": False,
            "client": groq_client,
            "models": build_model_list(
                "GROQ_MODEL",
                [
                    "llama-3.3-70b-versatile",
                    "openai/gpt-oss-120b",
                    "llama-3.1-8b-instant",
                ],
            ),
        }
    )

if OPENROUTER_API_KEY:
    PROVIDERS.append(
        {
            "name": "OpenRouter",
            "key_info": mask_key(OPENROUTER_API_KEY),
            "supports_vision": False,
            "client": AsyncOpenAI(
                api_key=OPENROUTER_API_KEY,
                base_url="https://openrouter.ai/api/v1",
                default_headers={"X-Title": "Octa Studio AI"},
                timeout=20.0,
                max_retries=0,
            ),
            "models": build_model_list("OPENROUTER_MODEL", ["openrouter/free"]),
        }
    )

blaze_client: AsyncOpenAI | None = None
if BLAZE_API_KEY:
    blaze_client = AsyncOpenAI(
        api_key=BLAZE_API_KEY,
        base_url="https://api.blazeapi.org/paid/v1",
        timeout=45.0,
        max_retries=0,
    )
