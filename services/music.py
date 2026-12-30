import asyncio
import base64
import json
import logging
import os
import re
import tempfile
import threading
import time
from urllib.parse import urlparse

import httpx
from gradio_client import Client

from config import BOT_USERNAME, BRAND_NAME, GROQ_ROUTER_MODEL, PROVIDERS, clean_env, groq_client

logger = logging.getLogger(__name__)

COOLDOWN_SECONDS = 3600
AUTH_ERROR_COOLDOWN = 6 * 3600
ATTEMPT_TIMEOUT = 110
MAX_DOWNLOAD_AUDIO_BYTES = 45 * 1024 * 1024
AUDIO_EXTS = (".wav", ".mp3", ".flac", ".ogg", ".m4a")


class _SpaceUnavailableError(RuntimeError):
    pass


class _MusicCancelledError(RuntimeError):
    pass


def _load_tokens() -> list[str]:
    raw = clean_env("HF_TOKENS")
    tokens = [t.strip() for t in raw.split(",") if t.strip()]
    single = clean_env("HF_TOKEN")
    if single and single not in tokens:
        tokens.append(single)
    return tokens


def _load_spaces() -> list[str]:
    raw = clean_env("HF_MUSIC_SPACES", "ACE-Music/ACE-Music-V1-Flash,akhaliq/flash-demo")
    return [s.strip() for s in raw.split(",") if s.strip()]


def _load_music_duration() -> int:
    raw = clean_env("MUSIC_DURATION", "30")
    try:
        return max(10, min(int(raw), 120))
    except (TypeError, ValueError):
        return 30


HF_TOKEN_POOL: list[str] = _load_tokens()
HF_SPACES: list[str] = _load_spaces()
HF_MUSIC_API_NAME: str = clean_env("HF_MUSIC_API_NAME")
MUSIC_DURATION: int = _load_music_duration()

_pool_lock = threading.Lock()
_rr_index: int = 0
_cooldowns: dict[str, float] = {}


