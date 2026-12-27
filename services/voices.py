import asyncio
import hashlib
import json
import logging
import re
import time
from collections import OrderedDict

import httpx

from config import FISH_VOICE_FEMALE, FISH_VOICE_MALE, clean_env

logger = logging.getLogger(__name__)

UPSTASH_REDIS_REST_URL = clean_env("UPSTASH_REDIS_REST_URL").rstrip("/")
UPSTASH_REDIS_REST_TOKEN = clean_env("UPSTASH_REDIS_REST_TOKEN")
CATALOG_REDIS_KEY = "octa:voice_catalog"
LEGACY_STATS_REDIS_KEY = "octa:voice_stats"
STATS_HASH_REDIS_KEY = "octa:voice_stats_h"
NEW_VOICE_WINDOW_SECONDS = 7 * 86400  # ۷ روز نمایش خودکار نشان 🆕 برای صداهای جدید

MAX_PREFS_CACHE = 3000
MAX_SAMPLE_CACHE = 1000

_ENV_DEFAULT_GENDER = clean_env("DEFAULT_VOICE_GENDER", "female").lower()
if _ENV_DEFAULT_GENDER not in ("female", "male"):
    _ENV_DEFAULT_GENDER = "female"

_redis_http: httpx.AsyncClient | None = None
_redis_loop_id: int | None = None
_load_lock: asyncio.Lock | None = None
_load_lock_loop_id: int | None = None
_prefs_cache: OrderedDict[int, dict] = OrderedDict()
_sample_cache: OrderedDict[str, str] = OrderedDict()

_catalog: list[dict] = []
_voice_by_key: dict[str, dict] = {}
_usage_stats: dict[str, int] = {}
_global_default_gender: str = _ENV_DEFAULT_GENDER
_page_size: int = 5
_catalog_loaded_from_redis: bool = False
_stats_loaded_from_redis: bool = False


def _is_redis_configured() -> bool:
    return bool(UPSTASH_REDIS_REST_URL and UPSTASH_REDIS_REST_TOKEN)


def _get_load_lock() -> asyncio.Lock:
    global _load_lock, _load_lock_loop_id
    loop_id = id(asyncio.get_running_loop())
    if _load_lock is None or _load_lock_loop_id != loop_id:
        _load_lock = asyncio.Lock()
        _load_lock_loop_id = loop_id
    return _load_lock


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

    try:
        created_at = float(item.get("created_at") or 0)
    except (TypeError, ValueError):
        created_at = 0.0

    force_new = item.get("force_new")
    if force_new is not True and force_new is not False:
        force_new = None

    return {
        "key": key,
        "name": name,
        "style": style,
        "gender": gender,
        "reference_id": ref_id,
        "default": bool(item.get("default", False)),
        "sample_text": sample_text,
        "hidden": bool(item.get("hidden", False)),
        "created_at": created_at,
        "force_new": force_new,
    }


def _ensure_gender_defaults(voices: list[dict]) -> None:
    for g in ("female", "male"):
        group = [v for v in voices if v["gender"] == g]
        if not group:
            continue
        visible = [v for v in group if not v.get("hidden")]
        pool = visible or group
        defaults = [v for v in pool if v.get("default")]
        if not defaults:
            for v in group:
                v["default"] = False
            pool[0]["default"] = True
        else:
            first_key = defaults[0]["key"]
            for v in group:
                v["default"] = v["key"] == first_key


def _set_catalog_memory(
    voices: list[dict],
    default_gender: str | None = None,
    page_size: int | None = None,
) -> None:
    global _catalog, _voice_by_key, _global_default_gender, _page_size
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

    if all(v.get("hidden") for v in cleaned):
        cleaned[0]["hidden"] = False

    _ensure_gender_defaults(cleaned)
    _catalog = cleaned
    _voice_by_key = {v["key"]: v for v in _catalog}

    if default_gender in ("female", "male"):
        _global_default_gender = default_gender
    if not any(v["gender"] == _global_default_gender and not v.get("hidden") for v in _catalog):
        vis = [v for v in _catalog if not v.get("hidden")]
        _global_default_gender = (vis[0] if vis else _catalog[0])["gender"]

    if page_size is not None:
        try:
            ps = int(page_size)
            if ps in (5, 6, 7):
                _page_size = ps
        except (TypeError, ValueError):
            pass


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
            "hidden": False,
            "created_at": 0.0,
            "force_new": None,
        },
        {
            "key": "m1",
            "name": male_name,
            "style": male_style,
            "gender": "male",
            "reference_id": FISH_VOICE_MALE,
            "default": True,
            "sample_text": _default_sample_text(male_name),
            "hidden": False,
            "created_at": 0.0,
            "force_new": None,
        },
    ]


