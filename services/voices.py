import hashlib
import json
import logging
import re
import httpx

from config import FISH_VOICE_FEMALE, FISH_VOICE_MALE, clean_env

logger = logging.getLogger(__name__)

UPSTASH_REDIS_REST_URL = clean_env("UPSTASH_REDIS_REST_URL")
UPSTASH_REDIS_REST_TOKEN = clean_env("UPSTASH_REDIS_REST_TOKEN")
CATALOG_REDIS_KEY = "octa:voice_catalog"

_ENV_DEFAULT_GENDER = clean_env("DEFAULT_VOICE_GENDER", "female").lower()
if _ENV_DEFAULT_GENDER not in ("female", "male"):
    _ENV_DEFAULT_GENDER = "female"

_redis_http: httpx.AsyncClient | None = None
_prefs_cache: dict[int, dict] = {}
_sample_cache: dict[str, str] = {}

_catalog: list[dict] = []
_voice_by_key: dict[str, dict] = {}
_global_default_gender: str = _ENV_DEFAULT_GENDER
_catalog_loaded_from_redis: bool = False


def extract_fish_model_id(raw: str) -> str:
    """استخراج خودکار شناسه ۳۲ کاراکتری Fish Audio از متن خام یا لینک کامل سایت"""
    text = (raw or "").strip()
    if not text:
        return ""
    for pattern in (
        r"modelId=([a-fA-F0-9]{32})",
        r"/m/([a-fA-F0-9]{32})",
        r"\b([a-fA-F0-9]{32})\b",
    ):
        m = re.search(pattern, text)
        if m:
            return m.group(1).lower()
    return ""


def _default_sample_text(name: str) -> str:
    return f"سلام! من {name} هستم؛ این نمونه صدای من برای خواندن متن‌های شماست."


def _sanitize_voice_item(item: dict, fallback_idx: int) -> dict | None:
    if not isinstance(item, dict):
        return None
    gender = str(item.get("gender", "female")).strip().lower()
    if gender not in ("female", "male"):
        gender = "female"
    raw_key = str(item.get("key", f"v{fallback_idx}"))
    key = re.sub(r"[^a-zA-Z0-9_-]", "", raw_key)[:12] or f"v{fallback_idx}"
    name = str(item.get("name", f"گوینده {fallback_idx}")).strip() or f"گوینده {fallback_idx}"
    style = str(item.get("style", "")).strip()
    raw_ref = str(item.get("reference_id", "")).strip()
    ref_id = extract_fish_model_id(raw_ref) or raw_ref
    sample_text = str(item.get("sample_text", "")).strip() or _default_sample_text(name)
    return {
        "key": key,
        "name": name,
        "style": style,
        "gender": gender,
        "reference_id": ref_id,
        "default": bool(item.get("default", False)),
        "sample_text": sample_text,
    }


def _ensure_gender_defaults(voices: list[dict]) -> None:
    for g in ("female", "male"):
        group = [v for v in voices if v["gender"] == g]
        if not group:
            continue
        defaults = [v for v in group if v.get("default")]
        if not defaults:
            group[0]["default"] = True
        elif len(defaults) > 1:
            first_key = defaults[0]["key"]
            for v in group:
                v["default"] = v["key"] == first_key


def _set_catalog_memory(voices: list[dict], default_gender: str | None = None) -> None:
    global _catalog, _voice_by_key, _global_default_gender
    cleaned: list[dict] = []
    seen_keys: set[str] = set()
    for idx, item in enumerate(voices, start=1):
        v = _sanitize_voice_item(item, idx)
        if not v:
            continue
        if v["key"] in seen_keys:
            v["key"] = f"{v['gender'][0]}{idx}"
        seen_keys.add(v["key"])
        cleaned.append(v)

    if not cleaned:
        return

    _ensure_gender_defaults(cleaned)
    _catalog = cleaned
    _voice_by_key = {v["key"]: v for v in _catalog}

    if default_gender in ("female", "male"):
        _global_default_gender = default_gender
        if not any(v["gender"] == _global_default_gender for v in _catalog):
        _global_default_gender = _catalog[0]["gender"]

