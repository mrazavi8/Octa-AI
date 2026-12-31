import asyncio
import datetime
import html
import json
import logging
import re
import time
from typing import Any

import httpx
from telegram import InlineKeyboardButton, InlineKeyboardMarkup

from config import clean_api_key_list, clean_env, safe_int

logger = logging.getLogger(__name__)

UPSTASH_URL = clean_env("UPSTASH_REDIS_REST_URL").rstrip("/")
UPSTASH_TOKEN = clean_env("UPSTASH_REDIS_REST_TOKEN")

# استخر چرخشی کلیدها (جداشده با کاما، سمی‌کالن یا خط جدید) — کاملاً سازگار با الگوی SERPER_API_KEYS
NAVASAN_API_KEYS: list[str] = clean_api_key_list("NAVASAN_API_KEYS", "NAVASAN_API_KEY")
COINGECKO_DEMO_API_KEYS: list[str] = clean_api_key_list("COINGECKO_DEMO_API_KEYS", "COINGECKO_DEMO_API_KEY")

# فاصله حداقلی استعلام از نوسان (پیش‌فرض ۱ ساعت تا سهمیه کلیدهای رایگان هدر نرود)
NAVASAN_MIN_REFRESH_SEC = safe_int("NAVASAN_MIN_REFRESH_SEC", 3600, min_val=300, max_val=86400)
NAVASAN_COOLDOWN_SEC = 6 * 3600
COINGECKO_COOLDOWN_SEC = 3600

FX_SNAPSHOT_KEY = "octa:fx:snapshot"
FX_NAVASAN_CACHE_KEY = "octa:fx:navasan_cache"
FX_MANUAL_USD_KEY = "octa:fx:manual_usd"
FX_RAM_TTL_SEC = 300.0       # ۵ دقیقه کش در RAM
FX_REDIS_TTL_SEC = 600       # ۱۰ دقیقه کش زنده در Redis
FX_STALE_FALLBACK_SEC = 7 * 86400
TROY_OZ_GRAMS = 31.1034768
TEHRAN_TZ = datetime.timezone(datetime.timedelta(hours=3, minutes=30))

# منابع رایگان و بدون کلید (سازگار با IP خارج Railway)
TABLOO_TOMAN_URL = "https://raw.githubusercontent.com/hidevs/tabloo/main/data/latest-toman.json"
TABLOO_POPULAR_URL = "https://raw.githubusercontent.com/hidevs/tabloo/main/data/popular.json"
IRAN_MARKET_TOMAN_URL = "https://raw.githubusercontent.com/iran-market/iran-market.github.io/main/data/latest-toman.json"
BAHA24_PRICE_URL = "https://baha24.com/api/v1/price"
OPEN_ER_API_URL = "https://open.er-api.com/v6/latest/USD"
GOLD_API_XAU_URL = "https://api.gold-api.com/price/XAU"
GOLD_API_XAG_URL = "https://api.gold-api.com/price/XAG"
WALLEX_MARKETS_URL = "https://api.wallex.ir/v1/markets"
BINANCE_TICKER_URL = "https://data-api.binance.vision/api/v3/ticker/24hr"
COINGECKO_PRICE_URL = "https://api.coingecko.com/api/v3/simple/price"

_CRYPTO_BINANCE_MAP: dict[str, str] = {
    "BTC": "BTCUSDT",
    "ETH": "ETHUSDT",
    "SOL": "SOLUSDT",
    "TON": "TONUSDT",
    "TRX": "TRXUSDT",
    "BNB": "BNBUSDT",
    "XRP": "XRPUSDT",
    "DOGE": "DOGEUSDT",
    "ADA": "ADAUSDT",
}

_CRYPTO_CG_MAP: dict[str, str] = {
    "bitcoin": "BTC",
    "ethereum": "ETH",
    "solana": "SOL",
    "the-open-network": "TON",
    "tron": "TRX",
    "binancecoin": "BNB",
    "ripple": "XRP",
    "dogecoin": "DOGE",
    "cardano": "ADA",
    "tether": "USDT",
}

ASSET_META: dict[str, tuple[str, str]] = {
    "TMN": ("🇮🇷", "تومان"),
    "IRR": ("🇮🇷", "ریال"),
    "USD": ("🇺🇸", "دلار آمریکا"),
    "EUR": ("🇪🇺", "یورو"),
    "GBP": ("🇬🇧", "پوند انگلیس"),
    "AED": ("🇦🇪", "درهم امارات"),
    "TRY": ("🇹🇷", "لیر ترکیه"),
    "CAD": ("🇨🇦", "دلار کانادا"),
    "AUD": ("🇦🇺", "دلار استرالیا"),
    "CHF": ("🇨🇭", "فرانک سوئیس"),
    "CNY": ("🇨🇳", "یوان چین"),
    "JPY": ("🇯🇵", "ین ژاپن"),
    "RUB": ("🇷🇺", "روبل روسیه"),
    "SAR": ("🇸🇦", "ریال عربستان"),
    "KWD": ("🇰🇼", "دینار کویت"),
    "QAR": ("🇶🇦", "ریال قطر"),
    "OMR": ("🇴🇲", "ریال عمان"),
    "IQD": ("🇮🇶", "دینار عراق"),
    "GOLD18": ("🥇", "گرم طلای ۱۸ عیار"),
    "GOLD24": ("🥇", "گرم طلای ۲۴ عیار"),
    "MESGHAL": ("⚖️", "مثقال طلا"),
    "XAU": ("🌐", "اونس جهانی طلا"),
    "XAG": ("🥈", "اونس جهانی نقره"),
    "EMAMI": ("🪙", "سکه امامی"),
    "BAHAR": ("🪙", "سکه بهار آزادی"),
    "NIM": ("🪙", "نیم سکه"),
    "ROB": ("🪙", "ربع سکه"),
    "GERAMI": ("🪙", "سکه گرمی"),
    "USDT": ("💵", "تتر (USDT)"),
    "BTC": ("₿", "بیت‌کوین (BTC)"),
    "ETH": ("💎", "اتریوم (ETH)"),
    "SOL": ("🟣", "سولانا (SOL)"),
    "TON": ("💠", "تون‌کوین (TON)"),
    "TRX": ("🔺", "ترون (TRX)"),
    "BNB": ("🟡", "بایننس کوین (BNB)"),
    "XRP": ("💧", "ریپل (XRP)"),
    "DOGE": ("🐕", "دوج‌کوین (DOGE)"),
    "ADA": ("🔵", "کاردانو (ADA)"),
}

