import asyncio
import hashlib
import html as html_lib
import json
import logging
import os
import re
import tempfile
import time
import urllib.parse

import httpx

from config import clean_env

logger = logging.getLogger(__name__)

SERPER_IMAGES_URL = "https://google.serper.dev/images"
COOLDOWN_SECONDS = 3600

MIN_IMAGE_BYTES = 12 * 1024          # حداقل ۱۲ کیلوبایت (حذف آیکون‌ها و تصاویر شکسته)
MAX_DOWNLOAD_BYTES = 9 * 1024 * 1024  # حداکثر ۹ مگابایت (سازگار با سقف ۱۰ مگابایتی تلگرام)
MIN_DIMENSION = 350                   # حداقل عرض/ارتفاع ترجیحی برای کیفیت مناسب

BLOCKED_DOMAINS = (
    "shutterstock.com",
    "gettyimages.com",
    "alamy.com",
    "istockphoto.com",
    "dreamstime.com",
    "123rf.com",
    "depositphotos.com",
    "vecteezy.com",
    "lookaside.fbsbx.com",
    "lookaside.instagram.com",
    "tiktok.com",
    "fbsbx.com",
)
BAD_EXTS = (".svg", ".gif", ".ico", ".bmp", ".tiff")

BROWSER_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "image/jpeg,image/png,image/webp,image/*,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9,fa;q=0.8",
}


def _load_serper_keys() -> list[str]:
    raw = clean_env("SERPER_API_KEYS")
    keys = [k.strip() for k in raw.split(",") if k.strip()]
    single = clean_env("SERPER_API_KEY")
    if single and single not in keys:
        keys.append(single)
    return keys


SERPER_KEY_POOL: list[str] = _load_serper_keys()
_serper_rr: int = 0
_serper_cooldowns: dict[str, float] = {}
_search_http: httpx.AsyncClient | None = None


def _get_http() -> httpx.AsyncClient:
    global _search_http
    if _search_http is None or _search_http.is_closed:
        _search_http = httpx.AsyncClient(
            timeout=httpx.Timeout(9.0, connect=4.0),
            follow_redirects=True,
            limits=httpx.Limits(max_keepalive_connections=20, max_connections=40),
        )
    return _search_http


def get_image_search_status() -> str:
    if not SERPER_KEY_POOL:
        return "🟡 پشتیبان رایگان Bing فعال (برای کیفیت گوگل، SERPER_API_KEYS را در Railway تنظیم کنید)"
    now = time.monotonic()
    ready = sum(1 for k in SERPER_KEY_POOL if _serper_cooldowns.get(k, 0) <= now)
    cooling = len(SERPER_KEY_POOL) - ready
    return f"✅ Serper Google ({ready} کلید آماده | ⏳ {cooling} در استراحت) + پشتیبان Bing"


def _get_ordered_serper_keys() -> list[tuple[int, str]]:
    global _serper_rr
    if not SERPER_KEY_POOL:
        return []
    now = time.monotonic()
    n = len(SERPER_KEY_POOL)
    start = _serper_rr % n
    _serper_rr = (_serper_rr + 1) % n
    return [
        (((start + i) % n) + 1, SERPER_KEY_POOL[(start + i) % n])
        for i in range(n)
        if _serper_cooldowns.get(SERPER_KEY_POOL[(start + i) % n], 0) <= now
    ]


def _is_blocked_url(url: str) -> bool:
    if not url or not url.startswith(("http://", "https://")):
        return True
    low = url.lower()
    path = urllib.parse.urlparse(low).path
    if any(path.endswith(ext) for ext in BAD_EXTS):
        return True
    host = urllib.parse.urlparse(low).netloc
    return any(bad in host for bad in BLOCKED_DOMAINS)


def _detect_image_format(data: bytes) -> str | None:
    if len(data) < 16:
        return None
    if data[:3] == b"\xff\xd8\xff":
        return "jpeg"
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "png"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "webp"
    return None


