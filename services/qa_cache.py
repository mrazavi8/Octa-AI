import asyncio
import hashlib
import json
import logging
import os
import re
from typing import Any

import httpx

from config import clean_env

logger = logging.getLogger(__name__)

UPSTASH_URL = clean_env("UPSTASH_REDIS_REST_URL").rstrip("/")
UPSTASH_TOKEN = clean_env("UPSTASH_REDIS_REST_TOKEN")

QA_DEMAND_HASH_KEY = "octa:qa_demand"
QA_DYNAMIC_MAP_KEY = "octa:qa_dyn_items"
MAX_DYNAMIC_ITEMS = 500
DEMAND_PROMOTE_THRESHOLD = 2

_SEED_PATH = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    "data",
    "seed_qa_fa.json",
)

_STRIP_RE = re.compile(r"[؟?!.,،؛:…~_\-()\[\]«»\"'❤️🙏👋😊🌹🔥👍👌✨🎉]+")
_loaded: bool = False
_items: list[dict[str, Any]] = []
_lookup_map: dict[str, dict[str, Any]] = {}
_http: httpx.AsyncClient | None = None
_http_loop_id: int | None = None


def _is_redis_configured() -> bool:
    return bool(UPSTASH_URL and UPSTASH_TOKEN)


def _get_http() -> httpx.AsyncClient:
    global _http, _http_loop_id
    loop_id = id(asyncio.get_running_loop())
    if _http is None or _http.is_closed or _http_loop_id != loop_id:
        _http = httpx.AsyncClient(
            timeout=httpx.Timeout(6.0, connect=3.0),
            limits=httpx.Limits(max_keepalive_connections=6, max_connections=12),
        )
        _http_loop_id = loop_id
    return _http


async def close_qa_cache_http() -> None:
    global _http, _http_loop_id
    if _http and not _http.is_closed:
        try:
            await _http.aclose()
        except Exception:
            pass
    _http = None
    _http_loop_id = None


async def _redis_cmd(*args: Any) -> tuple[bool, Any]:
    if not _is_redis_configured():
        return False, None
    headers = {
        "Authorization": f"Bearer {UPSTASH_TOKEN}",
        "Content-Type": "application/json",
    }
    try:
        resp = await _get_http().post(UPSTASH_URL, headers=headers, json=list(args))
        if resp.status_code == 200:
            data = resp.json()
            if isinstance(data, dict) and not data.get("error"):
                return True, data.get("result")
    except Exception as exc:
        logger.debug("QA Cache Redis error: %s", exc)
    return False, None


def normalize_qa_text(text: str) -> str:
    s = (text or "").strip().lower()
    s = (
        s.replace("ي", "ی")
        .replace("ى", "ی")
        .replace("ك", "ک")
        .replace("ۀ", "ه")
        .replace("ة", "ه")
        .replace("\u200c", " ")
    )
    s = _STRIP_RE.sub(" ", s)
    return re.sub(r"\s+", " ", s).strip()


def load_qa_seed(force: bool = False) -> int:
    global _loaded, _items, _lookup_map
    if _loaded and not force:
        return len(_items)

    _items = []
    _lookup_map = {}
    if not os.path.exists(_SEED_PATH):
        _loaded = True
        return 0

    try:
        with open(_SEED_PATH, "r", encoding="utf-8") as f:
            raw = json.load(f)
        entries = raw if isinstance(raw, list) else (raw.get("items") if isinstance(raw, dict) else [])
        if not isinstance(entries, list):
            entries = []

        for idx, entry in enumerate(entries, start=1):
            if not isinstance(entry, dict):
                continue
            q = str(entry.get("q") or "").strip()
            a = str(entry.get("a") or "").strip()
            if not q or not a:
                continue
            aliases = entry.get("aliases") if isinstance(entry.get("aliases"), list) else []
            item = {
                "id": str(entry.get("id") or f"qa_{idx}"),
                "category": str(entry.get("category") or "general"),
                "q": q,
                "a": a,
                "aliases": [str(x).strip() for x in aliases if str(x).strip()],
            }
            _items.append(item)
            for variant in [q] + item["aliases"]:
                norm = normalize_qa_text(variant)
                if norm and norm not in _lookup_map:
                    _lookup_map[norm] = item

        logger.info("Canonical QA cache loaded (%d items, %d triggers).", len(_items), len(_lookup_map))
    except Exception as exc:
        logger.warning("Failed to load QA seed (%s): %s", _SEED_PATH, exc)
    _loaded = True
    return len(_items)