_ALIAS_GROUPS: dict[str, tuple[str, ...]] = {
    "GOLD18": (
        "گرم طلای ۱۸ عیار", "گرم طلا ۱۸ عیار", "گرم طلای 18 عیار", "گرم طلا 18 عیار",
        "طلای ۱۸ عیار", "طلای 18 عیار", "طلا ۱۸ عیار", "طلا 18 عیار",
        "گرم طلای ۱۸", "گرم طلا ۱۸", "گرم طلای 18", "گرم طلا 18",
        "طلای ۱۸", "طلای 18", "طلا ۱۸", "طلا 18", "۱۸ عیار", "18 عیار",
        "گرم طلا", "gold18", "18k", "18ayar", "طلای", "طلا",
    ),
    "GOLD24": (
        "گرم طلای ۲۴ عیار", "گرم طلا ۲۴ عیار", "گرم طلای 24 عیار", "گرم طلا 24 عیار",
        "طلای ۲۴ عیار", "طلای 24 عیار", "طلا ۲۴ عیار", "طلا 24 عیار",
        "طلای ۲۴", "طلای 24", "طلا ۲۴", "طلا 24", "۲۴ عیار", "24 عیار",
        "gold24", "24k", "24ayar",
    ),
    "MESGHAL": ("مثقال طلا", "آبشده", "ابشده", "مثقال", "abshodeh", "mesghal"),
    "XAU": ("اونس جهانی طلا", "انس جهانی طلا", "اونس طلا", "انس طلا", "اونس", "انس", "xau", "ounce"),
    "XAG": ("اونس جهانی نقره", "اونس نقره", "انس نقره", "نقره", "xag", "silver"),
    "EMAMI": ("سکه تمام بهار", "سکه امامی", "تمام سکه", "سکه تمام", "امامی", "sekkeh", "emami", "سکه"),
    "BAHAR": ("سکه بهار آزادی", "بهار آزادی", "سکه بهار", "bahar"),
    "NIM": ("نیم سکه", "سکه نیم", "nim"),
    "ROB": ("ربع سکه", "سکه ربع", "rob"),
    "GERAMI": ("سکه گرمی", "گرمی", "gerami"),
    "USDT": ("تتر", "usdt", "tether"),
    "BTC": ("بیت کوین", "بیتکوین", "بیت", "btc", "bitcoin"),
    "ETH": ("اتریوم", "اتریم", "اتر", "eth", "ethereum"),
    "SOL": ("سولانا", "sol", "solana"),
    "TON": ("تون کوین", "تونکوین", "toncoin", "ton", "تون"),
    "TRX": ("ترون", "trx", "tron"),
    "BNB": ("بایننس کوین", "بایننس", "bnb", "binance"),
    "XRP": ("ریپل", "xrp", "ripple"),
    "DOGE": ("دوج کوین", "دوجکوین", "دوج", "doge", "dogecoin"),
    "ADA": ("کاردانو", "ada", "cardano"),
    "USD": ("دلار آمریکا", "دلار امریکا", "دلار آزاد", "دلار", "usd", "dollar", "$"),
    "EUR": ("یورو", "eur", "euro", "€"),
    "GBP": ("پوند انگلیس", "پوند", "gbp", "pound", "£"),
    "AED": ("درهم امارات", "درهم دبی", "درهم دوبی", "درهم", "aed", "dirham"),
    "TRY": ("لیر ترکیه", "لیر", "try", "lira", "₺"),
    "CAD": ("دلار کانادا", "کانادا", "cad"),
    "AUD": ("دلار استرالیا", "استرالیا", "aud"),
    "CHF": ("فرانک سوئیس", "فرانک", "chf"),
    "CNY": ("یوان چین", "یوان", "چین", "cny", "rmb"),
    "JPY": ("ین ژاپن", "ین", "jpy", "yen"),
    "RUB": ("روبل روسیه", "روبل", "rub", "ruble"),
    "SAR": ("ریال عربستان", "عربستان", "sar"),
    "KWD": ("دینار کویت", "کویت", "kwd"),
    "QAR": ("ریال قطر", "قطر", "qar"),
    "OMR": ("ریال عمان", "عمان", "omr"),
    "IQD": ("دینار عراق", "عراق", "iqd"),
    "TMN": ("تومان", "تومن", "tmn", "toman", "irt"),
    "IRR": ("ریال ایران", "ریال", "irr", "rial"),
}

_SORTED_ALIASES: list[tuple[str, str]] = sorted(
    [(alias, code) for code, aliases in _ALIAS_GROUPS.items() for alias in aliases],
    key=lambda x: len(x[0]),
    reverse=True,
)

_DIGIT_TRANS = str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩٬", "01234567890123456789,")

_http: httpx.AsyncClient | None = None
_http_loop_id: int | None = None
_redis_http: httpx.AsyncClient | None = None
_redis_loop_id: int | None = None
_cache_snapshot: dict[str, Any] | None = None
_cache_ts: float = 0.0
_fetch_lock: asyncio.Lock | None = None
_fetch_lock_loop_id: int | None = None

# وضعیت استخرهای کلید چرخشی
_nav_rr: int = 0
_nav_cooldowns: dict[str, float] = {}
_nav_cached_data: dict[str, float] = {}
_nav_cached_ts: float = 0.0

_cg_rr: int = 0
_cg_cooldowns: dict[str, float] = {}


def _is_redis_configured() -> bool:
    return bool(UPSTASH_URL and UPSTASH_TOKEN)


def _get_fetch_lock() -> asyncio.Lock:
    global _fetch_lock, _fetch_lock_loop_id
    loop_id = id(asyncio.get_running_loop())
    if _fetch_lock is None or _fetch_lock_loop_id != loop_id:
        _fetch_lock = asyncio.Lock()
        _fetch_lock_loop_id = loop_id
    return _fetch_lock


def _get_http() -> httpx.AsyncClient:
    global _http, _http_loop_id
    loop_id = id(asyncio.get_running_loop())
    if _http is None or _http.is_closed or _http_loop_id != loop_id:
        _http = httpx.AsyncClient(
            timeout=httpx.Timeout(10.0, connect=5.0),
            follow_redirects=True,
            headers={"User-Agent": "Mozilla/5.0 (compatible; OctaAI/1.0)"},
            limits=httpx.Limits(max_keepalive_connections=12, max_connections=24),
        )
        _http_loop_id = loop_id
    return _http


def _get_redis_http() -> httpx.AsyncClient:
    global _redis_http, _redis_loop_id
    loop_id = id(asyncio.get_running_loop())
    if _redis_http is None or _redis_http.is_closed or _redis_loop_id != loop_id:
        _redis_http = httpx.AsyncClient(
            timeout=httpx.Timeout(6.0, connect=3.0),
            limits=httpx.Limits(max_keepalive_connections=6, max_connections=12),
        )
        _redis_loop_id = loop_id
    return _redis_http


async def close_currency_http() -> None:
    global _http, _http_loop_id, _redis_http, _redis_loop_id
    for cli in (_http, _redis_http):
        if cli and not cli.is_closed:
            try:
                await cli.aclose()
            except Exception:
                pass
    _http = None
    _http_loop_id = None
    _redis_http = None
    _redis_loop_id = None


async def _redis_cmd(*args: Any) -> tuple[bool, Any]:
    if not _is_redis_configured():
        return False, None
    headers = {
        "Authorization": f"Bearer {UPSTASH_TOKEN}",
        "Content-Type": "application/json",
    }
    try:
        resp = await _get_redis_http().post(UPSTASH_URL, headers=headers, json=list(args))
        if resp.status_code == 200:
            data = resp.json()
            if isinstance(data, dict) and not data.get("error"):
                return True, data.get("result")
    except Exception as exc:
        logger.debug("Currency Redis error: %s", exc)
    return False, None


def _ordered_pool_keys(keys: list[str], cooldowns: dict[str, float], rr_val: int) -> tuple[list[str], int]:
    if not keys:
        return [], rr_val
    now = time.monotonic()
    n = len(keys)
    start = rr_val % n
    next_rr = (rr_val + 1) % n
    ready = [keys[(start + i) % n] for i in range(n) if cooldowns.get(keys[(start + i) % n], 0.0) <= now]
    return ready, next_rr