# مقداردهی اولیه در حافظه هنگام استارت
_set_catalog_memory(_build_env_catalog(), _ENV_DEFAULT_GENDER, 5)


# ==============================================================================
# توابع خواندن کاتالوگ، نشان‌ها، ترتیب هوشمند ۳ لایه و صفحه‌بندی هوشمند
# ==============================================================================
def get_voice_catalog() -> list[dict]:
    return list(_catalog)


def get_visible_catalog() -> list[dict]:
    return [v for v in _catalog if not v.get("hidden")]


def get_global_default_gender() -> str:
    return _global_default_gender


def get_voice_page_size() -> int:
    return _page_size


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
    """تمام صداهای یک جنسیت به ترتیب دستی مدیر (شامل مخفی‌ها، مخصوص /admin)"""
    return [v for v in _catalog if v["gender"] == gender]


def get_visible_voices_by_gender(gender: str) -> list[dict]:
    """فقط صداهای منتشرشده (غیرمخفی) یک جنسیت به ترتیب دستی مدیر"""
    return [v for v in _catalog if v["gender"] == gender and not v.get("hidden")]


def is_multi_voice_mode() -> bool:
    """تا وقتی فقط ۱ خانم و ۱ آقا قابل مشاهده دارید False است؛ از صدای سوم به بعد خودکار True می‌شود"""
    return (
        len(get_visible_voices_by_gender("female")) > 1
        or len(get_visible_voices_by_gender("male")) > 1
    )


def get_voice_usage_count(key: str) -> int:
    return int(_usage_stats.get(key, 0))


def is_voice_new(voice: dict) -> bool:
    force = voice.get("force_new")
    if force is True:
        return True
    if force is False:
        return False
    created = float(voice.get("created_at") or 0)
    return created > 0 and (time.time() - created) <= NEW_VOICE_WINDOW_SECONDS


def get_top_popular_keys(gender: str, limit: int = 2) -> list[str]:
    """حداکثر ۲ صدای محبوب‌ترِ یک جنسیت (فقط صداهایی که حداقل ۱ بار استفاده شده‌اند)"""
    visible = get_visible_voices_by_gender(gender)
    scored = [
        (int(_usage_stats.get(v["key"], 0)), idx, v["key"])
        for idx, v in enumerate(visible)
        if int(_usage_stats.get(v["key"], 0)) > 0
    ]
    scored.sort(key=lambda x: (-x[0], x[1]))
    return [k for _, _, k in scored[:limit]]


def get_ordered_visible_voices(gender: str) -> list[dict]:
    """
    ترتیب نمایش هوشمند برای کاربران:
    ۱. اول ۲ صدای محبوب‌تر آن جنسیت (🔥)
    ۲. سپس صداهای جدید اضافه‌شده (🆕) به ترتیب جدیدترین
    ۳. سپس باقی صداها دقیقاً مطابق ترتیب دستی مدیر در /admin
    """
    visible = get_visible_voices_by_gender(gender)
    if not visible:
        return []

    pop_keys = get_top_popular_keys(gender, limit=2)
    pop_set = set(pop_keys)

    tier1 = [_voice_by_key[k] for k in pop_keys if k in _voice_by_key]
    tier2 = [v for v in visible if v["key"] not in pop_set and is_voice_new(v)]
    tier2.sort(key=lambda v: float(v.get("created_at") or 0), reverse=True)
    tier2_set = {v["key"] for v in tier2}
    tier3 = [v for v in visible if v["key"] not in pop_set and v["key"] not in tier2_set]
    return tier1 + tier2 + tier3


def get_voice_badges(voice: dict, pop_keys: set[str] | list[str] | None = None) -> str:
    """نشان‌های نمایشی کنار نام گوینده برای کاربران (🔥 محبوب و 🆕 جدید)"""
    if pop_keys is None:
        pop_keys = get_top_popular_keys(voice["gender"], limit=2)
    is_pop = voice["key"] in pop_keys
    is_new = is_voice_new(voice)
    if is_pop and is_new:
        return "🔥🆕 "
    if is_pop:
        return "🔥 "
    if is_new:
        return "🆕 "
    return ""


def paginate_voices(items: list[dict], page_size: int | None = None) -> list[list[dict]]:
    """
    صفحه‌بندی هوشمند با قانون «جذب صفحه تک‌تایی»:
    اگر تعداد کل از page_size + 1 بیشتر نباشد، همه در ۱ صفحه می‌آیند؛
    و اگر صفحه آخر فقط ۱ صدا داشته باشد، در صفحه ماقبل آخر ادغام می‌شود.
    """
    ps = max(3, min(10, int(page_size or _page_size)))
    if not items:
        return [[]]
    if len(items) <= ps + 1:
        return [list(items)]
    pages = [list(items[i : i + ps]) for i in range(0, len(items), ps)]
    if len(pages) >= 2 and len(pages[-1]) == 1:
        pages[-2].extend(pages[-1])
        pages.pop()
    return pages


