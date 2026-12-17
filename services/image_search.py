import asyncio
import hashlib
import html as html_lib
import io
import json
import logging
import os
import re
import tempfile
import time
import urllib.parse
from collections import deque

import httpx

from config import clean_env

try:
    from PIL import Image
except ImportError:
    Image = None

logger = logging.getLogger(__name__)

SERPER_IMAGES_URL = "https://google.serper.dev/images"
COOLDOWN_SECONDS = 3600

MIN_IMAGE_BYTES = 12 * 1024           # حداقل ۱۲ کیلوبایت
MAX_DOWNLOAD_BYTES = 9 * 1024 * 1024  # حداکثر ۹ مگابایت
MIN_DIMENSION = 350

MAX_TRACKED_USERS = 1000
MAX_SENT_PER_USER = 150               # نگهداری تا ۱۵۰ عکس آخر برای جلوگیری از تکرار
QUERY_PAGE_TTL = 1800                 # ۳۰ دقیقه نگهداری شماره صفحه برای هر کوئری
MAX_PAGE_DEPTH = 4                    # حداکثر ۴ صفحه برای یک موضوع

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

# حافظه ضدتکرار برای هر کاربر (URL، هش MD5 و dHash تصویری)
_user_sent_urls: dict[int, deque[str]] = {}
_user_sent_hashes: dict[int, deque[str]] = {}
_user_sent_dhashes: dict[int, deque[int]] = {}
_user_query_pages: dict[tuple[int, str], tuple[int, float]] = {}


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


def _prune_user_caches() -> None:
    if len(_user_sent_urls) > MAX_TRACKED_USERS:
        oldest = next(iter(_user_sent_urls))
        _user_sent_urls.pop(oldest, None)
        _user_sent_hashes.pop(oldest, None)
        _user_sent_dhashes.pop(oldest, None)
    if len(_user_query_pages) > MAX_TRACKED_USERS * 4:
        now = time.monotonic()
        expired = [k for k, (_, ts) in _user_query_pages.items() if now - ts > QUERY_PAGE_TTL]
        for k in expired:
            _user_query_pages.pop(k, None)


def _get_user_memory(user_id: int) -> tuple[deque[str], deque[str], deque[int]]:
    _prune_user_caches()
    if user_id not in _user_sent_urls:
        _user_sent_urls[user_id] = deque(maxlen=MAX_SENT_PER_USER)
        _user_sent_hashes[user_id] = deque(maxlen=MAX_SENT_PER_USER)
        _user_sent_dhashes[user_id] = deque(maxlen=MAX_SENT_PER_USER)
    return _user_sent_urls[user_id], _user_sent_hashes[user_id], _user_sent_dhashes[user_id]


def _normalize_url(url: str) -> str:
    try:
        p = urllib.parse.urlparse(url.strip())
        return urllib.parse.urlunparse((p.scheme.lower(), p.netloc.lower(), p.path, p.params, p.query, ""))
    except Exception:
        return url.strip().lower()


def _normalize_query(query: str) -> str:
    q = query.strip().lower().replace("ي", "ی").replace("ك", "ک").replace("\u200c", " ")
    return re.sub(r"\s+", " ", q)


def _get_start_page(user_id: int, query: str) -> int:
    key = (user_id, _normalize_query(query))
    now = time.monotonic()
    entry = _user_query_pages.get(key)
    if entry and (now - entry[1]) <= QUERY_PAGE_TTL:
        return entry[0]
    return 1


def _advance_query_page(user_id: int, query: str, last_page: int) -> None:
    key = (user_id, _normalize_query(query))
    next_page = last_page + 1 if last_page < MAX_PAGE_DEPTH else 1
    _user_query_pages[key] = (next_page, time.monotonic())


def _compute_dhash(data: bytes) -> int | None:
    """محاسبه اثرانگشت تصویری برای شناسایی عکس‌های تکراری با کیفیت یا سایز متفاوت (در صورت وجود Pillow)"""
    if Image is None:
        return None
    try:
        resample = getattr(Image, "Resampling", Image).LANCZOS
        with Image.open(io.BytesIO(data)) as im:
            im = im.convert("L").resize((9, 8), resample)
            pixels = list(im.getdata())
        bits = 0
        for row in range(8):
            offset = row * 9
            for col in range(8):
                bits = (bits << 1) | (1 if pixels[offset + col] > pixels[offset + col + 1] else 0)
        return bits
    except Exception:
        return None


def _is_visually_duplicate(dhash: int | None, existing_dhashes: set[int]) -> bool:
    if dhash is None:
        return False
    for old in existing_dhashes:
        if (dhash ^ old).bit_count() <= 8:
            return True
    return False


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
            score -= 15
    if any(url.endswith(ext) for ext in (".jpg", ".jpeg", ".png")):
        score += 5
    return score


