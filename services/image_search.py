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
from collections import OrderedDict, deque

import httpx

from config import clean_api_key_list

try:
    from PIL import Image, ImageOps
except ImportError:
    Image = None
    ImageOps = None

logger = logging.getLogger(__name__)

SERPER_IMAGES_URL = "https://google.serper.dev/images"
COOLDOWN_SECONDS = 3600

MIN_IMAGE_BYTES = 12 * 1024           # حداقل ۱۲ کیلوبایت
MAX_DOWNLOAD_BYTES = 9 * 1024 * 1024  # حداکثر ۹ مگابایت
MAX_TELEGRAM_SIDE = 2560              # سقف امن ضلع تصویر برای ارسال سریع و بدون خطا در تلگرام
MIN_VALID_SIDE = 160                  # رد کردن آیکون‌ها و بنرهای خیلی کوچک
MAX_ASPECT_RATIO = 5.0                # رد کردن تصاویر بیش‌ازحد کشیده که تلگرام رد می‌کند
MIN_DIMENSION = 350

MAX_TRACKED_USERS = 1000
MAX_QUERY_PAGES = 4000
MAX_SENT_PER_USER = 150               # نگهداری تا ۱۵۰ عکس آخر هر کاربر برای جلوگیری از تکرار
QUERY_PAGE_TTL = 1800                 # ۳۰ دقیقه نگهداری شماره صفحه برای هر کوئری
MAX_PAGE_DEPTH = 4                    # حداکثر ۴ صفحه برای یک موضوع
DHASH_MAX_DISTANCE = 10               # آستانه تشخیص شباهت تصویری (کپی یا تغییر سایز همان عکس)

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
        "Chrome/132.0.0.0 Safari/537.36"
    ),
    "Accept": "image/jpeg,image/png,image/webp,image/*,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9,fa;q=0.8",
}

SERPER_KEY_POOL: list[str] = clean_api_key_list("SERPER_API_KEYS", "SERPER_API_KEY")
_serper_rr: int = 0
_serper_cooldowns: dict[str, float] = {}
_search_http: httpx.AsyncClient | None = None
_search_http_loop_id: int | None = None

# حافظه ضدتکرار LRU برای هر کاربر (URL، هش MD5 و dHash تصویری)
_user_sent_urls: OrderedDict[int, deque[str]] = OrderedDict()
_user_sent_hashes: dict[int, deque[str]] = {}
_user_sent_dhashes: dict[int, deque[int]] = {}
_user_query_pages: OrderedDict[tuple[int, str], tuple[int, float]] = OrderedDict()


def _get_http() -> httpx.AsyncClient:
    global _search_http, _search_http_loop_id
    loop_id = id(asyncio.get_running_loop())
    if _search_http is None or _search_http.is_closed or _search_http_loop_id != loop_id:
        _search_http = httpx.AsyncClient(
            timeout=httpx.Timeout(9.0, connect=4.0),
            follow_redirects=True,
            limits=httpx.Limits(max_keepalive_connections=20, max_connections=40),
        )
        _search_http_loop_id = loop_id
    return _search_http


async def close_image_search_http() -> None:
    global _search_http, _search_http_loop_id
    if _search_http and not _search_http.is_closed:
        try:
            await _search_http.aclose()
        except Exception:
            pass
    _search_http = None
    _search_http_loop_id = None


def get_image_search_status() -> str:
    if not SERPER_KEY_POOL:
        return "🟡 پشتیبان رایگان Bing فعال (برای کیفیت گوگل، SERPER_API_KEYS را در Railway تنظیم کنید)"
    now = time.monotonic()
    ready = sum(1 for k in SERPER_KEY_POOL if _serper_cooldowns.get(k, 0) <= now)
    cooling = len(SERPER_KEY_POOL) - ready
    return f"✅ Serper Google ({ready} کلید آماده | ⏳ {cooling} در استراحت) + پشتیبان Bing"


def _prune_user_caches() -> None:
    while len(_user_sent_urls) > MAX_TRACKED_USERS:
        oldest_uid, _ = _user_sent_urls.popitem(last=False)
        _user_sent_hashes.pop(oldest_uid, None)
        _user_sent_dhashes.pop(oldest_uid, None)

    if len(_user_query_pages) > MAX_QUERY_PAGES:
        now = time.monotonic()
        expired = [k for k, (_, ts) in _user_query_pages.items() if now - ts > QUERY_PAGE_TTL]
        for k in expired:
            _user_query_pages.pop(k, None)
        while len(_user_query_pages) > MAX_QUERY_PAGES:
            _user_query_pages.popitem(last=False)