def find_voice_page_index(pages: list[list[dict]], voice_key: str) -> int:
    """پیدا کردن شماره صفحه‌ای که گوینده فعلی کاربر در آن قرار دارد"""
    for idx, page_items in enumerate(pages):
        if any(v["key"] == voice_key for v in page_items):
            return idx
    return 0


def get_gender_default_voice(gender: str) -> dict:
    group = get_visible_voices_by_gender(gender) or get_visible_catalog() or _catalog
    for v in group:
        if v.get("default"):
            return v
    return group[0]


def _default_prefs() -> dict:
    return {
        "default_gender": _global_default_gender,
        "female_voice": get_gender_default_voice("female")["key"],
        "male_voice": get_gender_default_voice("male")["key"],
        "recent_voices": [],
    }


def _normalize_prefs(raw: dict | None) -> dict:
    base = _default_prefs()
    if not isinstance(raw, dict):
        return base

    g = str(raw.get("default_gender", base["default_gender"])).lower()
    if g in ("female", "male") and get_visible_voices_by_gender(g):
        base["default_gender"] = g

    fv = str(raw.get("female_voice", ""))
    if fv in _voice_by_key and _voice_by_key[fv]["gender"] == "female" and not _voice_by_key[fv].get("hidden"):
        base["female_voice"] = fv

    mv = str(raw.get("male_voice", ""))
    if mv in _voice_by_key and _voice_by_key[mv]["gender"] == "male" and not _voice_by_key[mv].get("hidden"):
        base["male_voice"] = mv

    rec_raw = raw.get("recent_voices")
    if isinstance(rec_raw, list):
        clean_rec: list[str] = []
        for k in rec_raw:
            ks = str(k)
            if ks in _voice_by_key and not _voice_by_key[ks].get("hidden") and ks not in clean_rec:
                clean_rec.append(ks)
            if len(clean_rec) >= 3:
                break
        base["recent_voices"] = clean_rec

    return base


def get_voice_for_gender(prefs: dict, gender: str) -> dict:
    norm = _normalize_prefs(prefs)
    key = norm["female_voice"] if gender == "female" else norm["male_voice"]
    v = _voice_by_key.get(key)
    if v and not v.get("hidden"):
        return v
    return get_gender_default_voice(gender)


def get_active_voice(prefs: dict) -> dict:
    norm = _normalize_prefs(prefs)
    return get_voice_for_gender(norm, norm["default_gender"])


def get_opposite_gender_voice(prefs: dict, current_gender: str) -> dict | None:
    other = "male" if current_gender == "female" else "female"
    if not get_visible_voices_by_gender(other):
        return None
    return get_voice_for_gender(prefs, other)


def get_user_recent_voices(prefs: dict, exclude_keys: set[str] | None = None, limit: int = 2) -> list[dict]:
    norm = _normalize_prefs(prefs)
    excl = exclude_keys or set()
    out: list[dict] = []
    for k in norm.get("recent_voices", []):
        if k in excl:
            continue
        v = _voice_by_key.get(k)
        if v and not v.get("hidden"):
            out.append(v)
        if len(out) >= limit:
            break
    return out


# ==============================================================================
# ارتباط ایمن با Upstash Redis (بررسی خطای JSON + Retry آنی + محافظ ضدبازنویسی)
# ==============================================================================
def _get_redis_http() -> httpx.AsyncClient:
    global _redis_http, _redis_loop_id
    loop_id = id(asyncio.get_running_loop())
    if _redis_http is None or _redis_http.is_closed or _redis_loop_id != loop_id:
        _redis_http = httpx.AsyncClient(
            timeout=httpx.Timeout(8.0, connect=4.0),
            limits=httpx.Limits(max_keepalive_connections=10, max_connections=20),
        )
        _redis_loop_id = loop_id
    return _redis_http


async def close_voices_http() -> None:
    global _redis_http, _redis_loop_id
    if _redis_http and not _redis_http.is_closed:
        try:
            await _redis_http.aclose()
        except Exception:
            pass
    _redis_http = None
    _redis_loop_id = None


