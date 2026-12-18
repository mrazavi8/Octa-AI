import os
import re
from openai import AsyncOpenAI


def clean_env(name: str, default: str = "") -> str:
    val = os.getenv(name, default).strip()
    if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
        val = val[1:-1].strip()
    return val


def safe_int(name: str, default: int) -> int:
    val = clean_env(name)
    try:
        return int(val) if val else default
    except ValueError:
        return default


def clean_api_key(name: str) -> str:
    val = clean_env(name)
    return val[7:].strip() if val.lower().startswith("bearer ") else val


def clean_api_key_list(multi_env: str, single_env: str = "") -> list[str]:
    """خواندن لیست کلیدهای API جداشده با کاما یا خط جدید (همراه با پشتیبانی از کلید تکی)"""
    keys: list[str] = []
    raw_multi = clean_env(multi_env)
    if raw_multi:
        for item in re.split(r"[\s,]+", raw_multi):
            k = item.strip().strip('"').strip("'")
            if k.lower().startswith("bearer "):
                k = k[7:].strip()
            if k and k not in keys:
                keys.append(k)
    if single_env:
        single = clean_api_key(single_env)
        if single and single not in keys:
            keys.append(single)
    return keys


def mask_key(key: str) -> str:
    if not key:
        return "تعریف نشده"
    return f"{key[:4]}... ({len(key)} کاراکتر)"


def build_model_list(env_var: str, defaults: list[str]) -> list[str]:
    custom = clean_env(env_var)
    models = [custom] if custom else []
    for m in defaults:
        if m not in models:
            models.append(m)
    return models


TELEGRAM_BOT_TOKEN = clean_env("TELEGRAM_BOT_TOKEN")
BRAND_NAME = clean_env("BRAND_NAME", "استودیو اکتا")
BRAND_BIO = clean_env("BRAND_BIO", "تخصصی در زمینه طراحی سایت، برندینگ و طراحی گرافیک")
ADMIN_USER_ID = safe_int("ADMIN_USER_ID", 0)

# ۲۰ پیام در کل = ۱۰ پیام کاربر + ۱۰ پاسخ ربات (۱۰ نوبت کامل گفت‌وگو)
MAX_HISTORY = safe_int("MAX_HISTORY", 20)
STREAM_EDIT_INTERVAL = 0.85
MAX_IMAGE_BYTES = 10 * 1024 * 1024
MAX_AUDIO_BYTES = 24 * 1024 * 1024
DAILY_IMAGE_LIMIT = safe_int("DAILY_IMAGE_LIMIT", 15)
DAILY_MUSIC_LIMIT = safe_int("DAILY_MUSIC_LIMIT", 3)

# --- کلیدهای API ---
TOOKEN_API_KEY = clean_api_key("TOOKEN_API_KEY")
TOOKEN_BASE_URL = clean_env("TOOKEN_BASE_URL", "https://tooken.club/v1")
TOOKEN_IMAGE_MODEL = clean_env("TOOKEN_IMAGE_MODEL", "gpt-image-2.5-sunburst")

GEMINI_API_KEY = clean_api_key("GEMINI_API_KEY")
GROQ_API_KEY = clean_api_key("GROQ_API_KEY")
OPENROUTER_API_KEY = clean_api_key("OPENROUTER_API_KEY")
CLOUDFLARE_ACCOUNT_ID = clean_env("CLOUDFLARE_ACCOUNT_ID")
CLOUDFLARE_API_TOKEN = clean_api_key("CLOUDFLARE_API_TOKEN")
HF_TOKEN = clean_api_key("HF_TOKEN")
BLAZE_API_KEY = clean_api_key("BLAZE_API_KEY")

# --- تنظیمات ElevenLabs TTS (پشتیبانی از چند اکانت چرخشی) ---
ELEVENLABS_API_KEYS = clean_api_key_list("ELEVENLABS_API_KEYS", "ELEVENLABS_API_KEY")
ELEVENLABS_API_KEY = ELEVENLABS_API_KEYS[0] if ELEVENLABS_API_KEYS else ""
ELEVENLABS_MODEL_ID = clean_env("ELEVENLABS_MODEL_ID", "eleven_v4_turbo")
ELEVENLABS_VOICE_FEMALE = clean_env("ELEVENLABS_VOICE_FEMALE", "EXAVITQu4vr4xnSDxMaL")  # Sarah
ELEVENLABS_VOICE_MALE = clean_env("ELEVENLABS_VOICE_MALE", "JBFqnCBsd6RMkjVDRZzb")      # George

# --- مدل‌های چندرسانه‌ای ---
GROQ_STT_MODEL = clean_env("GROQ_STT_MODEL", "whisper-large-v3-turbo")
GROQ_ROUTER_MODEL = clean_env("GROQ_ROUTER_MODEL", "openai/gpt-oss-20b")
GEMINI_AUDIO_MODEL = clean_env("GEMINI_AUDIO_MODEL", "gemini-flash-latest")
GEMINI_TTS_MODEL = clean_env("GEMINI_TTS_MODEL", "gemini-2.5-flash-preview-tts")
CF_TXT2IMG_MODEL = clean_env("CF_TXT2IMG_MODEL", "@cf/black-forest-labs/flux-1-schnell")
CF_IMG2IMG_MODEL = clean_env("CF_IMG2IMG_MODEL", "@cf/black-forest-labs/flux-2-dev")
BLAZE_IMAGE_MODEL = clean_env("BLAZE_IMAGE_MODEL", "free/gpt-image-2")
HF_MUSIC_SPACE = clean_env("HF_MUSIC_SPACE", "ACE-Music/Ace-Step-v1.5")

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
SYSTEM_PROMPT = clean_env("SYSTEM_PROMPT", DEFAULT_SYSTEM_PROMPT)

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

if GEMINI_API_KEY:
    PROVIDERS.append({
        "name": "Google Gemini",
        "key_info": mask_key(GEMINI_API_KEY),
        "supports_vision": True,
        "client": AsyncOpenAI(
            api_key=GEMINI_API_KEY,
            base_url="https://generativelanguage.googleapis.com/v1beta/openai/",
            timeout=35.0,
            max_retries=0,
        ),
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
                "qwen/qwen3.8-27b",
                "openai/gpt-oss-20b",
                "openai/gpt-oss-120b",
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

# END_OF_CONFIG_FILE