def _get_user_memory(user_id: int) -> tuple[deque[str], deque[str], deque[int]]:
    if user_id in _user_sent_urls:
        _user_sent_urls.move_to_end(user_id)
        return _user_sent_urls[user_id], _user_sent_hashes[user_id], _user_sent_dhashes[user_id]

    _user_sent_urls[user_id] = deque(maxlen=MAX_SENT_PER_USER)
    _user_sent_hashes[user_id] = deque(maxlen=MAX_SENT_PER_USER)
    _user_sent_dhashes[user_id] = deque(maxlen=MAX_SENT_PER_USER)
    _prune_user_caches()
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
        _user_query_pages.move_to_end(key)
        return entry[0]
    if entry:
        _user_query_pages.pop(key, None)
    return 1


def _advance_query_page(user_id: int, query: str, last_page: int) -> None:
    key = (user_id, _normalize_query(query))
    next_page = last_page + 1 if last_page < MAX_PAGE_DEPTH else 1
    _user_query_pages[key] = (next_page, time.monotonic())
    _user_query_pages.move_to_end(key)
    _prune_user_caches()


def _dhash_from_gray_9x8(pixels) -> int:
    bits = 0
    for row in range(8):
        offset = row * 9
        for col in range(8):
            bits = (bits << 1) | (1 if pixels[offset + col] > pixels[offset + col + 1] else 0)
    return bits


async def _terminate_proc(proc: asyncio.subprocess.Process) -> None:
    if proc.returncode is not None:
        return
    try:
        proc.terminate()
        await asyncio.wait_for(proc.wait(), timeout=2.0)
    except Exception:
        try:
            proc.kill()
            await asyncio.wait_for(proc.wait(), timeout=2.0)
        except Exception:
            pass


async def _compute_dhash_ffmpeg(data: bytes) -> int | None:
    """پشتیبان سریع محاسبه dHash با ffmpeg در صورت نبود Pillow"""
    try:
        proc = await asyncio.create_subprocess_exec(
            "ffmpeg", "-v", "error", "-i", "pipe:0",
            "-frames:v", "1", "-vf", "scale=9:8,format=gray",
            "-f", "rawvideo", "pipe:1",
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
        try:
            out, _ = await asyncio.wait_for(proc.communicate(input=data), timeout=4.0)
        except (asyncio.TimeoutError, asyncio.CancelledError):
            await _terminate_proc(proc)
            return None
        if proc.returncode == 0 and len(out) == 72:
            return _dhash_from_gray_9x8(out)
    except Exception:
        pass
    return None


def _is_visually_duplicate(dhash: int | None, existing_dhashes: set[int]) -> bool:
    if dhash is None:
        return False
    for old in existing_dhashes:
        if (dhash ^ old).bit_count() <= DHASH_MAX_DISTANCE:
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
            "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
            "-i", in_path, "-frames:v", "1", "-q:v", "3", out_path,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )
        try:
            await asyncio.wait_for(proc.communicate(), timeout=8.0)
        except (asyncio.TimeoutError, asyncio.CancelledError):
            await _terminate_proc(proc)
            return None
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


def _validate_normalize_and_hash_sync(data: bytes, fmt: str) -> tuple[bytes, int] | None:
    """
    اعتبارسنجی کامل تصویر، تبدیل WebP/عکس‌های حجیم به JPEG استاندارد تلگرام و محاسبه dHash
    در یک مرحله واحد داخل ترد جداگانه (بدون بلوکه‌کردن Event Loop).
    """
    if Image is None:
        return None
    try:
        resample = getattr(Image, "Resampling", Image).LANCZOS
        with Image.open(io.BytesIO(data)) as im:
            im.load()
            if ImageOps is not None:
                im = ImageOps.exif_transpose(im)
            w, h = im.size
            if w < MIN_VALID_SIDE or h < MIN_VALID_SIDE:
                return None
            if (max(w, h) / max(1, min(w, h))) > MAX_ASPECT_RATIO:
                return None

            dhash = _dhash_from_gray_9x8(list(im.convert("L").resize((9, 8), resample).getdata()))

            needs_reencode = (
                fmt == "webp"
                or max(w, h) > MAX_TELEGRAM_SIDE
                or (w + h) > 9500
                or len(data) > 4_500_000
            )
            if not needs_reencode:
                return data, dhash

            rgb = im.convert("RGB")
            if max(rgb.size) > MAX_TELEGRAM_SIDE:
                rgb.thumbnail((MAX_TELEGRAM_SIDE, MAX_TELEGRAM_SIDE), resample)
            out = io.BytesIO()
            rgb.save(out, format="JPEG", quality=88, optimize=True)
            final_bytes = out.getvalue()
            if len(final_bytes) < MIN_IMAGE_BYTES:
                return None
            return final_bytes, dhash
    except Exception:
        return None