async def _redis_cmd(*args: str) -> tuple[bool, object]:
    if not _is_redis_configured():
        return False, None
    headers = {
        "Authorization": f"Bearer {UPSTASH_REDIS_REST_TOKEN}",
        "Content-Type": "application/json",
    }
    cmd_name = args[0] if args else "?"
    for attempt in range(2):
        try:
            resp = await _get_redis_http().post(
                UPSTASH_REDIS_REST_URL,
                headers=headers,
                json=list(args),
            )
            if resp.status_code == 200:
                data = resp.json()
                if isinstance(data, dict):
                    if data.get("error"):
                        logger.warning("Voice Redis error (%s): %s", cmd_name, str(data["error"])[:140])
                        return False, None
                    return True, data.get("result")
                return False, None

            if attempt == 0 and resp.status_code >= 500:
                await asyncio.sleep(0.15)
                continue
            logger.warning("Voice Redis HTTP %d (%s): %s", resp.status_code, cmd_name, resp.text[:120])
            return False, None
        except (httpx.RemoteProtocolError, httpx.ReadError, httpx.ConnectError, httpx.TimeoutException) as exc:
            if attempt == 0:
                await asyncio.sleep(0.15)
                continue
            logger.warning("Voice Redis transient error (%s): %s", cmd_name, exc)
            return False, None
        except Exception as exc:
            logger.warning("Voice Redis error (%s): %s", cmd_name, exc)
            return False, None
    return False, None


async def _persist_usage_stats_hash() -> bool:
    """بازنویسی کامل Hash آمار (فقط هنگام بازیابی بکاپ یا مهاجرت اولیه از کلید قدیمی)"""
    if not _usage_stats:
        ok, _ = await _redis_cmd("DEL", STATS_HASH_REDIS_KEY)
        return ok
    await _redis_cmd("DEL", STATS_HASH_REDIS_KEY)
    flat_args: list[str] = ["HSET", STATS_HASH_REDIS_KEY]
    for k, v in _usage_stats.items():
        flat_args.extend([str(k), str(max(0, int(v)))])
    ok, _ = await _redis_cmd(*flat_args)
    return ok


async def ensure_voices_loaded() -> None:
    """
    بارگذاری ایمن و قفل‌گذاری‌شده کاتالوگ گوینده‌ها و آمار محبوبیت از Upstash Redis:
    - پرچم _catalog_loaded_from_redis فقط در صورت موفقیت قطعی خواندن کلید کاتالوگ (ok_cat) True می‌شود
      تا در اختلال‌های لحظه‌ای، کاتالوگ واقعی در Redis هرگز با ۲ صدای پیش‌فرض بازنویسی نشود.
    """
    global _catalog_loaded_from_redis, _stats_loaded_from_redis, _usage_stats
    if _catalog_loaded_from_redis and _stats_loaded_from_redis:
        return
    if not _is_redis_configured():
        _catalog_loaded_from_redis = True
        _stats_loaded_from_redis = True
        return

    async with _get_load_lock():
        if _catalog_loaded_from_redis and _stats_loaded_from_redis:
            return

        if not _catalog_loaded_from_redis and not _stats_loaded_from_redis:
            (ok_cat, raw_cat), (ok_h, raw_hash), (ok_leg, raw_legacy) = await asyncio.gather(
                _redis_cmd("GET", CATALOG_REDIS_KEY),
                _redis_cmd("HGETALL", STATS_HASH_REDIS_KEY),
                _redis_cmd("GET", LEGACY_STATS_REDIS_KEY),
            )
        elif not _catalog_loaded_from_redis:
            ok_cat, raw_cat = await _redis_cmd("GET", CATALOG_REDIS_KEY)
            ok_h, raw_hash, ok_leg, raw_legacy = False, None, False, None
        else:
            ok_cat, raw_cat = False, None
            (ok_h, raw_hash), (ok_leg, raw_legacy) = await asyncio.gather(
                _redis_cmd("HGETALL", STATS_HASH_REDIS_KEY),
                _redis_cmd("GET", LEGACY_STATS_REDIS_KEY),
            )

        if ok_cat:
            if isinstance(raw_cat, str) and raw_cat.strip():
                try:
                    data = json.loads(raw_cat)
                    if isinstance(data, dict) and isinstance(data.get("voices"), list) and data["voices"]:
                        _set_catalog_memory(
                            data["voices"],
                            data.get("default_gender"),
                            data.get("page_size"),
                        )
                        logger.info("کاتالوگ گوینده‌ها از Redis بارگذاری شد (%d گوینده).", len(_catalog))
                    _catalog_loaded_from_redis = True
                except Exception as exc:
                    logger.warning("خطا در پردازش کاتالوگ Redis (از بازنویسی جلوگیری می‌شود): %s", exc)
            else:
                # کلید کاتالوگ واقعاً در Redis وجود ندارد (نصب تازه)
                _catalog_loaded_from_redis = True

        if not _stats_loaded_from_redis and (ok_h or ok_leg):
            parsed_hash: dict[str, int] = {}
            if ok_h and isinstance(raw_hash, list) and len(raw_hash) >= 2:
                for i in range(0, len(raw_hash) - 1, 2):
                    try:
                        parsed_hash[str(raw_hash[i])] = max(0, int(raw_hash[i + 1]))
                    except (TypeError, ValueError):
                        pass

            if parsed_hash:
                _usage_stats = parsed_hash
                _stats_loaded_from_redis = True
            elif ok_leg and isinstance(raw_legacy, str) and raw_legacy.strip():
                try:
                    parsed_stats = json.loads(raw_legacy)
                    if isinstance(parsed_stats, dict) and parsed_stats:
                        _usage_stats = {str(k): max(0, int(v)) for k, v in parsed_stats.items()}
                        await _persist_usage_stats_hash()
                    _stats_loaded_from_redis = True
                except Exception as exc:
                    logger.warning("خطا در پردازش آمار قدیمی گوینده‌ها: %s", exc)
            elif ok_h and ok_leg:
                _stats_loaded_from_redis = True