async def _convert_webp_to_jpeg(webp_bytes: bytes) -> bytes | None:
    """تبدیل سریع WebP به JPEG با ffmpeg تا تلگرام عکس را بدون مشکل نمایش دهد"""
    in_path, out_path = "", ""
    try:
        with tempfile.NamedTemporaryFile(suffix=".webp", dir="/tmp", delete=False) as f:
            f.write(webp_bytes)
            in_path = f.name
        out_path = f"{in_path}.jpg"
        proc = await asyncio.create_subprocess_exec(
            "ffmpeg", "-y", "-i", in_path, "-frames:v", "1", "-q:v", "3", out_path,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )
        await asyncio.wait_for(proc.communicate(), timeout=8.0)
        if proc.returncode == 0 and os.path.exists(out_path):
            with open(out_path, "rb") as f_out:
                jpg = f_out.read()
            if len(jpg) >= MIN_IMAGE_BYTES and jpg[:3] == b"\xff\xd8\xff":
                return jpg
    except Exception as exc:
        logger.debug("WebP to JPEG convert failed: %s", exc)
    finally:
        for p in (in_path, out_path):
            if p and os.path.exists(p):
                try:
                    os.remove(p)
                except OSError:
                    pass
    return None


async def _download_valid_image(url: str) -> bytes | None:
    """دانلود ایمن تصویر و اعتبارسنجی واقعی فرمت و حجم"""
    if _is_blocked_url(url):
        return None
    try:
        parsed = urllib.parse.urlparse(url)
        headers = dict(BROWSER_HEADERS)
        headers["Referer"] = f"{parsed.scheme}://{parsed.netloc}/"
        resp = await _get_http().get(url, headers=headers, timeout=7.5)
        if resp.status_code != 200:
            return None
        data = resp.content
        if len(data) < MIN_IMAGE_BYTES or len(data) > MAX_DOWNLOAD_BYTES:
            return None

        fmt = _detect_image_format(data)
        if fmt in ("jpeg", "png"):
            return data
        if fmt == "webp":
            return await _convert_webp_to_jpeg(data)
        return None
    except Exception:
        return None


def _rank_candidate(item: dict) -> int:
    """امتیازدهی به کاندیداها برای اولویت دادن به عکس‌های واضح و باکیفیت"""
    w = int(item.get("width") or 0)
    h = int(item.get("height") or 0)
    url = (item.get("url") or "").lower()
    score = 0
    if w >= 600 and h >= 600:
        score += 30
    elif w >= MIN_DIMENSION and h >= MIN_DIMENSION:
        score += 15
    elif w > 0 and (w < 250 or h < 250):
        score -= 20
    if w > 3500 or h > 3500:
        score -= 10
    if w > 0 and h > 0:
        ratio = max(w, h) / max(1, min(w, h))
        if ratio > 2.6:
            score -= 15  # حذف بنرهای خیلی باریک یا خیلی کشیده
    if any(url.endswith(ext) for ext in (".jpg", ".jpeg", ".png")):
        score += 5
    return score


async def _search_serper(query: str, num: int = 10) -> tuple[list[dict], str] | None:
    keys = _get_ordered_serper_keys()
    if not keys:
        return None

    for key_idx, api_key in keys:
        try:
            resp = await _get_http().post(
                SERPER_IMAGES_URL,
                headers={"X-API-KEY": api_key, "Content-Type": "application/json"},
                json={"q": query, "num": num},
                timeout=8.0,
            )
            if resp.status_code in (400, 401, 403, 429):
                logger.warning("Serper key #%d HTTP %d: %s", key_idx, resp.status_code, resp.text[:120])
                _serper_cooldowns[api_key] = time.monotonic() + COOLDOWN_SECONDS
                continue
            resp.raise_for_status()
            data = resp.json()
            raw_images = data.get("images") or []
            candidates = []
            for img in raw_images:
                url = (img.get("imageUrl") or "").strip()
                thumb = (img.get("thumbnailUrl") or "").strip()
                if not url and not thumb:
                    continue
                candidates.append({
                    "url": url,
                    "thumb": thumb,
                    "width": img.get("imageWidth") or 0,
                    "height": img.get("imageHeight") or 0,
                    "title": (img.get("title") or query).strip(),
                })
            if candidates:
                candidates.sort(key=_rank_candidate, reverse=True)
                return candidates, f"Serper Google (#{key_idx})"
        except Exception as exc:
            logger.warning("Serper search failed (#%d): %s", key_idx, exc)
    return None