async def _download_valid_image(url: str) -> tuple[bytes, int | None] | None:
    """دانلود استریمی با محدودیت سخت حافظه + اعتبارسنجی ابعاد و محاسبه هم‌زمان dHash"""
    if _is_blocked_url(url):
        return None
    try:
        parsed = urllib.parse.urlparse(url)
        headers = dict(BROWSER_HEADERS)
        headers["Referer"] = f"{parsed.scheme}://{parsed.netloc}/"

        async with _get_http().stream("GET", url, headers=headers, timeout=7.5) as resp:
            if resp.status_code != 200:
                return None
            ctype = (resp.headers.get("content-type") or "").lower()
            if "text/html" in ctype or "application/json" in ctype or "text/plain" in ctype:
                return None
            cl_raw = (resp.headers.get("content-length") or "").strip()
            if cl_raw.isdigit() and int(cl_raw) > MAX_DOWNLOAD_BYTES:
                return None

            buf = bytearray()
            async for chunk in resp.aiter_bytes(chunk_size=65536):
                buf.extend(chunk)
                if len(buf) > MAX_DOWNLOAD_BYTES:
                    return None

        if len(buf) < MIN_IMAGE_BYTES:
            return None

        data = bytes(buf)
        fmt = _detect_image_format(data)
        if fmt is None:
            return None

        if Image is not None:
            return await asyncio.to_thread(_validate_normalize_and_hash_sync, data, fmt)

        if fmt == "webp":
            converted = await _convert_webp_to_jpeg(data)
            if not converted:
                return None
            data = converted
        dhash = await _compute_dhash_ffmpeg(data)
        return data, dhash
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

    payload: dict[str, object] = {"q": query, "num": num}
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
            if resp.status_code in (400, 401, 402, 403, 429):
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


async def _pick_unique_from_candidates(
    candidates: list[dict],
    query: str,
    label: str,
    limit: int,
    known_urls: set[str],
    known_hashes: set[str],
    known_dhashes: set[int],
    sent_urls_dq: deque[str],
    sent_hashes_dq: deque[str],
    sent_dhashes_dq: deque[int],
) -> list[dict]:
    """دانلود و انتخاب تصاویر کاملاً یکتا با به‌روزرسانی زنده حافظه ضدتکرار"""
    picked: list[dict] = []
    fresh_high_res: list[tuple[dict, str]] = []
    seen_in_batch_urls: set[str] = set()

    for c in candidates:
        url = c.get("url") or ""
        if _is_blocked_url(url):
            continue
        norm_u = _normalize_url(url)
        if norm_u in known_urls or norm_u in seen_in_batch_urls:
            continue
        seen_in_batch_urls.add(norm_u)
        fresh_high_res.append((c, norm_u))

    for i in range(0, min(len(fresh_high_res), 18), 5):
        if len(picked) >= limit:
            break
        batch = fresh_high_res[i : i + 5]
        results = await asyncio.gather(
            *(_download_valid_image(c["url"]) for c, _ in batch),
            return_exceptions=True,
        )
        for (cand, norm_u), item_res in zip(batch, results):
            if not isinstance(item_res, tuple):
                continue
            raw, dhash = item_res
            digest = hashlib.md5(raw).hexdigest()
            if digest in known_hashes:
                continue
            if _is_visually_duplicate(dhash, known_dhashes):
                continue

            known_urls.add(norm_u)
            known_hashes.add(digest)
            sent_urls_dq.append(norm_u)
            sent_hashes_dq.append(digest)
            if dhash is not None:
                known_dhashes.add(dhash)
                sent_dhashes_dq.append(dhash)

            picked.append({
                "bytes": raw,
                "query": query,
                "label": label,
                "title": cand.get("title") or label,
            })
            if len(picked) >= limit:
                break

    # پشتیبان: تامبنیل‌های تکراری‌نشده در صورت خطا روی همه لینک‌های اصلی
    if not picked:
        for cand in candidates[:6]:
            thumb = cand.get("thumb") or ""
            if not thumb or _is_blocked_url(thumb):
                continue
            norm_t = _normalize_url(thumb)
            if norm_t in known_urls:
                continue
            item_res = await _download_valid_image(thumb)
            if not item_res:
                continue
            raw, dhash = item_res
            digest = hashlib.md5(raw).hexdigest()
            if digest in known_hashes:
                continue
            if _is_visually_duplicate(dhash, known_dhashes):
                continue

            known_urls.add(norm_t)
            known_hashes.add(digest)
            sent_urls_dq.append(norm_t)
            sent_hashes_dq.append(digest)
            if dhash is not None:
                known_dhashes.add(dhash)
                sent_dhashes_dq.append(dhash)

            picked.append({
                "bytes": raw,
                "query": query,
                "label": label,
                "title": cand.get("title") or label,
            })
            if len(picked) >= limit:
                break

    return picked