def lookup_canonical_qa(user_text: str) -> dict[str, Any] | None:
    """جستجوی آنی (0ms در RAM و صفر مصرف Redis) برای تطابق دقیق پرامپت‌های پرکاربرد."""
    if not _loaded:
        load_qa_seed()
    norm = normalize_qa_text(user_text)
    if not norm or len(norm) > 120:
        return None
    hit = _lookup_map.get(norm)
    return dict(hit) if hit else None


def get_all_qa_items() -> list[dict[str, Any]]:
    if not _loaded:
        load_qa_seed()
    return list(_items)


def get_qa_cache_status() -> str:
    if not _loaded:
        load_qa_seed()
    return f"✅ فعال ({len(_items)} پاسخ استاندارد | {len(_lookup_map)} عبارت ماشه)"


async def record_tts_demand(answer_text: str, prompt_text: str = "") -> None:
    """
    ثبت تقاضای واقعی کاربران برای تبدیل یک پاسخ به ویس:
    اگر یک پاسخ کوتاه/متوسط حداقل ۲ بار درخواست ویس بگیرد، در صف پیش‌گرم شبانه قرار می‌گیرد.
    """
    if not _is_redis_configured():
        return
    clean_ans = (answer_text or "").strip()
    if not clean_ans or len(clean_ans) < 10 or len(clean_ans) > 650:
        return
    norm_ans = normalize_qa_text(clean_ans)
    if not norm_ans:
        return
    digest = hashlib.sha256(norm_ans.encode("utf-8")).hexdigest()[:14]

    ok, cnt_raw = await _redis_cmd("HINCRBY", QA_DEMAND_HASH_KEY, digest, "1")
    if not ok:
        return
    try:
        count = int(cnt_raw or 0)
    except (TypeError, ValueError):
        return

    if count >= DEMAND_PROMOTE_THRESHOLD:
        ok_len, cur_len = await _redis_cmd("HLEN", QA_DYNAMIC_MAP_KEY)
        if ok_len and isinstance(cur_len, int) and cur_len >= MAX_DYNAMIC_ITEMS:
            return
        payload = json.dumps(
            {
                "id": f"dyn_{digest}",
                "q": (prompt_text or "")[:120],
                "a": clean_ans,
                "count": count,
            },
            ensure_ascii=False,
            separators=(",", ":"),
        )
        await _redis_cmd("HSET", QA_DYNAMIC_MAP_KEY, digest, payload)


async def get_dynamic_demand_items(limit: int = 100) -> list[dict[str, Any]]:
    """دریافت پرتقاضاترین پاسخ‌های واقعی کاربران برای اسکریپت prewarm_tts.py."""
    ok, raw = await _redis_cmd("HGETALL", QA_DYNAMIC_MAP_KEY)
    if not ok or not isinstance(raw, list) or len(raw) < 2:
        return []
    parsed: list[dict[str, Any]] = []
    for i in range(0, len(raw) - 1, 2):
        try:
            obj = json.loads(str(raw[i + 1]))
            if isinstance(obj, dict) and obj.get("a"):
                parsed.append(obj)
        except Exception:
            continue
    parsed.sort(key=lambda x: int(x.get("count") or 0), reverse=True)
    return parsed[:limit]