async def persist_catalog(force: bool = False) -> bool:
    """ذخیره کاتالوگ در Redis با محافظ قطعی در برابر بازنویسی کورکورانه پس از خطای خواندن اولیه."""
    global _catalog_loaded_from_redis
    if _is_redis_configured() and not _catalog_loaded_from_redis and not force:
        logger.error(
            "محافظ ایمنی فعال شد: از ذخیره کاتالوگ جلوگیری شد چون بارگذاری اولیه از Redis هنوز موفق نشده است."
        )
        return False

    payload = {
        "voices": _catalog,
        "default_gender": _global_default_gender,
        "page_size": _page_size,
    }
    ok, _ = await _redis_cmd("SET", CATALOG_REDIS_KEY, json.dumps(payload, ensure_ascii=False))
    if ok and force:
        _catalog_loaded_from_redis = True
    return ok


async def record_voice_usage(voice_key: str) -> None:
    """افزایش اتمیک آمار محبوبیت گوینده با HINCRBY (بدون Race Condition و بدون بازنویسی کل JSON)"""
    if voice_key not in _voice_by_key:
        return
    _usage_stats[voice_key] = int(_usage_stats.get(voice_key, 0)) + 1
    ok, new_val = await _redis_cmd("HINCRBY", STATS_HASH_REDIS_KEY, str(voice_key), "1")
    if ok and isinstance(new_val, int):
        _usage_stats[voice_key] = max(_usage_stats[voice_key], new_val)


# ==============================================================================
# عملیات مدیریتی کاتالوگ (برای پنل /admin)
# ==============================================================================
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

    is_first_of_gender = len(get_visible_voices_by_gender(g)) == 0
    new_voice = {
        "key": _generate_next_key(g),
        "name": clean_name,
        "style": clean_style,
        "gender": g,
        "reference_id": clean_ref,
        "default": is_first_of_gender,
        "sample_text": clean_sample,
        "hidden": False,
        "created_at": time.time(),
        "force_new": None,
    }
    updated = list(_catalog) + [new_voice]
    _set_catalog_memory(updated, _global_default_gender, _page_size)
    saved = await persist_catalog()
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
            if "hidden" in fields:
                item["hidden"] = bool(fields["hidden"])
            if "force_new" in fields:
                item["force_new"] = fields["force_new"]
        updated.append(item)

    _set_catalog_memory(updated, _global_default_gender, _page_size)
    saved = await persist_catalog()
    return _voice_by_key.get(key), saved


async def toggle_voice_hidden(key: str) -> tuple[dict | None, bool, str]:
    await ensure_voices_loaded()
    cur = _voice_by_key.get(key)
    if not cur:
        return None, False, "گوینده یافت نشد."

    want_hide = not bool(cur.get("hidden"))
    if want_hide and len(get_visible_catalog()) <= 1:
        return cur, False, "حداقل یک گوینده باید برای کاربران قابل مشاهده بماند."

    v, saved = await update_voice_in_catalog(key, hidden=want_hide)
    if want_hide:
        msg = "گوینده به حالت پیش‌نویس (🙈 مخفی از کاربران) رفت."
    else:
        msg = "گوینده منتشر شد و اکنون برای کاربران نمایش داده می‌شود."
    if not saved:
        msg += " (هشدار: خطای Redis)"
    return v, True, msg