def get_currency_status() -> str:
    now = time.monotonic()
    nav_ready = sum(1 for k in NAVASAN_API_KEYS if _nav_cooldowns.get(k, 0.0) <= now)
    cg_ready = sum(1 for k in COINGECKO_DEMO_API_KEYS if _cg_cooldowns.get(k, 0.0) <= now)
    nav_txt = f"Navasan {nav_ready}/{len(NAVASAN_API_KEYS)}" if NAVASAN_API_KEYS else "Navasan ⚪"
    cg_txt = f"CG {cg_ready}/{len(COINGECKO_DEMO_API_KEYS)}" if COINGECKO_DEMO_API_KEYS else "CG ⚪"
    return f"✅ فعال [Tabloo+IranMarket+Baha24+Wallex+Binance | {nav_txt} | {cg_txt}]"


def _safe_float(val: Any) -> float:
    if val is None:
        return 0.0
    if isinstance(val, dict):
        return _safe_float(val.get("value"))
    try:
        s = str(val).replace(",", "").strip()
        f = float(s)
        return f if f > 0 else 0.0
    except (TypeError, ValueError):
        return 0.0


def _tehran_clock_from_ts(ts: float | int) -> str:
    try:
        dt = datetime.datetime.fromtimestamp(float(ts), tz=TEHRAN_TZ)
        return dt.strftime("%H:%M")
    except Exception:
        return datetime.datetime.now(TEHRAN_TZ).strftime("%H:%M")


# ==============================================================================
# نرخ دستی اضطراری دلار (قابل تنظیم توسط مدیر از /admin)
# ==============================================================================
async def get_manual_usd_toman() -> float:
    ok, raw = await _redis_cmd("GET", FX_MANUAL_USD_KEY)
    if ok and raw is not None:
        val = _safe_float(raw)
        if val >= 1000:
            return val
    env_val = _safe_float(clean_env("FX_FALLBACK_USD_TOMAN", ""))
    return env_val if env_val >= 1000 else 0.0


async def set_manual_usd_toman(value_toman: float) -> bool:
    global _cache_ts
    val = float(value_toman)
    if val < 1000:
        return False
    ok, _ = await _redis_cmd("SET", FX_MANUAL_USD_KEY, str(int(round(val))))
    _cache_ts = 0.0
    return ok


async def clear_manual_usd_toman() -> bool:
    global _cache_ts
    ok, _ = await _redis_cmd("DEL", FX_MANUAL_USD_KEY)
    _cache_ts = 0.0
    return ok


# ==============================================================================
# ۱. استعلام لایه‌های رایگان و استخر کلیدهای چرخشی
# ==============================================================================
async def _fetch_navasan_pool() -> dict[str, float]:
    """استعلام چرخشی از استخر کلیدهای Navasan با کش اختصاصی برای حفظ سهمیه کلیدهای رایگان."""
    global _nav_rr, _nav_cached_data, _nav_cached_ts
    if not NAVASAN_API_KEYS:
        return {}

    now_wall = time.time()
    if _nav_cached_data and (now_wall - _nav_cached_ts) < NAVASAN_MIN_REFRESH_SEC:
        return dict(_nav_cached_data)

    if not _nav_cached_data and _is_redis_configured():
        ok, raw = await _redis_cmd("GET", FX_NAVASAN_CACHE_KEY)
        if ok and isinstance(raw, str) and raw.strip():
            try:
                saved = json.loads(raw)
                if isinstance(saved, dict) and isinstance(saved.get("data"), dict):
                    _nav_cached_data = saved["data"]
                    _nav_cached_ts = float(saved.get("ts") or 0.0)
                    if (now_wall - _nav_cached_ts) < NAVASAN_MIN_REFRESH_SEC:
                        return dict(_nav_cached_data)
            except Exception:
                pass

    keys, _nav_rr = _ordered_pool_keys(NAVASAN_API_KEYS, _nav_cooldowns, _nav_rr)
    if not keys:
        return dict(_nav_cached_data)

    key_map = {
        "USD": ("usd_sell", "usd_buy", "usd"),
        "EUR": ("eur", "eur_hav"),
        "GBP": ("gbp", "gbp_hav"),
        "AED": ("aed_sell", "dirham_dubai", "aed"),
        "TRY": ("try",),
        "USDT": ("usdt",),
        "GOLD18": ("18ayar",),
        "MESGHAL": ("abshodeh",),
        "EMAMI": ("sekkeh",),
        "BAHAR": ("bahar",),
        "NIM": ("nim",),
        "ROB": ("rob",),
        "GERAMI": ("gerami",),
    }

    for api_key in keys:
        try:
            resp = await _get_http().get(
                "https://api.navasan.tech/latest/",
                params={"api_key": api_key},
                timeout=9.0,
            )
            if resp.status_code in (401, 402, 403, 429):
                _nav_cooldowns[api_key] = time.monotonic() + NAVASAN_COOLDOWN_SEC
                continue
            if resp.status_code != 200:
                continue
            data = resp.json()
            if not isinstance(data, dict) or data.get("error"):
                if "limit" in str((data or {}).get("error") or "").lower():
                    _nav_cooldowns[api_key] = time.monotonic() + NAVASAN_COOLDOWN_SEC
                continue
            out: dict[str, float] = {}
            for code, candidates in key_map.items():
                for k in candidates:
                    v = _safe_float(data.get(k))
                    if v > 0:
                        out[code] = v
                        break
            if out.get("USD", 0) >= 1000:
                _nav_cached_data = out
                _nav_cached_ts = time.time()
                if _is_redis_configured():
                    await _redis_cmd(
                        "SET",
                        FX_NAVASAN_CACHE_KEY,
                        json.dumps({"ts": _nav_cached_ts, "data": out}, separators=(",", ":")),
                        "EX",
                        max(NAVASAN_MIN_REFRESH_SEC * 2, 7200),
                    )
                return dict(out)
        except Exception as exc:
            logger.debug("Navasan pool key failed: %s", exc)
    return dict(_nav_cached_data)


async def _fetch_tgju_github_json(url: str) -> dict[str, float]:
    """
    خواندن فایل‌های JSON عمومی و بدون کلید hidevs/tabloo و iran-market.github.io (منبع TGJU، آپدیت هر ۳۰ دقیقه).
    واحد هر رکورد دقیقاً از فیلد currency خوانده می‌شود (IRT = تومان، IRR = ریال ÷ ۱۰).
    """
    sym_map = {
        "USD_IRR_FREE": "USD",
        "EUR_IRR_FREE": "EUR",
        "GBP_IRR_FREE": "GBP",
        "AED_IRR_FREE": "AED",
        "TRY_IRR_FREE": "TRY",
        "CAD_IRR_FREE": "CAD",
        "CHF_IRR_FREE": "CHF",
        "CNY_IRR_FREE": "CNY",
        "USDT_IRR": "USDT",
        "GOLD_18K_IRR": "GOLD18",
        "GOLD_24K_IRR": "GOLD24",
        "GOLD_MESGHAL_IRR": "MESGHAL",
        "COIN_EMAMI_IRR": "EMAMI",
        "COIN_BAHAR_IRR": "BAHAR",
        "COIN_NIM_IRR": "NIM",
        "COIN_ROB_IRR": "ROB",
        "COIN_GERAMI_IRR": "GERAMI",
    }
    try:
        resp = await _get_http().get(url, timeout=8.0)
        if resp.status_code != 200:
            return {}
        payload = resp.json()
        rows = payload.get("data") if isinstance(payload, dict) else (payload if isinstance(payload, list) else [])
        if not isinstance(rows, list):
            return {}

        out: dict[str, float] = {}
        for row in rows:
            if not isinstance(row, dict):
                continue
            sym = str(row.get("symbol") or "").strip().upper()
            code = sym_map.get(sym)
            if not code:
                continue
            cur = str(row.get("currency") or "").strip().upper()
            price = _safe_float(row.get("price"))
            if price <= 0:
                continue
            if cur == "IRR":
                price = price / 10.0
            elif cur != "IRT":
                continue
            out[code] = price
        return out if out.get("USD", 0) >= 1000 else {}
    except Exception as exc:
        logger.debug("TGJU static JSON fetch failed (%s): %s", url[:55], exc)
        return {}


