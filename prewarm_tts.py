"""
Demand-Driven & Seed TTS Pre-Warm Script for @AIOctabot.
- Uses services.audio.generate_persian_voice & build_tts_cache_key verbatim (MP3 quality preserved).
- Automatically matches services.audio function signatures (with or without latency parameter).
- Safe Telegram upload rate limiting (default 3.2s gap) + 429 RetryAfter handling.
- Full resume support: skips already cached keys in Redis.
- 100% English logs for clean GitHub Actions output.
"""

from __future__ import annotations

import asyncio
import inspect
import io
import logging
import os
import time
from typing import Any

import httpx

from config import FISH_AUDIO_API_KEYS, TELEGRAM_BOT_TOKEN, clean_env
from services.audio import (
    build_tts_cache_key,
    close_audio_http,
    generate_persian_voice,
)
from services.qa_cache import (
    close_qa_cache_http,
    get_all_qa_items,
    get_dynamic_demand_items,
)
from services.storage import (
    close_storage_http,
    ensure_tts_latency_loaded,
    get_tts_cache_file_id,
    save_tts_cache_file_id,
)
from services.voices import (
    close_voices_http,
    ensure_voices_loaded,
    get_visible_catalog,
    get_voice_usage_count,
)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s",
)
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)
log = logging.getLogger("octa.prewarm_tts")

ARCHIVE_CH = (
    clean_env("TTS_ARCHIVE_CHANNEL_ID")
    or clean_env("MUSIC_ARCHIVE_CHANNEL_ID")
    or clean_env("BRIDGE_CHANNEL_ID")
)
MAX_NEW_PER_RUN = max(1, min(int(os.getenv("PREWARM_MAX_NEW", "40") or "40"), 2000))
TOP_VOICES_LIMIT = max(1, min(int(os.getenv("PREWARM_TOP_VOICES", "4") or "4"), 12))
UPLOAD_DELAY_SEC = max(1.5, float(os.getenv("PREWARM_DELAY_SEC", "3.2") or "3.2"))
DRY_RUN = os.getenv("PREWARM_DRY_RUN", "").strip().lower() in ("1", "true", "yes")

_CACHE_KEY_ACCEPTS_LATENCY = "latency" in inspect.signature(build_tts_cache_key).parameters
_GEN_VOICE_ACCEPTS_LATENCY = "latency" in inspect.signature(generate_persian_voice).parameters


def _select_target_voices(limit: int) -> list[dict[str, Any]]:
    visible = get_visible_catalog()
    if not visible:
        return []
    ranked = sorted(
        enumerate(visible),
        key=lambda pair: (
            -get_voice_usage_count(pair[1]["key"]),
            0 if pair[1].get("default") else 1,
            pair[0],
        ),
    )
    return [v for _, v in ranked[:limit]]


async def _upload_voice_to_archive(
    client: httpx.AsyncClient,
    ogg_bytes: bytes,
    caption: str,
) -> str | None:
    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendVoice"
    for attempt in range(3):
        try:
            resp = await client.post(
                url,
                data={
                    "chat_id": str(ARCHIVE_CH),
                    "caption": caption[:200],
                    "disable_notification": "true",
                },
                files={"voice": ("tts.ogg", io.BytesIO(ogg_bytes), "audio/ogg")},
                timeout=60.0,
            )
            data = resp.json()
            if isinstance(data, dict) and data.get("ok"):
                return str(((data.get("result") or {}).get("voice") or {}).get("file_id") or "") or None
            err_code = int((data or {}).get("error_code") or 0)
            if err_code == 429:
                wait_s = int(((data or {}).get("parameters") or {}).get("retry_after") or 10) + 2
                log.warning("Telegram FloodWait: sleeping %ds...", wait_s)
                await asyncio.sleep(wait_s)
                continue
            log.warning("sendVoice failed: %s", (data or {}).get("description"))
            return None
        except Exception as exc:
            log.warning("Upload attempt %d failed: %s", attempt + 1, exc)
            await asyncio.sleep(2.0)
    return None