async def toggle_voice_new_badge(key: str) -> tuple[dict | None, bool, str]:
    await ensure_voices_loaded()
    cur = _voice_by_key.get(key)
    if not cur:
        return None, False, "گوینده یافت نشد."
    currently_new = is_voice_new(cur)
    new_flag = False if currently_new else True
    v, saved = await update_voice_in_catalog(key, force_new=new_flag)
    msg = "نشان 🆕 برای این گوینده فعال شد." if new_flag else "نشان 🆕 از روی این گوینده برداشته شد."
    if not saved:
        msg += " (خطای Redis)"
    return v, True, msg


def move_voice_in_gender_mem(key: str, direction: str) -> tuple[bool, int]:
    """
    جابه‌جایی سریع در RAM درون همان جنسیت (direction: 'up' | 'down' | 'top').
    خروجی: (آیا جابه‌جا شد، اندیس جدید درون آن جنسیت)
    """
    target = _voice_by_key.get(key)
    if not target:
        return False, 0
    gender = target["gender"]
    g_indices = [i for i, v in enumerate(_catalog) if v["gender"] == gender]
    g_items = [_catalog[i] for i in g_indices]
    pos = next((i for i, v in enumerate(g_items) if v["key"] == key), -1)
    if pos < 0:
        return False, 0

    if direction == "up":
        if pos == 0:
            return False, 0
        new_pos = pos - 1
    elif direction == "down":
        if pos >= len(g_items) - 1:
            return False, pos
        new_pos = pos + 1
    elif direction == "top":
        if pos == 0:
            return False, 0
        new_pos = 0
    else:
        return False, pos

    moved = g_items.pop(pos)
    g_items.insert(new_pos, moved)
    for slot_idx, item in zip(g_indices, g_items):
        _catalog[slot_idx] = item
    return True, new_pos


def place_voice_at_target_mem(src_key: str, dst_key: str) -> tuple[bool, int]:
    """انتقال مستقیم یک گوینده دقیقاً به جایگاه گوینده مقصد (درون همان جنسیت)"""
    src = _voice_by_key.get(src_key)
    dst = _voice_by_key.get(dst_key)
    if not src or not dst or src["gender"] != dst["gender"] or src_key == dst_key:
        return False, 0
    gender = src["gender"]
    g_indices = [i for i, v in enumerate(_catalog) if v["gender"] == gender]
    g_items = [_catalog[i] for i in g_indices]
    src_pos = next((i for i, v in enumerate(g_items) if v["key"] == src_key), -1)
    dst_pos = next((i for i, v in enumerate(g_items) if v["key"] == dst_key), -1)
    if src_pos < 0 or dst_pos < 0:
        return False, 0

    moved = g_items.pop(src_pos)
    g_items.insert(dst_pos, moved)
    for slot_idx, item in zip(g_indices, g_items):
        _catalog[slot_idx] = item
    return True, dst_pos


async def sort_gender_by_popularity(gender: str) -> bool:
    await ensure_voices_loaded()
    g_indices = [i for i, v in enumerate(_catalog) if v["gender"] == gender]
    if len(g_indices) <= 1:
        return True
    g_items = [_catalog[i] for i in g_indices]
    indexed = list(enumerate(g_items))
    indexed.sort(key=lambda pair: (-int(_usage_stats.get(pair[1]["key"], 0)), pair[0]))
    for slot_idx, (_, item) in zip(g_indices, indexed):
        _catalog[slot_idx] = item
    return await persist_catalog()


async def cycle_voice_page_size() -> tuple[int, bool]:
    await ensure_voices_loaded()
    order = (5, 6, 7)
    next_ps = order[(order.index(_page_size) + 1) % len(order)] if _page_size in order else 5
    _set_catalog_memory(_catalog, _global_default_gender, next_ps)
    saved = await persist_catalog()
    return _page_size, saved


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
            if item["key"] == key and item.get("hidden"):
                item["hidden"] = False
        updated.append(item)

    _set_catalog_memory(updated, _global_default_gender, _page_size)
    saved = await persist_catalog()
    return _voice_by_key.get(key), saved


async def set_global_default_gender(gender: str) -> tuple[str, bool]:
    await ensure_voices_loaded()
    if gender in ("female", "male") and get_visible_voices_by_gender(gender):
        _set_catalog_memory(_catalog, gender, _page_size)
    saved = await persist_catalog()
    return _global_default_gender, saved