async def _fetch_baha24_rates() -> dict[str, float]:
    """پشتیبان رایگان و بدون کلید نرخ‌های بازار ایران از baha24.com."""
    try:
        resp = await _get_http().get(BAHA24_PRICE_URL, timeout=7.5)
        if resp.status_code != 200:
            return {}
        data = resp.json()
        items = data if isinstance(data, list) else (data.get("data") or data.get("prices") or [] if isinstance(data, dict) else [])
        if not isinstance(items, list):
            return {}

        sym_map = {
            "USD": "USD", "USDOLLAR": "USD", "DOLLAR": "USD",
            "EUR": "EUR", "GBP": "GBP", "AED": "AED", "TRY": "TRY",
            "CAD": "CAD", "CHF": "CHF", "CNY": "CNY", "USDT": "USDT",
            "GOLD18": "GOLD18", "GERAM18": "GOLD18", "IR_GOLD_18K": "GOLD18", "18AYAR": "GOLD18",
            "MESGHAL": "MESGHAL", "ABSHODEH": "MESGHAL",
            "EMAMI": "EMAMI", "SEKKEH": "EMAMI", "COIN_EMAMI": "EMAMI",
            "BAHAR": "BAHAR", "NIM": "NIM", "ROB": "ROB", "GERAMI": "GERAMI",
        }
        out: dict[str, float] = {}
        for row in items:
            if not isinstance(row, dict):
                continue
            sym = str(row.get("symbol") or row.get("code") or row.get("slug") or "").strip().upper()
            code = sym_map.get(sym)
            if not code:
                continue
            price = _safe_float(row.get("sell") or row.get("price") or row.get("value"))
            if price > 0:
                out[code] = price
        # اعتبارسنجی محدوده منطقی تومان برای جلوگیری از تداخل احتمالی با ریال
        usd_v = out.get("USD", 0)
        if usd_v < 10_000 or usd_v > 5_000_000:
            return {}
        return out
    except Exception as exc:
        logger.debug("Baha24 fetch failed: %s", exc)
        return {}


async def _fetch_open_er_api() -> dict[str, float]:
    try:
        resp = await _get_http().get(OPEN_ER_API_URL, timeout=8.0)
        if resp.status_code != 200:
            return {}
        rates = (resp.json() or {}).get("rates") or {}
        if not isinstance(rates, dict):
            return {}
        out: dict[str, float] = {"USD": 1.0}
        for code in ("EUR", "GBP", "AED", "TRY", "CAD", "AUD", "CHF", "CNY", "JPY", "RUB", "SAR", "KWD", "QAR", "OMR", "IQD"):
            v = _safe_float(rates.get(code))
            if v > 0:
                out[code] = v
        return out
    except Exception as exc:
        logger.debug("open.er-api fetch failed: %s", exc)
        return {}


async def _fetch_gold_api_ounces() -> tuple[float, float]:
    async def _one(url: str) -> float:
        try:
            r = await _get_http().get(url, timeout=7.0)
            if r.status_code == 200:
                return _safe_float((r.json() or {}).get("price"))
        except Exception as exc:
            logger.debug("gold-api fetch failed (%s): %s", url, exc)
        return 0.0

    xau, xag = await asyncio.gather(_one(GOLD_API_XAU_URL), _one(GOLD_API_XAG_URL))
    return xau, xag


async def _fetch_crypto_binance() -> dict[str, dict[str, float]]:
    try:
        symbols = json.dumps(list(_CRYPTO_BINANCE_MAP.values()), separators=(",", ":"))
        resp = await _get_http().get(BINANCE_TICKER_URL, params={"symbols": symbols}, timeout=7.5)
        if resp.status_code != 200:
            return {}
        arr = resp.json()
        if not isinstance(arr, list):
            return {}
        rev = {v: k for k, v in _CRYPTO_BINANCE_MAP.items()}
        out: dict[str, dict[str, float]] = {"USDT": {"usd": 1.0, "chg": 0.0}}
        for item in arr:
            sym = str(item.get("symbol") or "")
            code = rev.get(sym)
            if not code:
                continue
            price = _safe_float(item.get("lastPrice"))
            if price > 0:
                try:
                    chg = float(item.get("priceChangePercent") or 0.0)
                except (TypeError, ValueError):
                    chg = 0.0
                out[code] = {"usd": price, "chg": chg}
        return out
    except Exception as exc:
        logger.debug("Binance vision fetch failed: %s", exc)
        return {}


async def _fetch_crypto_coingecko_pool() -> dict[str, dict[str, float]]:
    """پشتیبان رمزارزها با استخر چرخشی COINGECKO_DEMO_API_KEYS (یا حالت بدون کلید)."""
    global _cg_rr
    ready_keys, _cg_rr = _ordered_pool_keys(COINGECKO_DEMO_API_KEYS, _cg_cooldowns, _cg_rr)
    attempts: list[str] = ready_keys or [""]
    params = {
        "ids": ",".join(_CRYPTO_CG_MAP.keys()),
        "vs_currencies": "usd",
        "include_24hr_change": "true",
    }
    for api_key in attempts:
        try:
            headers = {"x-cg-demo-api-key": api_key} if api_key else {}
            resp = await _get_http().get(COINGECKO_PRICE_URL, params=params, headers=headers, timeout=8.0)
            if resp.status_code in (401, 403, 429):
                if api_key:
                    _cg_cooldowns[api_key] = time.monotonic() + COINGECKO_COOLDOWN_SEC
                continue
            if resp.status_code != 200:
                continue
            data = resp.json()
            if not isinstance(data, dict):
                continue
            out: dict[str, dict[str, float]] = {}
            for cg_id, code in _CRYPTO_CG_MAP.items():
                node = data.get(cg_id)
                if not isinstance(node, dict):
                    continue
                p = _safe_float(node.get("usd"))
                if p > 0:
                    try:
                        chg = float(node.get("usd_24h_change") or 0.0)
                    except (TypeError, ValueError):
                        chg = 0.0
                    out[code] = {"usd": p, "chg": chg}
            if out:
                return out
        except Exception as exc:
            logger.debug("CoinGecko pool fetch failed: %s", exc)
    return {}


async def _fetch_wallex_usdt_toman() -> float:
    try:
        resp = await _get_http().get(WALLEX_MARKETS_URL, timeout=8.0)
        if resp.status_code != 200:
            return 0.0
        symbols = ((resp.json() or {}).get("result") or {}).get("symbols") or {}
        usdt_pair = symbols.get("USDTTMN") or symbols.get("usdt_tmn")
        if not isinstance(usdt_pair, dict):
            return 0.0
        stats = usdt_pair.get("stats") or {}
        last_p = _safe_float(stats.get("lastPrice"))
        if last_p >= 1000:
            return last_p
        bid = _safe_float(stats.get("bidPrice"))
        ask = _safe_float(stats.get("askPrice"))
        if bid >= 1000 and ask >= 1000:
            return (bid + ask) / 2.0
        return 0.0
    except Exception as exc:
        logger.debug("Wallex fetch failed: %s", exc)
        return 0.0