async def search_and_download_images(
    queries: list[str],
    user_id: int = 0,
    labels: list[str] | None = None,
) -> tuple[list[dict], str]:
    """
    جستجو و دانلود عکس‌های واقعی و غیرتکراری بدون تداخل هم‌زمانی:
    - ۱ موضوع: تا ۳ عکس جدید و متفاوت
    - چند موضوع (تا ۴ مورد): جستجوی هم‌زمان + انتخاب نوبتی با حافظه ضدتکرار زنده
    """
    pairs: list[tuple[str, str]] = []
    seen_q: set[str] = set()
    for idx, q in enumerate(queries):
        qs = (q or "").strip()
        q_key = _normalize_query(qs)
        if qs and q_key not in seen_q:
            seen_q.add(q_key)
            lbl = (labels[idx].strip() if labels and idx < len(labels) and labels[idx].strip() else qs)
            pairs.append((qs, lbl))
    pairs = pairs[:4]

    if not pairs:
        return [], "None"

    per_query = 3 if len(pairs) == 1 else 1
    sent_urls_dq, sent_hashes_dq, sent_dhashes_dq = _get_user_memory(user_id)
    known_urls = set(sent_urls_dq)
    known_hashes = set(sent_hashes_dq)
    known_dhashes = set(sent_dhashes_dq)

    # مرحله ۱: دریافت سریع لیست نتایج صفحه اول برای همه کوئری‌ها به‌صورت هم‌زمان
    start_pages = [_get_start_page(user_id, q) for q, _ in pairs]
    initial_searches = await asyncio.gather(
        *(_search_candidates(q, page=pg) for (q, _), pg in zip(pairs, start_pages)),
        return_exceptions=True,
    )

    photos: list[dict] = []
    engines: list[str] = []

    # مرحله ۲: دانلود و انتخاب نوبتی با حافظه زنده (تضمین صفر شدن عکس‌های تکراری در یک آلبوم)
    for (q, lbl), start_pg, search_out in zip(pairs, start_pages, initial_searches):
        if isinstance(search_out, Exception):
            logger.warning("Image search failed for %r: %s", q, search_out)
            continue
        candidates, engine = search_out
        last_page_used = start_pg
        picked: list[dict] = []

        if candidates:
            picked = await _pick_unique_from_candidates(
                candidates, q, lbl, per_query,
                known_urls, known_hashes, known_dhashes,
                sent_urls_dq, sent_hashes_dq, sent_dhashes_dq,
            )

        # اگر نتایج این صفحه کافی نبود یا تکراری بود، خودکار سراغ صفحه بعد برو
        if len(picked) < per_query and start_pg < MAX_PAGE_DEPTH:
            next_pg = start_pg + 1
            last_page_used = next_pg
            next_cands, next_eng = await _search_candidates(q, page=next_pg)
            if next_eng:
                engine = next_eng
            if next_cands:
                more = await _pick_unique_from_candidates(
                    next_cands, q, lbl, per_query - len(picked),
                    known_urls, known_hashes, known_dhashes,
                    sent_urls_dq, sent_hashes_dq, sent_dhashes_dq,
                )
                picked.extend(more)

        if picked:
            _advance_query_page(user_id, q, last_page_used)
            photos.extend(picked)
            if engine and engine not in engines:
                engines.append(engine)

    engine_label = " + ".join(engines) if engines else "ImageSearch"
    return photos, engine_label

# END_OF_IMAGE_SEARCH_FILE