def _build_env_catalog() -> list[dict]:
    """ساخت کاتالوگ اولیه از FISH_VOICES_JSON یا متغیرهای تکی Railway"""
    raw_json = clean_env("FISH_VOICES_JSON")
    if raw_json:
        try:
            parsed = json.loads(raw_json)
            if isinstance(parsed, list) and parsed:
                items = [
                    v
                    for idx, item in enumerate(parsed, start=1)
                    if (v := _sanitize_voice_item(item, idx)) is not None
                ]
                if items:
                    return items
        except Exception as exc:
            logger.warning("خطا در خواندن FISH_VOICES_JSON: %s", exc)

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
            "sample_text": _default_sample_text(female_name),
        },
        {
            "key": "m1",
            "name": male_name,
            "style": male_style,
            "gender": "male",
            "reference_id": FISH_VOICE_MALE,
            "default": True,
            "sample_text": _default_sample_text(male_name),
        },
    ]


# مقداردهی اولیه در حافظه هنگام استارت
_set_catalog_memory(_build_env_catalog(), _ENV_DEFAULT_GENDER)


def get_voice_catalog() -> list[dict]:
    return list(_catalog)


def get_global_default_gender() -> str:
    return _global_default_gender


def gender_emoji(gender: str) -> str:
    return "👩" if gender == "female" else "👨"


def gender_label(gender: str) -> str:
    return "خانم" if gender == "female" else "آقا"


def voice_display_name(voice: dict, include_style: bool = True) -> str:
    if include_style and voice.get("style"):
        return f"{voice['name']} · {voice['style']}"
    return voice["name"]


def get_voice_by_key(key: str) -> dict | None:
    return _voice_by_key.get(key)


def get_voices_by_gender(gender: str) -> list[dict]:
    return [v for v in _catalog if v["gender"] == gender]


def is_multi_voice_mode() -> bool:
    """تا وقتی فقط ۱ خانم و ۱ آقا دارید False است؛ از صدای سوم به بعد خودکار True می‌شود"""
    return len(get_voices_by_gender("female")) > 1 or len(get_voices_by_gender("male")) > 1


def get_gender_default_voice(gender: str) -> dict:
    group = get_voices_by_gender(gender)
    if not group:
        return _catalog[0]
    for v in group:
        if v.get("default"):
            return v
    return group[0]


def _default_prefs() -> dict:
    return {
        "default_gender": _global_default_gender,
        "female_voice": get_gender_default_voice("female")["key"],
        "male_voice": get_gender_default_voice("male")["key"],
    }


def _normalize_prefs(raw: dict | None) -> dict:
    base = _default_prefs()
    if not isinstance(raw, dict):
        return base

    g = str(raw.get("default_gender", base["default_gender"])).lower()
    if g in ("female", "male") and get_voices_by_gender(g):
        base["default_gender"] = g

    fv = str(raw.get("female_voice", ""))
    if fv in _voice_by_key and _voice_by_key[fv]["gender"] == "female":
        base["female_voice"] = fv

    mv = str(raw.get("male_voice", ""))
    if mv in _voice_by_key and _voice_by_key[mv]["gender"] == "male":
        base["male_voice"] = mv

    return base


def get_voice_for_gender(prefs: dict, gender: str) -> dict:
    norm = _normalize_prefs(prefs)
    key = norm["female_voice"] if gender == "female" else norm["male_voice"]
    return _voice_by_key.get(key) or get_gender_default_voice(gender)


def get_active_voice(prefs: dict) -> dict:
    norm = _normalize_prefs(prefs)
    return get_voice_for_gender(norm, norm["default_gender"])


def get_opposite_gender_voice(prefs: dict, current_gender: str) -> dict | None:
    other = "male" if current_gender == "female" else "female"
    if not get_voices_by_gender(other):
        return None
    return get_voice_for_gender(prefs, other)


# --- ارتباط با Upstash Redis ---
def _get_redis_http() -> httpx.AsyncClient:
    global _redis_http
    if _redis_http is None or _redis_http.is_closed:
        _redis_http = httpx.AsyncClient(timeout=httpx.Timeout(8.0, connect=4.0))
    return _redis_http


async def _redis_cmd(*args: str) -> tuple[bool, object]:
    if not UPSTASH_REDIS_REST_URL or not UPSTASH_REDIS_REST_TOKEN:
        return False, None
    try:
        resp = await _get_redis_http().post(
            UPSTASH_REDIS_REST_URL,
            headers={"Authorization": f"Bearer {UPSTASH_REDIS_REST_TOKEN}"},
            json=list(args),
        )
        if resp.status_code == 200:
            return True, resp.json().get("result")
        logger.warning("Voice Redis HTTP %d (%s): %s", resp.status_code, args[0], resp.text[:120])
    except Exception as exc:
        logger.warning("Voice Redis error (%s): %s", args[0], exc)
    return False, None