async def delete_voice_from_catalog(key: str) -> tuple[bool, str]:
    await ensure_voices_loaded()
    if key not in _voice_by_key:
        return False, "گوینده مورد نظر یافت نشد."
    if len(_catalog) <= 1:
        return False, "حداقل یک گوینده باید در ربات باقی بماند؛ امکان حذف آخرین گوینده وجود ندارد."

    deleted_name = _voice_by_key[key]["name"]
    updated = [dict(v) for v in _catalog if v["key"] != key]
    _set_catalog_memory(updated, _global_default_gender, _page_size)
    saved = await persist_catalog()
    suffix = "" if saved else " (هشدار: ذخیره در Redis انجام نشد)"
    return True, f"گوینده «{deleted_name}» با موفقیت حذف شد.{suffix}"


# ==============================================================================
# پشتیبان‌گیری و بازیابی JSON کاتالوگ
# ==============================================================================
async def export_catalog_backup_bytes() -> bytes:
    await ensure_voices_loaded()
    payload = {
        "version": 2,
        "exported_at": int(time.time()),
        "default_gender": _global_default_gender,
        "page_size": _page_size,
        "voices": _catalog,
        "stats": _usage_stats,
    }
    return json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")


async def restore_catalog_from_backup_bytes(raw_bytes: bytes) -> tuple[bool, str]:
    global _usage_stats, _stats_loaded_from_redis
    try:
        data = json.loads(raw_bytes.decode("utf-8"))
    except Exception as exc:
        return False, f"فایل JSON معتبر نیست: {exc}"

    if isinstance(data, list):
        voices_raw = data
        def_g = _global_default_gender
        ps = _page_size
        stats_raw = None
    elif isinstance(data, dict) and isinstance(data.get("voices"), list):
        voices_raw = data["voices"]
        def_g = data.get("default_gender", _global_default_gender)
        ps = data.get("page_size", _page_size)
        stats_raw = data.get("stats")
    else:
        return False, "ساختار فایل بکاپ نامعتبر است (کلید voices یافت نشد)."

    valid = [
        v
        for idx, item in enumerate(voices_raw, start=1)
        if (v := _sanitize_voice_item(item, idx)) is not None
    ]
    if not valid:
        return False, "هیچ گوینده معتبری در فایل بکاپ وجود ندارد."

    _set_catalog_memory(valid, def_g, ps)
    if isinstance(stats_raw, dict):
        _usage_stats = {str(k): max(0, int(v)) for k, v in stats_raw.items()}
        if await _persist_usage_stats_hash():
            _stats_loaded_from_redis = True

    saved = await persist_catalog(force=True)
    suffix = "" if saved else " (هشدار: خطای Redis)"
    return True, f"بکاپ با موفقیت بازیابی شد ({len(_catalog)} گوینده).{suffix}"


# ==============================================================================
# تنظیمات صوتی هر کاربر در Redis (با محافظ ضدبازنویسی هنگام خطای لحظه‌ای Redis)
# ==============================================================================
def _put_prefs_cache(user_id: int, prefs: dict) -> None:
    _prefs_cache[user_id] = prefs
    _prefs_cache.move_to_end(user_id)
    while len(_prefs_cache) > MAX_PREFS_CACHE:
        _prefs_cache.popitem(last=False)


async def _load_user_voice_prefs_with_status(user_id: int) -> tuple[dict, bool]:
    """برگرداندن (تنظیمات، آیا با اطمینان از RAM یا Redis خوانده شد)"""
    await ensure_voices_loaded()
    if user_id in _prefs_cache:
        _prefs_cache.move_to_end(user_id)
        return _normalize_prefs(_prefs_cache[user_id]), True

    if not _is_redis_configured():
        prefs = _default_prefs()
        _put_prefs_cache(user_id, prefs)
        return dict(prefs), True

    ok, raw = await _redis_cmd("GET", f"octa:vprefs:{user_id}")
    if not ok:
        # خطای لحظه‌ای Redis: پیش‌فرض موقت را در کش ذخیره نکن تا انتخاب واقعی کاربر بازنویسی نشود
        return _default_prefs(), False

    prefs = _default_prefs()
    if isinstance(raw, str) and raw.strip():
        try:
            prefs = _normalize_prefs(json.loads(raw))
        except Exception:
            pass
    _put_prefs_cache(user_id, prefs)
    return dict(prefs), True


async def get_user_voice_prefs(user_id: int) -> dict:
    prefs, _ = await _load_user_voice_prefs_with_status(user_id)
    return prefs


async def save_user_voice_prefs(user_id: int, prefs: dict) -> dict:
    await ensure_voices_loaded()
    norm = _normalize_prefs(prefs)
    ok, _ = await _redis_cmd("SET", f"octa:vprefs:{user_id}", json.dumps(norm, ensure_ascii=False))
    if ok or not _is_redis_configured():
        _put_prefs_cache(user_id, norm)
    return dict(norm)