async def _build_live_snapshot(prev_snapshot: dict[str, Any] | None = None) -> dict[str, Any]:
    (
        nav_data,
        tabloo_data,
        baha_data,
        er_rates,
        (xau_usd, xag_usd),
        bin_crypto,
        wallex_usdt,
        manual_usd,
    ) = await asyncio.gather(
        _fetch_navasan_pool(),
        _fetch_tgju_github_json(TABLOO_TOMAN_URL),
        _fetch_baha24_rates(),
        _fetch_open_er_api(),
        _fetch_gold_api_ounces(),
        _fetch_crypto_binance(),
        _fetch_wallex_usdt_toman(),
        get_manual_usd_toman(),
    )

    # پشتیبان دوم فایل‌های استاتیک TGJU (فقط اگر tabloo خالی بود)
    im_data: dict[str, float] = {}
    if not tabloo_data:
        im_data = await _fetch_tgju_github_json(IRAN_MARKET_TOMAN_URL)
        if not im_data:
            im_data = await _fetch_tgju_github_json(TABLOO_POPULAR_URL)

    # ادغام اولویت‌دار بازار آزاد ایران: Navasan -> Tabloo/IranMarket -> Baha24
    ir_market: dict[str, float] = {}
    usd_source = ""
    if nav_data.get("USD", 0) >= 1000:
        usd_source = "navasan"
    elif tabloo_data.get("USD", 0) >= 1000:
        usd_source = "tabloo"
    elif im_data.get("USD", 0) >= 1000:
        usd_source = "iran_market"
    elif baha_data.get("USD", 0) >= 1000:
        usd_source = "baha24"

    for layer in (baha_data, im_data, tabloo_data, nav_data):
        for k, v in layer.items():
            if v > 0:
                ir_market[k] = v

    crypto = dict(bin_crypto)
    if len(crypto) < 5:
        cg_crypto = await _fetch_crypto_coingecko_pool()
        for k, v in cg_crypto.items():
            crypto.setdefault(k, v)
    if "USDT" not in crypto:
        crypto["USDT"] = {"usd": 1.0, "chg": 0.0}

    usd_tmn = ir_market.get("USD", 0.0)
    if usd_tmn < 1000:
        if wallex_usdt >= 1000:
            usd_tmn = wallex_usdt
            usd_source = "wallex"
        elif manual_usd >= 1000:
            usd_tmn = manual_usd
            usd_source = "manual"
        elif prev_snapshot and _safe_float((prev_snapshot.get("tmn") or {}).get("USD")) >= 1000:
            usd_tmn = _safe_float(prev_snapshot["tmn"]["USD"])
            usd_source = "stale_cache"

    if xau_usd <= 0 and prev_snapshot:
        xau_usd = _safe_float(prev_snapshot.get("xau_usd"))
    if xag_usd <= 0 and prev_snapshot:
        xag_usd = _safe_float(prev_snapshot.get("xag_usd"))

    tmn: dict[str, float] = {"TMN": 1.0, "IRR": 0.1}
    if usd_tmn > 0:
        tmn["USD"] = usd_tmn
        tmn["USDT"] = ir_market.get("USDT") or (wallex_usdt if wallex_usdt >= 1000 else usd_tmn)

        for code, per_usd in er_rates.items():
            if code == "USD":
                continue
            if ir_market.get(code, 0) > 0:
                tmn[code] = ir_market[code]
            elif per_usd > 0:
                tmn[code] = usd_tmn / per_usd
        for code in ("EUR", "GBP", "AED", "TRY", "CAD", "CHF", "CNY"):
            if ir_market.get(code, 0) > 0:
                tmn[code] = ir_market[code]

        if xau_usd > 0:
            gram_24_intrinsic = (xau_usd / TROY_OZ_GRAMS) * usd_tmn
            gram_18_intrinsic = gram_24_intrinsic * 0.75
            full_intrinsic = (xau_usd / TROY_OZ_GRAMS) * 8.133 * 0.900 * usd_tmn
            tmn["XAU"] = xau_usd * usd_tmn
            tmn["GOLD24"] = ir_market.get("GOLD24") or gram_24_intrinsic
            tmn["GOLD18"] = ir_market.get("GOLD18") or gram_18_intrinsic
            tmn["MESGHAL"] = ir_market.get("MESGHAL") or (gram_18_intrinsic * 4.3318)
            tmn["EMAMI"] = ir_market.get("EMAMI") or full_intrinsic
            tmn["BAHAR"] = ir_market.get("BAHAR") or full_intrinsic
            tmn["NIM"] = ir_market.get("NIM") or (full_intrinsic / 2.0)
            tmn["ROB"] = ir_market.get("ROB") or (full_intrinsic / 4.0)
            tmn["GERAMI"] = ir_market.get("GERAMI") or ((xau_usd / TROY_OZ_GRAMS) * 1.01 * 0.900 * usd_tmn)
        else:
            for k in ("GOLD18", "GOLD24", "MESGHAL", "EMAMI", "BAHAR", "NIM", "ROB", "GERAMI"):
                if ir_market.get(k, 0) > 0:
                    tmn[k] = ir_market[k]

        if xag_usd > 0:
            tmn["XAG"] = xag_usd * usd_tmn

        for code, info in crypto.items():
            if code == "USDT":
                continue
            p_usd = _safe_float(info.get("usd"))
            if p_usd > 0:
                tmn[code] = p_usd * tmn["USDT"]

    gold_mode = "market" if (ir_market.get("EMAMI", 0) > 0 and ir_market.get("GOLD18", 0) > 0) else "intrinsic"

    return {
        "updated_at": int(time.time()),
        "usd_source": usd_source,
        "gold_mode": gold_mode,
        "xau_usd": xau_usd,
        "xag_usd": xag_usd,
        "tmn": tmn,
        "crypto": crypto,
        "er_rates": er_rates,
    }


async def get_market_snapshot(force_refresh: bool = False) -> dict[str, Any]:
    global _cache_snapshot, _cache_ts
    now = time.monotonic()
    if not force_refresh and _cache_snapshot and (now - _cache_ts) < FX_RAM_TTL_SEC:
        return _cache_snapshot

    async with _get_fetch_lock():
        now = time.monotonic()
        if not force_refresh and _cache_snapshot and (now - _cache_ts) < FX_RAM_TTL_SEC:
            return _cache_snapshot

        prev = _cache_snapshot
        if prev is None and _is_redis_configured():
            ok, raw = await _redis_cmd("GET", FX_SNAPSHOT_KEY)
            if ok and isinstance(raw, str) and raw.strip():
                try:
                    loaded = json.loads(raw)
                    if isinstance(loaded, dict) and loaded.get("tmn"):
                        prev = loaded
                        age = time.time() - float(loaded.get("updated_at") or 0)
                        if not force_refresh and age < FX_REDIS_TTL_SEC:
                            _cache_snapshot = loaded
                            _cache_ts = time.monotonic()
                            return loaded
                except Exception:
                    pass

        snap = await _build_live_snapshot(prev_snapshot=prev)
        if snap.get("usd_source") and len(snap.get("tmn") or {}) > 3:
            _cache_snapshot = snap
            _cache_ts = time.monotonic()
            if _is_redis_configured():
                await _redis_cmd(
                    "SET",
                    FX_SNAPSHOT_KEY,
                    json.dumps(snap, ensure_ascii=False, separators=(",", ":")),
                    "EX",
                    FX_STALE_FALLBACK_SEC,
                )
            return snap

        if prev:
            merged = dict(prev)
            if snap.get("crypto"):
                merged["crypto"] = snap["crypto"]
            if snap.get("xau_usd", 0) > 0:
                merged["xau_usd"] = snap["xau_usd"]
            if snap.get("xag_usd", 0) > 0:
                merged["xag_usd"] = snap["xag_usd"]
            merged["usd_source"] = "stale_cache"
            _cache_snapshot = merged
            _cache_ts = time.monotonic()
            return merged

        _cache_snapshot = snap
        _cache_ts = time.monotonic()
        return snap


