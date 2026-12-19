import json
import logging
import os
import re
import httpx

from config import FISH_VOICE_FEMALE, FISH_VOICE_MALE, clean_env

logger = logging.getLogger(__name__)

UPSTASH_REDIS_REST_URL = clean_env("UPSTASH_REDIS_REST_URL")
UPSTASH_REDIS_REST_TOKEN = clean_env("UPSTASH_REDIS_REST_TOKEN")
DEFAULT_VOICE_GENDER = clean_env("DEFAULT_VOICE_GENDER", "female").lower()
if DEFAULT_VOICE_GENDER not in ("female", "male"):
    DEFAULT_VOICE_GENDER = "female"

_redis_http: httpx.AsyncClient | None = None
_prefs_cache: dict[int, dict] = {}
_sample_cache: dict[str, str] = {}


def _build_voice_catalog() -> list[dict]:
    """ساخت کاتالوگ گوینده‌ها از FISH_VOICES_JSON (چندصدایی) یا متغیرهای تکی فعلی"""
    raw_json = clean_env("FISH_VOICES_JSON")
    if raw_json:
        try:
            parsed = json.loads(raw_json)
            if isinstance(parsed, list) and parsed:
                catalog: list[dict] = []
                for idx, item in enumerate(parsed, start=1):
                    if not isinstance(item, dict):
                        continue
                    gender = str(item.get("gender", "female")).strip().lower()
                    if gender not in ("female", "male"):
                        gender = "female"
                    key = re.sub(r"[^a-zA-Z0-9_-]", "", str(item.get("key", f"v{idx}")))[:12] or f"v{idx}"
                    name = str(item.get("name", f"گوینده {idx}")).strip()
                    style = str(item.get("style", "")).strip()
                    ref_id = str(item.get("reference_id", "")).strip()
                    sample_text = str(
                        item.get(
                            "sample_text",
                            f"سلام! من {name} هستم؛ این نمونه صدای من برای خواندن پاسخ‌های شماست.",
                        )
                    ).strip()
                    catalog.append({
                        "key": key,
                        "name": name,
                        "style": style,
                        "gender": gender,
                        "reference_id": ref_id,
                        "default": bool(item.get("default", False)),
                        "sample_text": sample_text,
                    })
                if catalog:
                    return catalog
        except Exception as exc:
            logger.warning("خطا در خواندن FISH_VOICES_JSON (استفاده از حالت ۲ صدایی): %s", exc)

    female_name = clean_env("FISH_VOICE_FEMALE_NAME", "سارا")
    female_style = clean_env("FISH_VOICE_FEMALE_STYLE", "صمیمی")
    male_name = clean_env("FISH_VOICE_MALE_NAME", "آرش")
    male_style = clean_env("FISH_VOICE_MALE_STYLE", "پادکستی")

    return [
        {
            "key": "f1",
            "name": female_name,
            "style": female_style,
            "gender": "female",
            "reference_id": FISH_VOICE_FEMALE,
            "default": True,
            "sample_text": f"سلام! من {female_name} هستم؛ این نمونه صدای من برای خواندن متن‌های شماست.",
        },
        {
            "key": "m1",
            "name": male_name,
            "style": male_style,
            "gender": "male",
            "reference_id": FISH_VOICE_MALE,
            "default": True,
            "sample_text": f"سلام! من {male_name} هستم؛ این نمونه صدای من برای خواندن متن‌های شماست.",
        },
    ]


VOICE_CATALOG: list[dict] = _build_voice_catalog()
_VOICE_BY_KEY: dict[str, dict] = {v["key"]: v for v in VOICE_CATALOG}


def gender_emoji(gender: str) -> str:
    return "👩" if gender == "female" else "👨"


def gender_label(gender: str) -> str:
    return "خانم" if gender == "female" else "آقا"


def voice_display_name(voice: dict, include_style: bool = True) -> str:
    if include_style and voice.get("style"):
        return f"{voice['name']} · {voice['style']}"
    return voice["name"]


def get_voice_by_key(key: str) -> dict | None:
    return _VOICE_BY_KEY.get(key)


def get_voices_by_gender(gender: str) -> list[dict]:
    return [v for v in VOICE_CATALOG if v["gender"] == gender]