async def set_user_default_voice(user_id: int, voice_key: str) -> tuple[dict, dict]:
    """ثبت گوینده در جایگاه جنسیت خودش + تنظیم آن جنسیت به‌عنوان پیش‌فرض فعال"""
    await ensure_voices_loaded()
    voice = get_voice_by_key(voice_key)
    if not voice or voice.get("hidden"):
        voice = (get_visible_catalog() or _catalog)[0]
    prefs, _ = await _load_user_voice_prefs_with_status(user_id)
    prefs["default_gender"] = voice["gender"]
    if voice["gender"] == "female":
        prefs["female_voice"] = voice["key"]
    else:
        prefs["male_voice"] = voice["key"]
    rec = [k for k in prefs.get("recent_voices", []) if k != voice["key"]]
    prefs["recent_voices"] = [voice["key"]] + rec[:2]
    saved = await save_user_voice_prefs(user_id, prefs)
    return saved, voice


async def set_user_default_gender(user_id: int, gender: str) -> tuple[dict, dict]:
    """تغییر جنسیت پیش‌فرض بدون پاک کردن گوینده انتخابیِ جنسیت مقابل"""
    await ensure_voices_loaded()
    prefs, _ = await _load_user_voice_prefs_with_status(user_id)
    if gender in ("female", "male") and get_visible_voices_by_gender(gender):
        prefs["default_gender"] = gender
    saved = await save_user_voice_prefs(user_id, prefs)
    return saved, get_active_voice(saved)


async def record_user_recent_voice(user_id: int, voice_key: str) -> None:
    v = _voice_by_key.get(voice_key)
    if not v or v.get("hidden"):
        return
    prefs, reliable = await _load_user_voice_prefs_with_status(user_id)
    if not reliable:
        # از بازنویسی تنظیمات واقعی کاربر با مقادیر پیش‌فرض هنگام اختلال Redis جلوگیری کن
        return
    rec = [k for k in prefs.get("recent_voices", []) if k != voice_key]
    new_rec = [voice_key] + rec[:2]
    if new_rec != prefs.get("recent_voices"):
        prefs["recent_voices"] = new_rec
        await save_user_voice_prefs(user_id, prefs)


# ==============================================================================
# کش نمونه صداها (حساس به تغییر آیدی و تغییر متن نمونه + LRU در RAM)
# ==============================================================================
def _sample_cache_key(voice: dict) -> str:
    ref = (voice.get("reference_id") or "").strip()
    txt_hash = hashlib.md5(voice.get("sample_text", "").encode("utf-8")).hexdigest()[:8]
    return f"octa:vsample:{ref or voice['key']}:{txt_hash}"


def _put_sample_cache(ckey: str, file_id: str) -> None:
    _sample_cache[ckey] = file_id
    _sample_cache.move_to_end(ckey)
    while len(_sample_cache) > MAX_SAMPLE_CACHE:
        _sample_cache.popitem(last=False)


async def get_sample_file_id(voice: dict) -> str | None:
    ckey = _sample_cache_key(voice)
    if ckey in _sample_cache:
        _sample_cache.move_to_end(ckey)
        return _sample_cache[ckey]
    ok, res = await _redis_cmd("GET", ckey)
    if ok and isinstance(res, str) and res.strip():
        _put_sample_cache(ckey, res.strip())
        return res.strip()
    return None


async def save_sample_file_id(voice: dict, file_id: str) -> None:
    if not file_id:
        return
    ckey = _sample_cache_key(voice)
    _put_sample_cache(ckey, file_id)
    await _redis_cmd("SET", ckey, file_id)


# ==============================================================================
# اولویت‌بندی ۳ مرحله‌ای برای پیام‌های متنی (فقط صداهای منتشرشده)
# ==============================================================================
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
    visible = get_visible_catalog()

    for v in visible:
        vname = re.escape(v["name"])
        if re.search(rf"(?:با\s+صدای|صدای|گوینده)\s+{vname}\b", norm_text, re.IGNORECASE):
            return v, (v["key"] != active["key"])
        if v.get("style"):
            vstyle = re.escape(v["style"])
            if re.search(rf"(?:با\s+(?:لحن|صدای|سبک))\s+{vstyle}\b", norm_text, re.IGNORECASE):
                return v, (v["key"] != active["key"])

    if _MALE_HINT_RE.search(norm_text) and get_visible_voices_by_gender("male"):
        chosen = get_voice_for_gender(prefs, "male")
        return chosen, (chosen["key"] != active["key"])
    if _FEMALE_HINT_RE.search(norm_text) and get_visible_voices_by_gender("female"):
        chosen = get_voice_for_gender(prefs, "female")
        return chosen, (chosen["key"] != active["key"])

    return active, False

# END_OF_VOICES_FILE