# ==============================================================================
# ۲. فرمت‌دهی خوانای اعداد و نمایش ۴ تب شیشه‌ای
# ==============================================================================
def _fmt_tmn_or_irr(amount_tmn: float, unit: str = "tmn") -> str:
    val = amount_tmn * 10.0 if unit == "irr" else amount_tmn
    unit_lbl = "ریال" if unit == "irr" else "تومان"
    if val >= 100:
        return f"{val:,.0f} {unit_lbl}"
    if val >= 1:
        return f"{val:,.2f} {unit_lbl}"
    return f"{val:,.4f} {unit_lbl}"


def _fmt_qty(val: float) -> str:
    if val == int(val) and abs(val) < 1e15:
        return f"{int(val):,}"
    if abs(val) >= 1000:
        return f"{val:,.2f}".rstrip("0").rstrip(".")
    if abs(val) >= 1:
        return f"{val:,.4f}".rstrip("0").rstrip(".")
    return f"{val:,.6f}".rstrip("0").rstrip(".")


def _fmt_usd(val: float) -> str:
    if val >= 1000:
        return f"${val:,.0f}"
    if val >= 1:
        return f"${val:,.2f}"
    return f"${val:,.4f}"


def _fmt_chg(chg: float) -> str:
    if chg > 0.05:
        return f"🟢 +{chg:.1f}%"
    if chg < -0.05:
        return f"🔴 {chg:.1f}%"
    return "⚪ 0.0%"


def _source_badge(snapshot: dict[str, Any]) -> str:
    src = snapshot.get("usd_source") or ""
    clk = _tehran_clock_from_ts(snapshot.get("updated_at") or time.time())
    labels = {
        "navasan": "بازار آزاد تهران (Navasan)",
        "tabloo": "بازار آزاد تهران (TGJU / Tabloo)",
        "iran_market": "بازار آزاد تهران (TGJU / IranMarket)",
        "baha24": "بازار آزاد ایران (Baha24)",
        "wallex": "معادل تتر لحظه‌ای (Wallex)",
        "manual": "نرخ پایه دستی مدیر",
        "stale_cache": "آخرین نرخ ذخیره‌شده",
    }
    lbl = labels.get(src, "نرخ‌های جهانی")
    return f"🕒 آپدیت: <b>{clk}</b> (تهران) | منبع: <i>{lbl}</i>"


def _build_market_keyboard(active_tab: str, unit: str) -> InlineKeyboardMarkup:
    def _tab_btn(code: str, label: str) -> InlineKeyboardButton:
        mark = "• " if active_tab == code else ""
        return InlineKeyboardButton(f"{mark}{label}{' •' if active_tab == code else ''}", callback_data=f"fx:tab:{code}")

    unit_lbl = "🔁 واحد: ریال" if unit == "irr" else "🔁 واحد: تومان"
    return InlineKeyboardMarkup([
        [
            _tab_btn("fiat", "💵 ارزها"),
            _tab_btn("gold", "🪙 طلا و سکه"),
        ],
        [
            _tab_btn("conv", "🧮 تبدیل آزاد"),
            _tab_btn("crypto", "₿ کریپتو"),
        ],
        [
            InlineKeyboardButton(unit_lbl, callback_data=f"fx:unit:{active_tab}"),
            InlineKeyboardButton("🔄 بروزرسانی", callback_data=f"fx:ref:{active_tab}"),
        ],
        [InlineKeyboardButton("🏠 منوی اصلی", callback_data="mn:home")],
    ])


def render_market_view(
    snapshot: dict[str, Any],
    tab: str = "fiat",
    unit: str = "tmn",
) -> tuple[str, InlineKeyboardMarkup]:
    t_norm = tab if tab in ("fiat", "gold", "crypto", "conv") else "fiat"
    u_norm = "irr" if unit == "irr" else "tmn"
    tmn = snapshot.get("tmn") or {}
    crypto = snapshot.get("crypto") or {}
    has_tmn = _safe_float(tmn.get("USD")) > 0

    lines: list[str] = []

    if t_norm == "fiat":
        lines.append("💵 <b>نرخ لحظه‌ای ارزهای پرکاربرد</b>\n")
        if has_tmn:
            for code in ("USD", "EUR", "GBP", "AED", "TRY", "USDT", "CAD", "CNY"):
                v = _safe_float(tmn.get(code))
                if v > 0:
                    em, name = ASSET_META[code]
                    lines.append(f"{em} <b>{name}:</b> {_fmt_tmn_or_irr(v, u_norm)}")
        else:
            lines.append("⚠️ نرخ پایه تومان در حال حاضر از سرور در دسترس نیست (نرخ‌های جهانی نسبت به دلار):")
            er = snapshot.get("er_rates") or {}
            for code in ("EUR", "GBP", "AED", "TRY", "CAD", "CNY"):
                r = _safe_float(er.get(code))
                if r > 0:
                    em, name = ASSET_META[code]
                    lines.append(f"{em} <b>1 {name}</b> = ${1.0 / r:,.3f}")

    elif t_norm == "gold":
        gold_mode = snapshot.get("gold_mode") or "intrinsic"
        title_note = " (بازار آزاد)" if gold_mode == "market" else " (ارزش ذاتی بدون حباب)"
        lines.append(f"🪙 <b>قیمت طلا و سکه{title_note}</b>\n")
        xau = _safe_float(snapshot.get("xau_usd"))
        xag = _safe_float(snapshot.get("xag_usd"))
        if xau > 0:
            lines.append(f"🌐 <b>اونس جهانی طلا:</b> {_fmt_usd(xau)}")
        if xag > 0:
            lines.append(f"🥈 <b>اونس جهانی نقره:</b> {_fmt_usd(xag)}")
        if has_tmn:
            lines.append("")
            for code in ("GOLD18", "GOLD24", "MESGHAL", "EMAMI", "BAHAR", "NIM", "ROB", "GERAMI"):
                v = _safe_float(tmn.get(code))
                if v > 0:
                    em, name = ASSET_META[code]
                    lines.append(f"{em} <b>{name}:</b> {_fmt_tmn_or_irr(v, u_norm)}")
            if gold_mode != "market":
                lines.append("\n<i>ℹ️ قیمت‌های ریالی بالا ارزش ذاتی محاسبه‌شده از اونس جهانی هستند و حباب بازار را شامل نمی‌شوند.</i>")
        else:
            lines.append("\n⚠️ نرخ پایه تومان فعلاً در دسترس نیست؛ برای ثبت دستی از /admin استفاده کنید.")

    elif t_norm == "crypto":
        lines.append("₿ <b>قیمت لحظه‌ای رمزارزها</b>\n")
        for code in ("BTC", "ETH", "SOL", "TON", "TRX", "BNB", "XRP", "DOGE", "ADA", "USDT"):
            info = crypto.get(code)
            if not isinstance(info, dict):
                continue
            p_usd = _safe_float(info.get("usd"))
            if p_usd <= 0:
                continue
            em, name = ASSET_META[code]
            chg = float(info.get("chg") or 0.0)
            p_tmn = _safe_float(tmn.get(code))
            tmn_part = f"\n   └ {_fmt_tmn_or_irr(p_tmn, u_norm)}" if p_tmn > 0 else ""
            if code == "USDT":
                lines.append(f"{em} <b>{name}:</b> {_fmt_tmn_or_irr(p_tmn, u_norm) if p_tmn > 0 else '$1.00'}")
            else:
                lines.append(f"{em} <b>{name}:</b> {_fmt_usd(p_usd)}  {_fmt_chg(chg)}{tmn_part}")

    else:
        lines.append("🧮 <b>مبدل هوشمند ارز، طلا، سکه و کریپتو</b>\n")
        lines.append("کافیه فقط مقدار و اسم دارایی را بفرستی؛ همین‌جا آنی تبدیل می‌کنم:")
        lines.append("• <code>100 دلار</code>")
        lines.append("• <code>2.5 گرم طلا 18</code>")
        lines.append("• <code>2 سکه امامی به دلار</code>")
        lines.append("• <code>0.05 بیت کوین</code>")
        lines.append("• <code>500 تون به تومان</code>")
        lines.append("• <code>10 میلیون تومان به یورو</code>")
        lines.append("• <code>250 درهم به لیر</code>")

    lines.append("")
    lines.append(_source_badge(snapshot))
    if t_norm != "conv":
        lines.append("💡 <i>می‌تونی مستقیم بنویسی مثلاً «100 دلار» یا «2 سکه» تا همون لحظه تبدیل کنم.</i>")

    return "\n".join(lines), _build_market_keyboard(t_norm, u_norm)