async def _search_serper(query: str, num: int = 20, page: int = 1) -> tuple[list[dict], str] | None:
    keys = _get_ordered_serper_keys()
    if not keys:
        return None

    payload = {"q": query, "num": num}
    if page > 1:
        payload["page"] = page

    for key_idx, api_key in keys:
        try:
            resp = await _get_http().post(
                SERPER_IMAGES_URL,
                headers={"X-API-KEY": api_key, "Content-Type": "application/json"},
                json=payload,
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
                return candidates, f"Serper Google (#{key_idx} p{page})"
        except Exception as exc:
            logger.warning("Serper search failed (#%d p%d): %s", key_idx, page, exc)
    return None


async def _search_bing_fallback(query: str, num: int = 20, page: int = 1) -> tuple[list[dict], str]:
    candidates: list[dict] = []
    try:
        first_idx = ((page - 1) * num) + 1
        params = {
            "q": query,
            "first": str(first_idx),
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
        logger.warning("Bing fallback search failed for %r (p%d): %s", query, page, exc)
    return candidates, f"Bing Images (p{page})"


async def _search_candidates(query: str, page: int) -> tuple[list[dict], str]:
    res = await _search_serper(query, num=20, page=page)
    if res is not None:
        return res
    return await _search_bing_fallback(query, num=20, page=page)


async def _fetch_images_for_query(
    query: str,
    limit: int,
    user_id: int,
    batch_hashes: set[str],
    batch_dhashes: set[int],
) -> tuple[list[dict], str]:
    sent_urls_dq, sent_hashes_dq, sent_dhashes_dq = _get_user_memory(user_id)
    known_urls = set(sent_urls_dq)
    known_hashes = set(sent_hashes_dq) | batch_hashes
    known_dhashes = set(sent_dhashes_dq) | batch_dhashes

    start_page = _get_start_page(user_id, query)
    downloaded: list[dict] = []
    engine = "ImageSearch"
    last_page_used = start_page

    # در صورت تکراری بودن نتایج صفحه اول، خودکار تا صفحه بعد پیش می‌رود
    pages_to_try = [start_page]
    if start_page < MAX_PAGE_DEPTH:
        pages_to_try.append(start_page + 1)

    for page in pages_to_try:
        if len(downloaded) >= limit:
            break
        last_page_used = page
        candidates, engine = await _search_candidates(query, page=page)

        # اگر کوئری شامل عملگرهای منفی بود و نتیجه‌ای نداشت، بدون آن‌ها یک‌بار تلاش کن
        if not candidates and page == start_page and "-" in query:
            simplified = re.sub(r"\s*-\S+", "", query).strip()
            if simplified and simplified != query:
                candidates, engine = await _search_candidates(simplified, page=1)

        if not candidates:
            continue

        fresh_high_res = []
        for c in candidates:
            url = c.get("url") or ""
            if _is_blocked_url(url):
                continue
            norm_u = _normalize_url(url)
            if norm_u in known_urls:
                continue
            fresh_high_res.append((c, norm_u))

        for i in range(0, min(len(fresh_high_res), 15), 5):
            if len(downloaded) >= limit:
                break
            batch = fresh_high_res[i : i + 5]
            results = await asyncio.gather(*(_download_valid_image(c["url"]) for c, _ in batch))
            for (cand, norm_u), raw in zip(batch, results):
                if not raw:
                    continue
                digest = hashlib.md5(raw).hexdigest()
                if digest in known_hashes:
                    continue
                dhash = _compute_dhash(raw)
                if _is_visually_duplicate(dhash, known_dhashes):
                    continue

                known_urls.add(norm_u)
                known_hashes.add(digest)
                batch_hashes.add(digest)
                sent_urls_dq.append(norm_u)
                sent_hashes_dq.append(digest)
                if dhash is not None:
                    known_dhashes.add(dhash)
                    batch_dhashes.add(dhash)
                    sent_dhashes_dq.append(dhash)

                downloaded.append({
                    "bytes": raw,
                    "query": query,
                    "title": cand.get("title") or query,
                })
                if len(downloaded) >= limit:
                    break

        # اگر از لینک‌های اصلی عکسی دانلود نشد، از تامبنیل‌های تکراری‌نشده استفاده کن
        if not downloaded:
            for cand in candidates[:6]:
                thumb = cand.get("thumb") or ""
                if not thumb or _is_blocked_url(thumb):
                    continue
                norm_t = _normalize_url(thumb)
                if norm_t in known_urls:
                    continue
                raw = await _download_valid_image(thumb)
                if not raw:
                    continue
                digest = hashlib.md5(raw).hexdigest()
                if digest in known_hashes:
                    continue
                dhash = _compute_dhash(raw)
                if _is_visually_duplicate(dhash, known_dhashes):
                    continue

                known_urls.add(norm_t)
                known_hashes.add(digest)
                batch_hashes.add(digest)
                sent_urls_dq.append(norm_t)
                sent_hashes_dq.append(digest)
                if dhash is not None:
                    known_dhashes.add(dhash)
                    batch_dhashes.add(dhash)
                    sent_dhashes_dq.append(dhash)

                downloaded.append({
                    "bytes": raw,
                    "query": query,
                    "title": cand.get("title") or query,
                })
                if len(downloaded) >= limit:
                    break

    if downloaded:
        _advance_query_page(user_id, query, last_page_used)

    return downloaded, engine


async def search_and_download_images(queries: list[str], user_id: int = 0) -> tuple[list[dict], str]:
    """
    جستجو و دانلود عکس‌های واقعی و غیرتکراری برای کاربر:
    - ۱ موضوع: تا ۳ عکس جدید و باکیفیت
    - چند موضوع (تا ۴ مورد): ۱ عکس جدید و باکیفیت برای هر موضوع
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
    batch_hashes: set[str] = set()
    batch_dhashes: set[int] = set()

    tasks = [
        _fetch_images_for_query(q, limit=per_query, user_id=user_id, batch_hashes=batch_hashes, batch_dhashes=batch_dhashes)
        for q in clean_queries
    ]
    all_res = await asyncio.gather(*tasks)

    photos: list[dict] = []
    engines: list[str] = []
    for items, eng in all_res:
        if eng and eng not in engines:
            engines.append(eng)
        photos.extend(items)

    engine_label = " + ".join(engines) if engines else "ImageSearch"
    return photos, engine_label

# END_OF_IMAGE_SEARCH_FILE
