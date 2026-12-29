import asyncio
import json
import logging
import time
from collections import OrderedDict
from typing import Any

import httpx

from config import clean_env

logger = logging.getLogger(__name__)

UPSTASH_URL = clean_env("UPSTASH_REDIS_REST_URL").rstrip("/")
UPSTASH_TOKEN = clean_env("UPSTASH_REDIS_REST_TOKEN")

STATE_KEY_PREFIX = "octa:ustate:"
DEFAULT_STATE_TTL = 1800  # 30 دقیقه
MAX_MEM_STATES = 5000

_mem_states: OrderedDict[int, tuple[dict[str, Any], float]] = OrderedDict()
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
            limits=httpx.Limits(max_keepalive_connections=8, max_connections=16),
        )
        _http_loop_id = loop_id
    return _http


async def close_user_state_http() -> None:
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
    for attempt in range(2):
        try:
            resp = await _get_http().post(UPSTASH_URL, headers=headers, json=list(args))
            if resp.status_code >= 500 and attempt == 0:
                await asyncio.sleep(0.12)
                continue
            if resp.status_code == 200:
                data = resp.json()
                if isinstance(data, dict) and not data.get("error"):
                    return True, data.get("result")
            return False, None
        except Exception as exc:
            if attempt == 0:
                await asyncio.sleep(0.12)
                continue
            logger.debug("UserState Redis error (%s): %s", args[0] if args else "?", exc)
            return False, None
    return False, None


def _put_mem(user_id: int, state: dict[str, Any], ttl: int) -> None:
    _mem_states[user_id] = (dict(state), time.monotonic() + max(60, ttl))
    _mem_states.move_to_end(user_id)
    while len(_mem_states) > MAX_MEM_STATES:
        _mem_states.popitem(last=False)


def _get_mem(user_id: int) -> dict[str, Any] | None:
    item = _mem_states.get(user_id)
    if not item:
        return None
    state, exp = item
    if time.monotonic() >= exp:
        _mem_states.pop(user_id, None)
        return None
    _mem_states.move_to_end(user_id)
    return dict(state)


async def get_user_state(user_id: int) -> dict[str, Any] | None:
    if not user_id:
        return None
    cached = _get_mem(user_id)
    if cached is not None:
        return cached
    if not _is_redis_configured():
        return None

    ok, raw = await _redis_cmd("GET", f"{STATE_KEY_PREFIX}{user_id}")
    if not ok or not isinstance(raw, str) or not raw.strip():
        return None
    try:
        parsed = json.loads(raw)
        if isinstance(parsed, dict) and parsed.get("mode"):
            _put_mem(user_id, parsed, DEFAULT_STATE_TTL)
            return dict(parsed)
    except Exception:
        pass
    return None


async def set_user_state(
    user_id: int,
    mode: str,
    meta: dict[str, Any] | None = None,
    ttl: int = DEFAULT_STATE_TTL,
) -> dict[str, Any]:
    state: dict[str, Any] = {
        "mode": (mode or "").strip(),
        "meta": dict(meta or {}),
        "ts": int(time.time()),
    }
    if not user_id or not state["mode"]:
        return state
    _put_mem(user_id, state, ttl)
    if _is_redis_configured():
        await _redis_cmd(
            "SET",
            f"{STATE_KEY_PREFIX}{user_id}",
            json.dumps(state, ensure_ascii=False, separators=(",", ":")),
            "EX",
            int(max(60, ttl)),
        )
    return state


async def clear_user_state(user_id: int) -> None:
    if not user_id:
        return
    _mem_states.pop(user_id, None)
    if _is_redis_configured():
        await _redis_cmd("DEL", f"{STATE_KEY_PREFIX}{user_id}")
