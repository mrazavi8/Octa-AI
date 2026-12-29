from config import BRAND_NAME, clean_env

VIDEO_GEN_PROVIDER = clean_env("VIDEO_GEN_PROVIDER", "")
VIDEO_GEN_API_KEY = clean_env("VIDEO_GEN_API_KEY", "")


def is_video_gen_configured() -> bool:
    return bool(VIDEO_GEN_PROVIDER and VIDEO_GEN_API_KEY)


def get_video_gen_status() -> str:
    if is_video_gen_configured():
        return f"✅ فعال ({VIDEO_GEN_PROVIDER})"
    return "⏳ به‌زودی (قابل مخفی‌سازی از /admin ← مدیریت منوی شیشه‌ای)"


def build_video_coming_soon_card(is_admin: bool = False) -> str:
    base = (
        f"🎬 <b>تولید ویدیو با هوش مصنوعی — به‌زودی!</b>\n\n"
        f"تیم <b>{BRAND_NAME}</b> در حال آماده‌سازی سرویس ساخت ویدیو از متن و عکس است.\n"
        "تا زمان فعال‌سازی، می‌تونی از بخش <b>🖼 تصویر</b> یا <b>🎧 صدا</b> استفاده کنی، "
        "یا لینک ریلز/تیک‌تاک/یوتیوب بفرستی تا برات دانلود کنم."
    )
    if is_admin:
        base += (
            "\n\n<i>🛡 نکته مدیریت: می‌تونی این دکمه را هر زمان از مسیر "
            "/admin ← 🧩 مدیریت منوی شیشه‌ای مخفی یا دوباره منتشر کنی.</i>"
        )
    return base


async def generate_video(prompt: str, image_bytes: bytes | None = None) -> tuple[bytes, str, str]:
    raise NotImplementedError("سرویس تولید ویدیو هنوز متصل نشده است.")