async def main() -> None:
    if not TELEGRAM_BOT_TOKEN or not ARCHIVE_CH:
        log.error("Missing TELEGRAM_BOT_TOKEN or TTS_ARCHIVE_CHANNEL_ID / MUSIC_ARCHIVE_CHANNEL_ID")
        raise SystemExit(1)
    if not FISH_AUDIO_API_KEYS:
        log.error("Missing FISH_AUDIO_API_KEYS")
        raise SystemExit(1)

    t0 = time.monotonic()
    try:
        await ensure_voices_loaded()
        latency = await ensure_tts_latency_loaded()
        voices = _select_target_voices(TOP_VOICES_LIMIT)
        if not voices:
            log.error("No visible voices found in catalog")
            raise SystemExit(1)

        seed_items = get_all_qa_items()
        dyn_items = await get_dynamic_demand_items(limit=150)

        # ادغام بدون تکرار: اول پاسخ‌های پرتقاضای واقعی کاربران، سپس بسته seed
        seen_ans: set[str] = set()
        queue_items: list[dict[str, Any]] = []
        for it in dyn_items + seed_items:
            ans = str(it.get("a") or "").strip()
            if not ans or ans in seen_ans:
                continue
            seen_ans.add(ans)
            queue_items.append(it)

        log.info(
            "=== Octa TTS Pre-Warm Started | items=%d | voices=%d (%s) | latency=%s | max_new=%d | dry_run=%s ===",
            len(queue_items),
            len(voices),
            ",".join(v["key"] for v in voices),
            latency,
            MAX_NEW_PER_RUN,
            DRY_RUN,
        )

        generated = 0
        skipped_cached = 0
        failed = 0
        stop_all = False

        async with httpx.AsyncClient(timeout=httpx.Timeout(60.0, connect=10.0)) as client:
            for item in queue_items:
                if stop_all or generated >= MAX_NEW_PER_RUN:
                    break
                ans_text = str(item["a"]).strip()
                item_id = str(item.get("id") or "qa")

                for v in voices:
                    if generated >= MAX_NEW_PER_RUN:
                        break

                    ckey_kwargs: dict[str, Any] = {
                        "gender": v["gender"],
                        "voice_id": v.get("reference_id", ""),
                    }
                    if _CACHE_KEY_ACCEPTS_LATENCY:
                        ckey_kwargs["latency"] = latency

                    ckey = build_tts_cache_key(ans_text, **ckey_kwargs)
                    if not ckey:
                        continue

                    existing = await get_tts_cache_file_id(ckey)
                    if existing:
                        skipped_cached += 1
                        continue

                    if DRY_RUN:
                        log.info("[DRY-RUN] Would generate item=%s voice=%s key=%s", item_id, v["key"], ckey)
                        generated += 1
                        continue

                    try:
                        gen_kwargs: dict[str, Any] = {
                            "gender": v["gender"],
                            "voice_id": v.get("reference_id", ""),
                        }
                        if _GEN_VOICE_ACCEPTS_LATENCY:
                            gen_kwargs["latency"] = latency

                        ogg_bytes, engine = await generate_persian_voice(ans_text, **gen_kwargs)
                    except Exception as exc:
                        failed += 1
                        err_s = str(exc)
                        log.warning("TTS failed item=%s voice=%s: %s", item_id, v["key"], err_s[:140])
                        if "Cooldown" in err_s or "استراحت" in err_s:
                            log.error("All Fish Audio accounts entered cooldown; stopping run cleanly.")
                            stop_all = True
                            break
                        continue

                    fid = await _upload_voice_to_archive(
                        client,
                        ogg_bytes,
                        caption=f"tts:{item_id}:{v['key']}",
                    )
                    if not fid:
                        failed += 1
                        continue

                    await save_tts_cache_file_id(ckey, fid)
                    generated += 1
                    log.info(
                        "[#%d/%d] Cached item=%s voice=%s via %s",
                        generated,
                        MAX_NEW_PER_RUN,
                        item_id,
                        v["key"],
                        engine,
                    )
                    await asyncio.sleep(UPLOAD_DELAY_SEC)

        log.info(
            "=== Finished in %.1fs | generated=%d | skipped_cached=%d | failed=%d ===",
            time.monotonic() - t0,
            generated,
            skipped_cached,
            failed,
        )
    finally:
        await asyncio.gather(
            close_audio_http(),
            close_voices_http(),
            close_storage_http(),
            close_qa_cache_http(),
            return_exceptions=True,
        )


if __name__ == "__main__":
    asyncio.run(main())