async def _search_bing_fallback(query: str, num: int = 12) -> tuple[list[dict], str]:
    """جستجوی پشتیبان بدون نیاز به کلید API از طریق Bing Images"""
    candidates: list[dict] = []
    try:
        params = {
            "q": query,
            "first": "1",
            "count": str(num),
            "adlt": "moderate",
        }
        headers = {
            "User-Agent": BROWSER_HEADERS["User-Agent"],
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "en-US,en;q=0.9",
        }
        resp = await _get_http().get(
            "https://www.bing.com/images/async",
            params=params,
            headers=headers,
            timeout=9.0,
        )
        if resp.status_code == 200 and resp.text:
            for m in re.finditer(r'\bm="([^"]+)"', resp.text):
                raw_json = html_lib.unescape(m.group(1))
                try:
                    obj = json.loads(raw_json)
                except Exception:
                    continue
                murl = (obj.get("murl") or "").strip()
                turl = (obj.get("turl") or "").strip()
                if murl or turl:
                    candidates.append({
                        "url": murl,
                        "thumb": turl,
                        "width": 0,
                        "height": 0,
                        "title": (obj.get("t") or query).strip(),
                    })
                if len(candidates) >= num:
                    break
    except Exception as exc:
        logger.warning("Bing fallback search failed for %r: %s", query, exc)
    return candidates, "Bing Images"


async def _fetch_images_for_query(query: str, limit: int) -> tuple[list[dict], str]:
    """جستجو و دانلود `limit` عکس باکیفیت و معتبر برای یک عبارت"""
    res = await _search_serper(query, num=10)
    if res is not None:
        candidates, engine = res
    else:
        candidates, engine = await _search_bing_fallback(query, num=12)

    if not candidates:
        return [], engine

    downloaded: list[dict] = []
    seen_hashes: set[str] = set()

    # دور اول: دانلود موازی لینک‌های اصلی باکیفیت (در دسته‌های ۴تایی برای سرعت بالا)
    high_res_urls = [c for c in candidates if not _is_blocked_url(c.get("url", ""))]
    for i in range(0, min(len(high_res_urls), 8), 4):
        if len(downloaded) >= limit:
            break
        batch = high_res_urls[i : i + 4]
        results = await asyncio.gather(*(_download_valid_image(c["url"]) for c in batch))
        for cand, raw in zip(batch, results):
            if not raw:
                continue
            digest = hashlib.md5(raw).hexdigest()
            if digest in seen_hashes:
                continue
            seen_hashes.add(digest)
            downloaded.append({
                "bytes": raw,
                "query": query,
                "title": cand.get("title") or query,
            })
            if len(downloaded) >= limit:
                break

    # دور دوم (فقط در صورت شکست همه لینک‌های اصلی): استفاده از تامبنیل مطمئن
    if not downloaded:
        for cand in candidates[:4]:
            thumb = cand.get("thumb") or ""
            raw = await _download_valid_image(thumb)
            if raw:
                downloaded.append({
                    "bytes": raw,
                    "query": query,
                    "title": cand.get("title") or query,
                })
                break

    return downloaded, engine


async def search_and_download_images(queries: list[str]) -> tuple[list[dict], str]:
    """
    دریافت لیست عبارات جستجو و دانلود عکس‌های واقعی:
    - اگر ۱ موضوع باشد: تا ۳ عکس باکیفیت از همان موضوع
    - اگر چند موضوع باشد (تا ۴ مورد): ۱ عکس باکیفیت برای هر موضوع به‌صورت هم‌زمان
    """
    clean_queries = []
    for q in queries:
        qs = (q or "").strip()
        if qs and qs.lower() not in {x.lower() for x in clean_queries}:
            clean_queries.append(qs)
    clean_queries = clean_queries[:4]

    if not clean_queries:
        return [], "None"

    per_query = 3 if len(clean_queries) == 1 else 1
    tasks = [_fetch_images_for_query(q, limit=per_query) for q in clean_queries]
    all_res = await asyncio.gather(*tasks)

    photos: list[dict] = []
    engines: list[str] = []
    seen_hashes: set[str] = set()

    for items, eng in all_res:
        if eng and eng not in engines:
            engines.append(eng)
        for item in items:
            digest = hashlib.md5(item["bytes"]).hexdigest()
            if digest in seen_hashes:
                continue
            seen_hashes.add(digest)
            photos.append(item)

    engine_label = " + ".join(engines) if engines else "ImageSearch"
    return photos, engine_label

# END_OF_IMAGE_SEARCH_FILE