def is_multi_voice_mode() -> bool:
    """تا وقتی فقط ۱ خانم و ۱ آقا دارید False است؛ از صدای سوم به بعد خودکار True می‌شود"""
    return len(get_voices_by_gender("female")) > 1 or len(get_voices_by_gender("male")) > 1


def get_gender_default_voice(gender: str) -> dict:
    group = get_voices_by_gender(gender)
    if not group:
        return VOICE_CATALOG[0]
    for v in group:
        if v.get("default"):
            return v
    return group[0]


def _default_prefs() -> dict:
    return {
        "default_gender": DEFAULT_VOICE_GENDER,
        "female_voice": get_gender_default_voice("female")["key"],
        "male_voice": get_gender_default_voice("male")["key"],
        "tip_seen": False,
    }


def _normalize_prefs(raw: dict | None) -> dict:
    base = _default_prefs()
    if not isinstance(raw, dict):
        return base

    g = str(raw.get("default_gender", base["default_gender"])).lower()
    if g in ("female", "male") and get_voices_by_gender(g):
        base["default_gender"] = g

    fv = str(raw.get("female_voice", ""))
    if fv in _VOICE_BY_KEY and _VOICE_BY_KEY[fv]["gender"] == "female":
        base["female_voice"] = fv

    mv = str(raw.get("male_voice", ""))
    if mv in _VOICE_BY_KEY and _VOICE_BY_KEY[mv]["gender"] == "male":
        base["male_voice"] = mv

    base["tip_seen"] = bool(raw.get("tip_seen", False))
    return base


def get_voice_for_gender(prefs: dict, gender: str) -> dict:
    norm = _normalize_prefs(prefs)
    key = norm["female_voice"] if gender == "female" else norm["male_voice"]
    return _VOICE_BY_KEY.get(key) or get_gender_default_voice(gender)


def get_active_voice(prefs: dict) -> dict:
    norm = _normalize_prefs(prefs)
    return get_voice_for_gender(norm, norm["default_gender"])


def get_opposite_gender_voice(prefs: dict, current_gender: str) -> dict | None:
    other = "male" if current_gender == "female" else "female"
    if not get_voices_by_gender(other):
        return None
    return get_voice_for_gender(prefs, other)


# --- ارتباط سبک با Upstash Redis ---
def _get_redis_http() -> httpx.AsyncClient:
    global _redis_http
    if _redis_http is None or _redis_http.is_closed:
        _redis_http = httpx.AsyncClient(timeout=httpx.Timeout(8.0, connect=4.0))
    return _redis_http


async def _redis_cmd(*args: str):
    if not UPSTASH_REDIS_REST_URL or not UPSTASH_REDIS_REST_TOKEN:
        return None
    try:
        resp = await _get_redis_http().post(
            UPSTASH_REDIS_REST_URL,
            headers={"Authorization": f"Bearer {UPSTASH_REDIS_REST_TOKEN}"},
            json=list(args),
        )
        if resp.status_code == 200:
            return resp.json().get("result")
    except Exception as exc:
        logger.warning("Voice Redis error (%s): %s", args[0], exc)
    return None


async def get_user_voice_prefs(user_id: int) -> dict:
    if user_id in _prefs_cache:
        return dict(_prefs_cache[user_id])

    raw = await _redis_cmd("GET", f"octa:vprefs:{user_id}")
    prefs = _default_prefs()
    if isinstance(raw, str) and raw.strip():
        try:
            prefs = _normalize_prefs(json.loads(raw))
        except Exception:
            pass
    _prefs_cache[user_id] = prefs
    return dict(prefs)


async def save_user_voice_prefs(user_id: int, prefs: dict) -> dict:
    norm = _normalize_prefs(prefs)
    _prefs_cache[user_id] = norm
    await _redis_cmd("SET", f"octa:vprefs:{user_id}", json.dumps(norm, ensure_ascii=False))
    return dict(norm)


async def set_user_default_voice(user_id: int, voice_key: str) -> tuple[dict, dict]:
    """ثبت گوینده در جایگاه جنسیت خودش + تنظیم آن جنسیت به‌عنوان پیش‌فرض فعال"""
    voice = get_voice_by_key(voice_key) or VOICE_CATALOG[0]
    prefs = await get_user_voice_prefs(user_id)
    prefs["default_gender"] = voice["gender"]
    if voice["gender"] == "female":
        prefs["female_voice"] = voice["key"]
    else:
        prefs["male_voice"] = voice["key"]
    saved = await save_user_voice_prefs(user_id, prefs)
    return saved, voice