# ==============================================================================
# ۳. پارسر آزاد فارسی/انگلیسی و مبدل دوطرفه بدون مصرف LLM
# ==============================================================================
def _normalize_query_text(text: str) -> str:
    s = (text or "").translate(_DIGIT_TRANS).lower()
    s = s.replace("ي", "ی").replace("ك", "ک").replace("ۀ", "ه").replace("ة", "ه").replace("\u200c", " ")
    s = re.sub(r"[؟?!،؛«»\"'()]+", " ", s)
    s = re.sub(r"\s+", " ", s).strip()
    return s


def _alias_matches_at(text: str, alias: str) -> re.Match[str] | None:
    if alias in ("$", "€", "£", "₺"):
        return re.search(re.escape(alias), text)
    if re.search(r"[a-z]", alias):
        return re.search(rf"(?<![a-z0-9]){re.escape(alias)}(?![a-z0-9])", text)
    return re.search(rf"(?<![\u0600-\u06ffa-z0-9]){re.escape(alias)}(?![\u0600-\u06ffa-z0-9])", text)


def _extract_amount(masked_text: str) -> float:
    m = re.search(r"(\d[\d,]*(?:[./]\d+)?)", masked_text)
    if not m:
        return 1.0
    raw_num = m.group(1).replace(",", "").replace("/", ".")
    try:
        val = float(raw_num)
    except ValueError:
        return 1.0
    if val <= 0:
        return 1.0

    tail = masked_text[m.end() : m.end() + 18]
    if re.search(r"^\s*(?:میلیارد|ملیارد|billion|(?<![a-z])b(?![a-z]))", tail):
        val *= 1_000_000_000
    elif re.search(r"^\s*(?:میلیون|ملیون|میل|million|(?<![a-z])m(?![a-z]))", tail):
        val *= 1_000_000
    elif re.search(r"^\s*(?:هزار|thousand|(?<![a-z])k(?![a-z]))", tail):
        val *= 1_000
    return val


def parse_currency_query(raw_text: str) -> tuple[float, str, str] | None:
    norm = _normalize_query_text(raw_text)
    if not norm or len(norm) > 120:
        return None

    masked = norm
    hits: list[tuple[int, str]] = []
    for alias, code in _SORTED_ALIASES:
        while True:
            m = _alias_matches_at(masked, alias)
            if not m:
                break
            hits.append((m.start(), code))
            pad = " " * (m.end() - m.start())
            masked = masked[: m.start()] + pad + masked[m.end() :]

    if not hits:
        return None

    hits.sort(key=lambda x: x[0])
    ordered_codes: list[str] = []
    for _, code in hits:
        if not ordered_codes or ordered_codes[-1] != code:
            ordered_codes.append(code)

    amount = _extract_amount(masked)
    src = ordered_codes[0]
    if len(ordered_codes) >= 2 and ordered_codes[1] != src:
        dst = ordered_codes[1]
    else:
        dst = "USD" if src in ("TMN", "IRR") else "TMN"
    return amount, src, dst


def render_conversion_result(
    amount: float,
    src: str,
    dst: str,
    snapshot: dict[str, Any],
    unit: str = "tmn",
) -> tuple[str, InlineKeyboardMarkup]:
    u_norm = "irr" if unit == "irr" else "tmn"
    tmn = snapshot.get("tmn") or {}
    crypto = snapshot.get("crypto") or {}
    er = snapshot.get("er_rates") or {}

    def _to_usd(code: str) -> float:
        if code in ("USD", "USDT"):
            return 1.0
        if code in crypto and _safe_float(crypto[code].get("usd")) > 0:
            return _safe_float(crypto[code]["usd"])
        if code == "XAU":
            return _safe_float(snapshot.get("xau_usd"))
        if code == "XAG":
            return _safe_float(snapshot.get("xag_usd"))
        if code in er and _safe_float(er[code]) > 0:
            return 1.0 / _safe_float(er[code])
        return 0.0

    result_val = 0.0
    unit_rate = 0.0
    src_tmn = _safe_float(tmn.get(src))
    dst_tmn = _safe_float(tmn.get(dst))

    if src_tmn > 0 and dst_tmn > 0:
        unit_rate = src_tmn / dst_tmn
        result_val = amount * unit_rate
    else:
        su, du = _to_usd(src), _to_usd(dst)
        if su > 0 and du > 0:
            unit_rate = su / du
            result_val = amount * unit_rate
        else:
            return (
                "⚠️ نرخ پایه تومان در حال حاضر در دسترس نیست؛ لطفاً کمی بعد دوباره امتحان کن یا یک تبدیل دلاری (مثل <code>100 دلار به یورو</code>) بزن.",
                _build_market_keyboard("conv", u_norm),
            )

    s_em, s_name = ASSET_META.get(src, ("", src))
    d_em, d_name = ASSET_META.get(dst, ("", dst))

    if dst in ("TMN", "IRR"):
        res_str = f"{result_val:,.0f} {d_name}" if result_val >= 10 else f"{result_val:,.2f} {d_name}"
        rate_str = f"{unit_rate:,.0f} {d_name}" if unit_rate >= 10 else f"{unit_rate:,.2f} {d_name}"
    else:
        res_str = f"{_fmt_qty(result_val)} {d_name}"
        rate_str = f"{_fmt_qty(unit_rate)} {d_name}"

    lines = [
        "💱 <b>نتیجه تبدیل لحظه‌ای</b>\n",
        f"{s_em} <b>{_fmt_qty(amount)} {html.escape(s_name)}</b>",
        f"🟰  <b>{html.escape(res_str)}</b> {d_em}\n",
        f"• نرخ پایه: <code>1 {s_name} = {rate_str}</code>",
    ]

    su = _to_usd(src)
    if su > 0 and dst in ("TMN", "IRR") and src not in ("USD", "USDT"):
        lines.append(f"• معادل جهانی: <code>{_fmt_usd(amount * su)}</code>")

    if src in ("GOLD18", "GOLD24", "MESGHAL", "EMAMI", "BAHAR", "NIM", "ROB", "GERAMI") and snapshot.get("gold_mode") != "market":
        lines.append("<i>ℹ️ بر اساس ارزش ذاتی اونس جهانی (بدون حباب بازار)</i>")

    lines.append("")
    lines.append(_source_badge(snapshot))

    amt_tok = f"{amount:.10g}"
    cur_unit = "irr" if dst == "IRR" else ("tmn" if dst == "TMN" else u_norm)
    ref_cb = f"fx:cr:{cur_unit}:{src}:{dst}:{amt_tok}"
    if len(ref_cb) > 64:
        ref_cb = "fx:ref:conv"

    top_row: list[InlineKeyboardButton] = []
    if dst in ("TMN", "IRR"):
        next_unit = "tmn" if dst == "IRR" else "irr"
        next_dst = "TMN" if dst == "IRR" else "IRR"
        unit_lbl = "🔁 نمایش به تومان" if dst == "IRR" else "🔁 نمایش به ریال"
        unit_cb = f"fx:cu:{next_unit}:{src}:{next_dst}:{amt_tok}"
        if len(unit_cb) <= 64:
            top_row.append(InlineKeyboardButton(unit_lbl, callback_data=unit_cb))
    top_row.append(InlineKeyboardButton("🔄 بروزرسانی نرخ", callback_data=ref_cb))

    kb = InlineKeyboardMarkup([
        top_row,
        [
            InlineKeyboardButton("💵 تابلو ارزها", callback_data="fx:tab:fiat"),
            InlineKeyboardButton("🪙 طلا و سکه", callback_data="fx:tab:gold"),
            InlineKeyboardButton("₿ کریپتو", callback_data="fx:tab:crypto"),
        ],
        [InlineKeyboardButton("🏠 منوی اصلی", callback_data="mn:home")],
    ])
    return "\n".join(lines), kb