async def ensure_voices_loaded() -> None:
    """بارگذاری کاتالوگ گوینده‌ها از Upstash Redis (فقط یک‌بار پس از استارت)"""
    global _catalog_loaded_from_redis
    if _catalog_loaded_from_redis:
        return
    if not UPSTASH_REDIS_REST_URL or not UPSTASH_REDIS_REST_TOKEN:
        _catalog_loaded_from_redis = True
        return

    ok, raw = await _redis_cmd("GET", CATALOG_REDIS_KEY)
    if not ok:
        return
    _catalog_loaded_from_redis = True
    if isinstance(raw, str) and raw.strip():
        try:
            data = json.loads(raw)
            if isinstance(data, dict) and isinstance(data.get("voices"), list) and data["voices"]:
                _set_catalog_memory(data["voices"], data.get("default_gender"))
                logger.info("کاتالوگ گوینده‌ها از Redis بارگذاری شد (%d گوینده).", len(_catalog))
        except Exception as exc:
            logger.warning("خطا در پردازش کاتالوگ Redis: %s", exc)


async def _persist_catalog() -> bool:
    payload = {
        "voices": _catalog,
        "default_gender": _global_default_gender,
    }
    ok, _ = await _redis_cmd("SET", CATALOG_REDIS_KEY, json.dumps(payload, ensure_ascii=False))
    return ok


# --- عملیات مدیریتی کاتالوگ (برای پنل /admin) ---
def _generate_next_key(gender: str) -> str:
    prefix = "f" if gender == "female" else "m"
    idx = 1
    while f"{prefix}{idx}" in _voice_by_key:
        idx += 1
    return f"{prefix}{idx}"


async def add_voice_to_catalog(
    name: str,
    gender: str,
    reference_id: str,
    style: str = "",
    sample_text: str = "",
) -> tuple[dict, bool]:
    await ensure_voices_loaded()
    g = "male" if gender == "male" else "female"
    clean_name = name.strip()
    clean_style = style.strip()
    clean_ref = extract_fish_model_id(reference_id) or reference_id.strip()
    clean_sample = sample_text.strip() or _default_sample_text(clean_name)

    is_first_of_gender = len(get_voices_by_gender(g)) == 0
    new_voice = {
        "key": _generate_next_key(g),
        "name": clean_name,
        "style": clean_style,
        "gender": g,
        "reference_id": clean_ref,
        "default": is_first_of_gender,
        "sample_text": clean_sample,
    }
    updated = list(_catalog) + [new_voice]
    _set_catalog_memory(updated, _global_default_gender)
    saved = await _persist_catalog()
    return _voice_by_key[new_voice["key"]], saved


async def update_voice_in_catalog(key: str, **fields) -> tuple[dict | None, bool]:
    await ensure_voices_loaded()
    if key not in _voice_by_key:
        return None, False

    updated: list[dict] = []
    for v in _catalog:
        item = dict(v)
        if item["key"] == key:
            if "name" in fields and str(fields["name"]).strip():
                old_name = item["name"]
                new_name = str(fields["name"]).strip()
                item["name"] = new_name
                if item.get("sample_text") == _default_sample_text(old_name):
                    item["sample_text"] = _default_sample_text(new_name)
            if "style" in fields:
                item["style"] = str(fields["style"] or "").strip()
            if "sample_text" in fields:
                st = str(fields["sample_text"] or "").strip()
                item["sample_text"] = st or _default_sample_text(item["name"])
            if "reference_id" in fields and str(fields["reference_id"]).strip():
                raw_ref = str(fields["reference_id"]).strip()
                item["reference_id"] = extract_fish_model_id(raw_ref) or raw_ref
            if "gender" in fields and fields["gender"] in ("female", "male"):
                item["gender"] = fields["gender"]
                item["default"] = False
        updated.append(item)

    _set_catalog_memory(updated, _global_default_gender)
    saved = await _persist_catalog()
    return _voice_by_key.get(key), saved


async def set_gender_default_in_catalog(key: str) -> tuple[dict | None, bool]:
    await ensure_voices_loaded()
    target = _voice_by_key.get(key)
    if not target:
        return None, False

    target_gender = target["gender"]
    updated: list[dict] = []
    for v in _catalog:
        item = dict(v)
        if item["gender"] == target_gender:
            item["default"] = item["key"] == key
        updated.append(item)

    _set_catalog_memory(updated, _global_default_gender)
    saved = await _persist_catalog()
    return _voice_by_key.get(key), saved