def _format_wait_fa(secs: int) -> str:
    mins = max(1, (secs + 59) // 60)
    if mins < 60:
        return f"{mins} دقیقه"
    hrs, rem_m = divmod(mins, 60)
    return f"{hrs} ساعت و {rem_m} دقیقه" if rem_m else f"{hrs} ساعت"


def _soonest_wait_text() -> str:
    now = time.monotonic()
    with _pool_lock:
        rem = [int(t - now) for t in _cooldowns.values() if t > now]
    return _format_wait_fa(min(rem)) if rem else "ساعتی"


def _set_token_cooldown(tok: str, seconds: float) -> None:
    until = time.monotonic() + float(seconds)
    with _pool_lock:
        _cooldowns[tok] = max(_cooldowns.get(tok, 0.0), until)


def _is_token_cooling(tok: str) -> bool:
    now = time.monotonic()
    with _pool_lock:
        return _cooldowns.get(tok, 0.0) > now


def _all_tokens_cooling() -> bool:
    if not HF_TOKEN_POOL:
        return True
    now = time.monotonic()
    with _pool_lock:
        return all(_cooldowns.get(t, 0.0) > now for t in HF_TOKEN_POOL)


def get_music_pool_status() -> str:
    if not HF_TOKEN_POOL:
        return "❌ هیچ توکنی در HF_TOKENS تعریف نشده"
    now = time.monotonic()
    with _pool_lock:
        ready = sum(1 for t in HF_TOKEN_POOL if _cooldowns.get(t, 0.0) <= now)
    cooling = len(HF_TOKEN_POOL) - ready
    base = f"✅ {ready} اکانت آماده | ⏳ {cooling} در استراحت (کل: {len(HF_TOKEN_POOL)})"
    if ready == 0 and cooling > 0:
        base += f" | شارژ بعدی: {_soonest_wait_text()}"
    return base


def _get_ordered_tokens() -> list[tuple[int, str]]:
    global _rr_index
    if not HF_TOKEN_POOL:
        return []
    now = time.monotonic()
    with _pool_lock:
        n = len(HF_TOKEN_POOL)
        start = _rr_index % n
        _rr_index = (_rr_index + 1) % n
        return [
            (((start + i) % n) + 1, HF_TOKEN_POOL[(start + i) % n])
            for i in range(n)
            if _cooldowns.get(HF_TOKEN_POOL[(start + i) % n], 0.0) <= now
        ]


def _is_quota_error(err_text: str) -> bool:
    low = err_text.lower()
    return any(k in low for k in ("quota", "zerogpu", "429", "rate limit", "exceeded", "too many"))


def _is_auth_error(err_text: str) -> bool:
    low = err_text.lower()
    return any(k in low for k in ("401", "403", "unauthorized", "invalid token", "invalid credentials", "forbidden"))


def _parse_quota_wait(err_text: str) -> int:
    """استخراج زمان دقیق شارژ مجدد از پیام خطای ZeroGPU"""
    m = re.search(r"(\d{1,2}):(\d{2}):(\d{2})", err_text)
    if m:
        secs = int(m.group(1)) * 3600 + int(m.group(2)) * 60 + int(m.group(3))
        return max(300, min(secs, 86400))
    m_min = re.search(r"(\d+)\s*min", err_text, re.IGNORECASE)
    if m_min:
        return max(300, min(int(m_min.group(1)) * 60, 86400))
    return COOLDOWN_SECONDS


def _parse_quota_left(err_text: str) -> int | None:
    """استخراج ثانیه‌های باقی‌مانده سهمیه ZeroGPU از متن خطا"""
    m = re.search(r"vs\.\s*(\d+)s\s*left", err_text, re.IGNORECASE)
    return int(m.group(1)) if m else None


def _detect_audio_ext(data: bytes) -> str | None:
    if len(data) < 12:
        return None
    if data[:4] == b"RIFF" and data[8:12] == b"WAVE":
        return ".wav"
    if data[:3] == b"ID3" or (data[0] == 0xFF and (data[1] & 0xE0) == 0xE0):
        return ".mp3"
    if data[:4] == b"fLaC":
        return ".flac"
    if data[:4] == b"OggS":
        return ".ogg"
    if data[4:8] == b"ftyp":
        return ".m4a"
    return None


def _try_decode_b64(s: str) -> tuple[bytes, str] | None:
    low = s.lower()
    if low.startswith("data:audio/") and ";base64," in s:
        header, payload = s.split(";base64,", 1)
        try:
            raw = base64.b64decode(payload)
            ext = _detect_audio_ext(raw) or (".mp3" if "mpeg" in header or "mp3" in header else ".wav")
            if len(raw) > 1024:
                return raw, ext
        except Exception:
            return None
    if len(s) > 512 and " " not in s[:64] and "\n" not in s[:64]:
        try:
            head = base64.b64decode(s[:64] + "===")
            ext = _detect_audio_ext(head)
            if ext:
                raw = base64.b64decode(s)
                if len(raw) > 1024:
                    return raw, ext
        except Exception:
            return None
    return None


def _should_send_hf_auth(url: str, base_url: str) -> bool:
    """ارسال توکن HF فقط به دامنه‌های رسمی Hugging Face یا دامنه خود Space برای جلوگیری از نشت توکن."""
    host = (urlparse(url).hostname or "").lower()
    base_host = (urlparse(base_url).hostname or "").lower()
    if not host:
        return False
    if base_host and host == base_host:
        return True
    return host.endswith(".hf.space") or host == "huggingface.co" or host.endswith(".huggingface.co")


def _is_in_temp_dir(path_str: str) -> bool:
    try:
        real_p = os.path.realpath(path_str)
        tmp_roots = {os.path.realpath(tempfile.gettempdir()), os.path.realpath("/tmp")}
        return any(real_p.startswith(root + os.sep) for root in tmp_roots)
    except Exception:
        return False


def _download_audio_url_bounded(url: str, token: str, base_url: str) -> tuple[bytes, str] | None:
    headers = {"Authorization": f"Bearer {token}"} if (token and _should_send_hf_auth(url, base_url)) else {}
    try:
        with httpx.stream(
            "GET",
            url,
            headers=headers,
            timeout=httpx.Timeout(60.0, connect=10.0),
            follow_redirects=True,
        ) as r:
            if r.status_code != 200:
                return None
            ctype = (r.headers.get("content-type") or "").lower()
            if "text/html" in ctype or "application/json" in ctype:
                return None
            cl_raw = (r.headers.get("content-length") or "").strip()
            if cl_raw.isdigit() and int(cl_raw) > MAX_DOWNLOAD_AUDIO_BYTES:
                return None

            buf = bytearray()
            for chunk in r.iter_bytes(chunk_size=65536):
                buf.extend(chunk)
                if len(buf) > MAX_DOWNLOAD_AUDIO_BYTES:
                    return None

            if len(buf) <= 2048:
                return None
            raw = bytes(buf)
            low = url.lower()
            ext = _detect_audio_ext(raw) or next((e for e in AUDIO_EXTS if e in low), None)
            if ext or ctype.startswith("audio/"):
                return raw, ext or ".wav"
    except Exception as exc:
        logger.warning("Audio URL fetch failed (%s): %s", url[:80], exc)
    return None


def _extract_audio(obj, token: str, base_url: str) -> tuple[bytes, str] | None:
    if isinstance(obj, bytes) and len(obj) > 1024:
        ext = _detect_audio_ext(obj)
        return (obj, ext) if ext else None

    if isinstance(obj, str):
        s = obj.strip()
        if not s:
            return None
        if (s.startswith("{") and s.endswith("}")) or (s.startswith("[") and s.endswith("]")):
            try:
                return _extract_audio(json.loads(s), token, base_url)
            except Exception:
                pass

        b64_hit = _try_decode_b64(s)
        if b64_hit:
            return b64_hit

        if len(s) < 512:
            try:
                if os.path.isfile(s) and os.path.getsize(s) <= MAX_DOWNLOAD_AUDIO_BYTES:
                    with open(s, "rb") as f:
                        raw = f.read()
                    ext = _detect_audio_ext(raw) or (
                        os.path.splitext(s.lower())[1] if s.lower().endswith(AUDIO_EXTS) else None
                    )
                    if ext and len(raw) > 1024:
                        if _is_in_temp_dir(s):
                            try:
                                os.remove(s)
                            except OSError:
                                pass
                        return raw, ext
            except OSError:
                pass

        low = s.lower()
        is_rel = s.startswith(("/gradio_api/file=", "/file=", "/media/", "/audio/"))
        is_abs = s.startswith(("http://", "https://")) and any(
            k in low for k in (AUDIO_EXTS + ("/file=", "audio", "download", ".hf.space"))
        )
        if is_rel or is_abs:
            url = f"{base_url.rstrip('/')}{s}" if is_rel else s
            return _download_audio_url_bounded(url, token, base_url)
        return None

    if isinstance(obj, dict):
        priority = ("audio", "audio_url", "audio_base64", "audio_b64", "wav", "mp3", "file", "path", "url", "data", "value")
        for k in priority:
            if k in obj:
                hit = _extract_audio(obj[k], token, base_url)
                if hit:
                    return hit
        for k, v in obj.items():
            if k not in priority:
                hit = _extract_audio(v, token, base_url)
                if hit:
                    return hit
        return None

    if isinstance(obj, (list, tuple)):
        for item in obj:
            hit = _extract_audio(item, token, base_url)
            if hit:
                return hit
    return None


def _score_endpoint(meta: dict, ep_name: str = "") -> int:
    params = meta.get("parameters") or []
    returns = meta.get("returns") or []
    score = 0
    en = ep_name.lower()
    if any(w in en for w in ("clear", "reset", "stop", "cancel", "example", "load", "tab", "toggle")):
        score -= 10
    if any(w in en for w in ("studio", "gen", "create", "music", "song", "flash", "compose", "stream")):
        score += 4
    for r in returns:
        if "audio" in f"{r.get('component', '')} {r.get('label', '')}".lower():
            score += 8
    for p in params:
        key = f"{p.get('parameter_name') or ''} {p.get('label') or ''}".lower()
        if any(w in key for w in ("prompt", "caption", "desc", "style", "tag")):
            score += 4
        if "lyric" in key:
            score += 3
        if any(w in key for w in ("duration", "length", "sec")):
            score += 2
    return score


def _pick_endpoint(api_info: dict, space_id: str) -> tuple[str, str | int, list[dict]]:
    named = api_info.get("named_endpoints") or {}
    unnamed = api_info.get("unnamed_endpoints") or {}
    if HF_MUSIC_API_NAME and HF_MUSIC_API_NAME in named:
        return "api_name", HF_MUSIC_API_NAME, named[HF_MUSIC_API_NAME].get("parameters", [])

    candidates = [
        (_score_endpoint(m, str(k)) + 1, "api_name", k, m.get("parameters", []))
        for k, m in named.items()
    ] + [
        (_score_endpoint(m, ""), "fn_index", int(k), m.get("parameters", []))
        for k, m in unnamed.items()
    ]
    if not candidates:
        raise _SpaceUnavailableError(f"{space_id.split('/')[-1]}: API closed/empty")

    candidates.sort(key=lambda x: x[0], reverse=True)
    _, mode, ident, params = candidates[0]
    return mode, ident, params


def _build_args(params: list[dict], prompt: str, lyrics: str, duration: int) -> tuple[list, dict]:
    args, kwargs, prompt_done = [], {}, False
    for p in params:
        pname = p.get("parameter_name") or ""
        key = f"{pname} {p.get('label') or ''}".lower()
        ptype = str((p.get("python_type") or {}).get("type", "")).lower()

        if not prompt_done and any(w in key for w in ("prompt", "caption", "desc", "style", "tag")):
            val, prompt_done = prompt, True
        elif "lyric" in key:
            val = lyrics or ""
        elif any(w in key for w in ("duration", "length", "sec")) and any(t in ptype for t in ("int", "float", "number")):
            val = float(duration) if "float" in ptype else int(duration)
        elif "instrumental" in key and "bool" in ptype:
            val = not bool(lyrics)
        elif p.get("parameter_has_default"):
            val = p.get("parameter_default")
        elif "str" in ptype:
            val = ""
        elif "bool" in ptype:
            val = False
        elif "int" in ptype or "float" in ptype:
            val = 0
        else:
            val = None

        args.append(val)
        if pname:
            kwargs[pname] = val
    return args, kwargs


def _collect_stream_audio(
    client: Client,
    mode: str,
    ident: str | int,
    params: list[dict],
    prompt: str,
    lyrics: str,
    duration: int,
    token: str,
    cancel_event: threading.Event,
) -> tuple[bytes, str]:
    if cancel_event.is_set():
        raise _MusicCancelledError("Music generation cancelled")

    args, kwargs = _build_args(params, prompt, lyrics, duration)
    if mode == "api_name":
        job = client.submit(**kwargs, api_name=ident) if len(kwargs) == len(params) else client.submit(*args, api_name=ident)
    else:
        job = client.submit(*args, fn_index=int(ident))

    t0 = time.monotonic()
    while not job.done():
        if cancel_event.is_set():
            try:
                job.cancel()
            except Exception:
                pass
            raise _MusicCancelledError("Music generation cancelled")
        if time.monotonic() - t0 > ATTEMPT_TIMEOUT:
            try:
                job.cancel()
            except Exception:
                pass
            raise RuntimeError(f"HF Space timeout ({ATTEMPT_TIMEOUT}s)")
        time.sleep(0.5)

    outs_attr = getattr(job, "outputs", None)
    raw_items = list(outs_attr() if callable(outs_attr) else (outs_attr or []))

    final_res = None
    try:
        final_res = job.result(timeout=5)
    except Exception:
        if not raw_items:
            raise

    if final_res is not None and (not raw_items or raw_items[-1] != final_res):
        raw_items.append(final_res)

    base_url = str(getattr(client, "src", "") or "")
    found: list[tuple[bytes, str]] = []
    samples: list[str] = []
    for item in raw_items:
        hit = _extract_audio(item, token, base_url)
        if hit:
            found.append(hit)
        else:
            samples.append(repr(item)[:90])

    if not found:
        sample_str = " | ".join(samples[-2:]) if samples else "empty"
        raise RuntimeError(f"No audio in output; got: {sample_str[:110]}")

    if len(found) >= 3 and all(ext == ".mp3" for _, ext in found) and len(found[-1][0]) < len(found[0][0]) * 1.5:
        return b"".join(b for b, _ in found), ".mp3"
    return max(found, key=lambda x: len(x[0]))


def _open_gradio_client(space_id: str, tok: str) -> Client:
    try:
        return Client(space_id, token=tok, httpx_kwargs={"timeout": 30.0})
    except TypeError:
        try:
            return Client(space_id, token=tok)
        except TypeError:
            return Client(space_id, hf_token=tok)


def _sync_generate_flash(
    prompt: str, lyrics: str, duration: int, cancel_event: threading.Event
) -> tuple[bytes, str, str]:
    tokens = _get_ordered_tokens()
    if not tokens:
        raise RuntimeError(
            f"⏳ سهمیه سرورهای ساخت موزیک موقتاً پر شده است؛ لطفاً حدود {_soonest_wait_text()} دیگر دوباره امتحان کنید."
        )

    errors: list[str] = []
    quota_hits = 0

    for space_id in HF_SPACES:
        if cancel_event.is_set():
            raise _MusicCancelledError("Music generation cancelled")
        short_sp = space_id.split("/")[-1]
        for acc_num, tok in tokens:
            if cancel_event.is_set():
                raise _MusicCancelledError("Music generation cancelled")
            if _is_token_cooling(tok):
                continue
            client: Client | None = None
            try:
                client = _open_gradio_client(space_id, tok)

                try:
                    api_info = client.view_api(all_endpoints=True, return_format="dict")
                except TypeError:
                    api_info = client.view_api(return_format="dict")

                mode, ident, params = _pick_endpoint(api_info, space_id)

                try:
                    audio_bytes, ext = _collect_stream_audio(
                        client, mode, ident, params, prompt, lyrics, duration, tok, cancel_event
                    )
                    used_dur = duration
                except _MusicCancelledError:
                    raise
                except Exception as inner_exc:
                    inner_s = str(inner_exc)
                    left_s = _parse_quota_left(inner_s) if _is_quota_error(inner_s) else None
                    # اگر اکانت هنوز حداقل ۴۵ ثانیه سهمیه داشت، یک‌بار با ۲۵ ثانیه امتحان کن تا سهمیه هدر نرود
                    if left_s is not None and left_s >= 45 and duration > 25:
                        logger.info("Retrying %s Acc#%d with 25s (%ds quota left)", short_sp, acc_num, left_s)
                        audio_bytes, ext = _collect_stream_audio(
                            client, mode, ident, params, prompt, lyrics, 25, tok, cancel_event
                        )
                        used_dur = 25
                    else:
                        raise

                logger.info(
                    "Music generated via %s Acc#%d (%ds): %.2f MB (%s)",
                    short_sp, acc_num, used_dur, len(audio_bytes) / 1048576, ext,
                )
                return audio_bytes, ext, f"{short_sp} (Acc #{acc_num} - {used_dur}s)"

            except _MusicCancelledError:
                raise
            except _SpaceUnavailableError as exc:
                errors.append(str(exc))
                break
            except Exception as exc:
                err_s = str(exc)
                logger.warning("Music fail [%s | Acc #%d]: %s", space_id, acc_num, err_s[:200])
                if _is_quota_error(err_s):
                    wait_sec = _parse_quota_wait(err_s)
                    _set_token_cooldown(tok, wait_sec)
                    quota_hits += 1
                    errors.append(f"{short_sp}#A{acc_num}: quota ({_format_wait_fa(wait_sec)})")
                    continue
                if _is_auth_error(err_s):
                    _set_token_cooldown(tok, AUTH_ERROR_COOLDOWN)
                    errors.append(f"{short_sp}#A{acc_num}: auth")
                    continue
                errors.append(f"{short_sp}#A{acc_num}: {err_s[:80]}")
                if any(k in err_s.lower() for k in ("404", "repositorynotfound", "not found", "sleeping", "paused")):
                    break
                continue
            finally:
                if client is not None:
                    close_fn = getattr(client, "close", None)
                    if callable(close_fn):
                        try:
                            close_fn()
                        except Exception:
                            pass

        # اگر همه اکانت‌ها در استراحت رفتند، چک کردن Space بعدی بی‌فایده است
        if _all_tokens_cooling():
            break

    if quota_hits > 0 and _all_tokens_cooling():
        raise RuntimeError(
            f"⏳ سهمیه سرورهای ساخت موزیک در حال حاضر پر شده است؛ لطفاً حدود {_soonest_wait_text()} دیگر دوباره امتحان کنید."
        )

    raise RuntimeError(f"ساخت موزیک ناموفق بود ({' | '.join(errors[-2:])[:160]})")


async def _build_music_prompt(user_prompt: str) -> str:
    """ترجمه اختصاصی درخواست کاربر به تگ‌های دقیق موسیقی (بدون پرامپت عکاسی)"""
    sys_msg = (
        "You are an expert music producer. Convert the user's request into a concise, rich English music prompt "
        "specifying ONLY genre, mood, instruments, tempo (BPM), and audio production style (e.g. 'high-energy electronic dance, "
        "punchy synth bass, driving drums, 128 BPM, crisp studio mastering'). NEVER mention photography, images, or visuals. "
        "Return ONLY the English music prompt."
    )
    # اولویت با مدل‌های سریع (Groq -> Gemini) تا هم تأخیر کم شود و هم سقف توکن توسط مدل‌های استدلالی مصرف نشود
    translators: list[tuple] = []
    if groq_client:
        translators.append((groq_client, GROQ_ROUTER_MODEL, "Groq"))
    for p in PROVIDERS:
        if p["models"] and p["name"] != "Groq" and "gemini" in p["name"].lower():
            translators.append((p["client"], p["models"][0], p["name"]))
    for p in PROVIDERS:
        if p["models"] and all(t[2] != p["name"] for t in translators):
            translators.append((p["client"], p["models"][0], p["name"]))

    for client, model, _ in translators:
        try:
            resp = await asyncio.wait_for(
                client.chat.completions.create(
                    model=model,
                    messages=[
                        {"role": "system", "content": sys_msg},
                        {"role": "user", "content": user_prompt},
                    ],
                    temperature=0.4,
                    max_tokens=300,
                ),
                timeout=15.0,
            )
            if resp.choices and resp.choices[0].message:
                out = (resp.choices[0].message.content or "").strip().strip('"')
                if out:
                    logger.info("Music prompt built: %s", out[:120])
                    return out
        except Exception as exc:
            logger.warning("Music prompt build failed: %s", exc)
    return user_prompt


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


async def _compress_to_mp3(raw_bytes: bytes, ext: str) -> tuple[bytes, str]:
    """فشرده‌سازی به MP3 باکیفیت ۱۹۲kbps + ثبت تگ‌های ID3v2.3 (اسم آهنگ و @AIOctabot)"""
    in_path, out_path = "", ""
    try:
        with tempfile.NamedTemporaryFile(suffix=ext or ".wav", dir="/tmp", delete=False) as f:
            f.write(raw_bytes)
            in_path = f.name
        out_path = f"{in_path}.mp3"

        proc = await asyncio.create_subprocess_exec(
            "ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-i", in_path,
            "-vn", "-c:a", "libmp3lame", "-b:a", "192k", "-ar", "44100",
            "-id3v2_version", "3",
            "-metadata", f"title=ساخته شده توسط {BRAND_NAME}",
            "-metadata", f"artist={BOT_USERNAME}",
            out_path,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            _, stderr = await asyncio.wait_for(proc.communicate(), timeout=45.0)
        except (asyncio.TimeoutError, asyncio.CancelledError):
            await _terminate_proc(proc)
            if isinstance(asyncio.current_task(), asyncio.Task) and asyncio.current_task().cancelled():
                raise
            logger.warning("MP3 compression timed out; sending original audio")
            return raw_bytes, ext

        if proc.returncode == 0 and os.path.exists(out_path):
            with open(out_path, "rb") as f_out:
                mp3_data = f_out.read()
            if len(mp3_data) > 4096:
                logger.info(
                    "Compressed music %.2f MB -> %.2f MB (.mp3)",
                    len(raw_bytes) / 1048576,
                    len(mp3_data) / 1048576,
                )
                return mp3_data, ".mp3"
        logger.warning("ffmpeg mp3 encode failed: %s", stderr.decode(errors="ignore")[:150])
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        logger.warning("MP3 compression skipped: %s", exc)
    finally:
        for p in (in_path, out_path):
            if p and os.path.exists(p):
                try:
                    os.remove(p)
                except OSError:
                    pass

    return raw_bytes, ext


async def generate_music(user_prompt: str, style_tags: str = "", lyrics: str = "") -> tuple[bytes, str, str, str]:
    desc = style_tags.strip() or await _build_music_prompt(user_prompt)
    clean_lyrics = "" if lyrics.strip().lower() in ("", "[instrumental]", "instrumental") else lyrics.strip()
    cancel_event = threading.Event()
    try:
        audio_bytes, ext, info = await asyncio.wait_for(
            asyncio.to_thread(_sync_generate_flash, desc, clean_lyrics, MUSIC_DURATION, cancel_event),
            timeout=240.0,
        )
    except (asyncio.TimeoutError, asyncio.CancelledError):
        cancel_event.set()
        raise
    audio_bytes, ext = await _compress_to_mp3(audio_bytes, ext)
    return audio_bytes, ext, desc, info

# END_OF_MUSIC_FILE