def convert_asset_text(
    raw_text: str,
    snapshot: dict[str, Any],
    unit: str = "tmn",
) -> tuple[str | None, InlineKeyboardMarkup | None]:
    parsed = parse_currency_query(raw_text)
    if not parsed:
        return None, None

    amount, src, dst = parsed
    u_norm = "irr" if unit == "irr" else "tmn"
    if dst == "TMN" and u_norm == "irr" and "توم" not in raw_text:
        dst = "IRR"

    return render_conversion_result(amount, src, dst, snapshot, unit=u_norm)


# ==============================================================================
# ۴. تشخیص خودکار نرخ و تبدیل ارز/طلا/کریپتو در چت عادی
# ==============================================================================
_CHAT_FX_INTENT_RE = re.compile(
    r"(?:قیمت|نرخ|مظنه|چند\s*(?:تومن|تومان|ریال|دلار|یورو)|چنده|چند\s*است|چقدره|چقدر\s*میشه|چقد\s*میشه|معادل|تبدیل)",
    re.IGNORECASE,
)
_CHAT_FX_OVERVIEW_MAP: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"^(?:قیمت|نرخ|تابلو)\s*(?:لحظه\s*ای\s*)?(?:ارزها|ارز|دلار\s*و\s*ارز)$"), "fiat"),
    (re.compile(r"^(?:قیمت|نرخ|تابلو)\s*(?:لحظه\s*ای\s*)?(?:طلا\s*و\s*سکه|طلا|سکه)$"), "gold"),
    (re.compile(r"^(?:قیمت|نرخ|تابلو)\s*(?:لحظه\s*ای\s*)?(?:ارز\s*دیجیتال|ارزهای\s*دیجیتال|کریپتو|رمزارزها?)$"), "crypto"),
)
# کلماتی که به‌تنهایی ممکن است در جملات عادی بیایند (مثل «یک بیت شعر» یا «پایتخت عراق»)
_AMBIGUOUS_SINGLE_ALIASES: set[str] = {
    "بیت", "تون", "گرمی", "ین", "چین", "عراق", "کانادا", "استرالیا",
    "عربستان", "کویت", "قطر", "عمان", "امامی", "بهار", "نیم", "ربع",
    "دوج", "اتر", "نقره", "طلا", "طلای", "سکه",
}
_CHAT_FX_FILLER_RE = re.compile(
    r"\b(?:قیمت|نرخ|مظنه|لحظه|ای|الان|امروز|روز|بازار|آزاد|چند|چنده|چقد|چقدر|میشه|میشود|است|هست|"
    r"یک|یه|تومان|تومانه|تومن|تومنه|تومنی|ریال|ریاله|به|در|تبدیل|معادل|حساب|کن|بگو|لطفا|لطفاً|"
    r"میلیارد|ملیارد|میلیون|ملیون|میل|هزار|billion|million|thousand)\b",
    re.IGNORECASE,
)


def detect_chat_currency_query(raw_text: str) -> tuple[str, str] | None:
    """
    تشخیص دقیق و بدون خطای سؤالات نرخ/تبدیل ارز، طلا و کریپتو در چت عادی:
    - خروجی ("tab", "fiat"|"gold"|"crypto") یا ("convert", raw_text) یا None
    """
    norm = _normalize_query_text(raw_text)
    if not norm or len(norm) > 90 or "\n" in (raw_text or ""):
        return None

    for pat, tab_name in _CHAT_FX_OVERVIEW_MAP:
        if pat.fullmatch(norm):
            return "tab", tab_name

    masked = norm
    matched_aliases: list[tuple[str, str]] = []
    for alias, code in _SORTED_ALIASES:
        while True:
            m = _alias_matches_at(masked, alias)
            if not m:
                break
            matched_aliases.append((alias, code))
            masked = masked[: m.start()] + (" " * (m.end() - m.start())) + masked[m.end() :]

    if not matched_aliases:
        return None

    # اگر فقط تومان/ریال بدون هیچ دارایی دیگری باشد، درخواست تبدیل نیست
    codes = {c for _, c in matched_aliases}
    if codes <= {"TMN", "IRR"}:
        return None

    has_number = bool(re.search(r"\d", masked))
    has_price_intent = bool(_CHAT_FX_INTENT_RE.search(norm))
    has_clear_alias = any(alias not in _AMBIGUOUS_SINGLE_ALIASES for alias, _ in matched_aliases)

    rem = re.sub(r"\d[\d,]*(?:[./]\d+)?", " ", masked)
    rem = _CHAT_FX_FILLER_RE.sub(" ", rem)
    rem = re.sub(r"[^\w\u0600-\u06ff]+", "", rem).strip()

    # حالت ۱: عبارت کوتاه و خالص تبدیل (مثل «۳ دلار»، «۳ دلار چند تومن میشه؟»، «یک دلار چند تومانه»، «2 سکه امامی»)
    if rem == "" and (has_price_intent or (has_number and has_clear_alias)):
        return "convert", raw_text

    # حالت ۲: جمله دارای نیت صریح قیمت/تبدیل با نام دارایی غیرمبهم (مثل «قیمت دلار امروز چنده؟»، «نرخ بیت کوین الان»)
    if has_price_intent and has_clear_alias and len(rem) <= 6:
        return "convert", raw_text

    return None