async def set_global_default_gender(gender: str) -> tuple[str, bool]:
    await ensure_voices_loaded()
    if gender in ("female", "male") and get_voices_by_gender(gender):
        _set_catalog_memory(_catalog, gender)
    saved = await _persist_catalog()
    return _global_default_gender, saved


async def delete_voice_from_catalog(key: str) -> tuple[bool, str]:
    await ensure_voices_loaded()
    if key not in _voice_by_key:
        return False, "گوینده مورد نظر یافت نشد."
    if len(_catalog) <= 1:
        return False, "حداقل یک گوینده باید در ربات باقی بماند؛ امکان حذف آخرین گوینده وجود ندارد."

    deleted_name = _voice_by_key[key]["name"]
    updated = [dict(v) for v in _catalog if v["key"] != key]
    _set_catalog_memory(updated, _global_default_gender)
    saved = await _persist_catalog()
    suffix = "" if saved else " (هشدار: ذخیره در Redis انجام نشد)"
    return True, f"گوینده «{deleted_name}» با موفقیت حذف شد.{suffix}"


# --- تنظیمات صوتی هر کاربر در Redis ---
async def get_user_voice_prefs(user_id: int) -> dict:
    await ensure_voices_loaded()
    if user_id in _prefs_cache:
        return _normalize_prefs(_prefs_cache[user_id])

    _, raw = await _redis_cmd("GET", f"octa:vprefs:{user_id}")
    prefs = _default_prefs()
    if isinstance(raw, str) and raw.strip():
        try:
            prefs = _normalize_prefs(json.loads(raw))
        except Exception:
            pass
    _prefs_cache[user_id] = prefs
    return dict(prefs)


async def save_user_voice_prefs(user_id: int, prefs: dict) -> dict:
    await ensure_voices_loaded()
    norm = _normalize_prefs(prefs)
    _prefs_cache[user_id] = norm
    await _redis_cmd("SET", f"octa:vprefs:{user_id}", json.dumps(norm, ensure_ascii=False))
    return dict(norm)


async def set_user_default_voice(user_id: int, voice_key: str) -> tuple[dict, dict]:
    """ثبت گوینده در جایگاه جنسیت خودش + تنظیم آن جنسیت به‌عنوان پیش‌فرض فعال"""
    await ensure_voices_loaded()
    voice = get_voice_by_key(voice_key) or _catalog[0]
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
    await ensure_voices_loaded()
    prefs = await get_user_voice_prefs(user_id)
    if gender in ("female", "male") and get_voices_by_gender(gender):
        prefs["default_gender"] = gender
    saved = await save_user_voice_prefs(user_id, prefs)
    return saved, get_active_voice(saved)


# --- کش نمونه صداها (حساس به تغییر آیدی و تغییر متن نمونه) ---
def _sample_cache_key(voice: dict) -> str:
    ref = (voice.get("reference_id") or "").strip()
    txt_hash = hashlib.md5(voice.get("sample_text", "").encode("utf-8")).hexdigest()[:8]
    return f"octa:vsample:{ref or voice['key']}:{txt_hash}"


async def get_sample_file_id(voice: dict) -> str | None:
    ckey = _sample_cache_key(voice)
    if ckey in _sample_cache:
        return _sample_cache[ckey]
    _, res = await _redis_cmd("GET", ckey)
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
    active = get_active_voice(prefs)
    norm_text = (user_text or "").replace("ي", "ی").replace("ك", "ک").strip()

    for v in _catalog:
        vname = re.escape(v["name"])
        if re.search(rf"(?:با\s+صدای|صدای|گوینده)\s+{vname}\b", norm_text, re.IGNORECASE):
            return v, (v["key"] != active["key"])
        if v.get("style"):
            vstyle = re.escape(v["style"])
            if re.search(rf"(?:با\s+(?:لحن|صدای|سبک))\s+{vstyle}\b", norm_text, re.IGNORECASE):
                return v, (v["key"] != active["key"])

    if _MALE_HINT_RE.search(norm_text) and get_voices_by_gender("male"):
        chosen = get_voice_for_gender(prefs, "male")
        return chosen, (chosen["key"] != active["key"])
    if _FEMALE_HINT_RE.search(norm_text) and get_voices_by_gender("female"):
        chosen = get_voice_for_gender(prefs, "female")
        return chosen, (chosen["key"] != active["key"])

    return active, False

# END_OF_VOICES_FILE