async def set_user_default_gender(user_id: int, gender: str) -> tuple[dict, dict]:
    """تغییر جنسیت پیش‌فرض بدون پاک کردن گوینده انتخابیِ جنسیت مقابل"""
    prefs = await get_user_voice_prefs(user_id)
    if gender in ("female", "male") and get_voices_by_gender(gender):
        prefs["default_gender"] = gender
    saved = await save_user_voice_prefs(user_id, prefs)
    return saved, get_active_voice(saved)


async def mark_voice_tip_seen(user_id: int) -> None:
    prefs = await get_user_voice_prefs(user_id)
    if not prefs.get("tip_seen"):
        prefs["tip_seen"] = True
        await save_user_voice_prefs(user_id, prefs)


def _sample_cache_key(voice: dict) -> str:
    # اتصال کلید کش به reference_id تا با تغییر آیدی صدا در Railway، نمونه قدیمی خودکار باطل شود
    ref = (voice.get("reference_id") or "").strip()
    return f"octa:vsample:{ref or voice['key']}"


async def get_sample_file_id(voice: dict) -> str | None:
    ckey = _sample_cache_key(voice)
    if ckey in _sample_cache:
        return _sample_cache[ckey]
    res = await _redis_cmd("GET", ckey)
    if isinstance(res, str) and res.strip():
        _sample_cache[ckey] = res.strip()
        return _sample_cache[ckey]
    return None


async def save_sample_file_id(voice: dict, file_id: str) -> None:
    if not file_id:
        return
    ckey = _sample_cache_key(voice)
    _sample_cache[ckey] = file_id
    await _redis_cmd("SET", ckey, file_id)


# --- اولویت‌بندی ۳ مرحله‌ای برای پیام‌های متنی ---
_MALE_HINT_RE = re.compile(
    r"(?:با\s+صدای|صدای|گوینده)\s*(?:مرد(?:انه|ونه)?|آقا|پسر(?:انه|ونه)?)"
    r"|\b(?:مردانه|مردونه|male|man\s+voice)\b",
    re.IGNORECASE,
)
_FEMALE_HINT_RE = re.compile(
    r"(?:با\s+صدای|صدای|گوینده)\s*(?:زن(?:انه|ونه)?|خانم|دختر(?:انه|ونه)?)"
    r"|\b(?:زنانه|زنونه|female|woman\s+voice)\b",
    re.IGNORECASE,
)


def resolve_voice_for_text(user_text: str, prefs: dict) -> tuple[dict, bool]:
    """
    اولویت ۱: اشاره صریح به نام/سبک گوینده یا جنسیت در متن پیام (فقط برای همین ویس)
    اولویت ۲: صدای پیش‌فرض ذخیره‌شده کاربر در Redis
    اولویت ۳: پیش‌فرض کلی ربات
    خروجی: (پروفایل گوینده، آیا انتخاب موقت و متفاوت با پیش‌فرض بوده؟)
    """
    active = get_active_voice(prefs)
    norm_text = (user_text or "").replace("ي", "ی").replace("ك", "ک").strip()

    # ۱-الف: اشاره صریح به نام یا سبک یک گوینده مشخص (مثلاً «با صدای مریم» یا «با لحن رسمی»)
    for v in VOICE_CATALOG:
        vname = re.escape(v["name"])
        if re.search(rf"(?:با\s+صدای|صدای|گوینده)\s+{vname}\b", norm_text, re.IGNORECASE):
            return v, (v["key"] != active["key"])
        if v.get("style"):
            vstyle = re.escape(v["style"])
            if re.search(rf"(?:با\s+(?:لحن|صدای|سبک))\s+{vstyle}\b", norm_text, re.IGNORECASE):
                return v, (v["key"] != active["key"])

    # ۱-ب: اشاره صریح به جنسیت (استفاده از گوینده انتخابیِ همان جنسیت، بدون رندوم)
    if _MALE_HINT_RE.search(norm_text):
        chosen = get_voice_for_gender(prefs, "male")
        return chosen, (chosen["key"] != active["key"])
    if _FEMALE_HINT_RE.search(norm_text):
        chosen = get_voice_for_gender(prefs, "female")
        return chosen, (chosen["key"] != active["key"])

    # ۲ و ۳: پیش‌فرض کاربر یا پیش‌فرض کلی ربات
    return active, False
