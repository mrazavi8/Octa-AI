import asyncio
import logging
import os
import time
import httpx
from gradio_client import Client

from config import clean_env
from services.media import enhance_prompt_to_english

logger = logging.getLogger(__name__)

COOLDOWN_SECONDS = 3600
AUDIO_EXTS = (".wav", ".mp3", ".flac", ".ogg", ".m4a")


class _SpaceUnavailableError(RuntimeError):
    """خطای سطح Space (نباید روی بقیه اکانت‌ها تکرار شود)"""


def _load_tokens() -> list[str]:
    raw = clean_env("HF_TOKENS")
    tokens = [t.strip() for t in raw.split(",") if t.strip()]
    single = clean_env("HF_TOKEN")
    if single and single not in tokens:
        tokens.append(single)
    return tokens


def _load_spaces() -> list[str]:
    raw = clean_env(
        "HF_MUSIC_SPACES",
        "ACE-Music/ACE-Music-V1-Flash,akhaliq/flash-demo,directedbykobyperez/ACE-Music-V1-Flash-Create",
    )
    return [s.strip() for s in raw.split(",") if s.strip()]


HF_TOKEN_POOL: list[str] = _load_tokens()
HF_SPACES: list[str] = _load_spaces()
HF_MUSIC_API_NAME: str = clean_env("HF_MUSIC_API_NAME")
MUSIC_DURATION: int = int(clean_env("MUSIC_DURATION", "60") or "60")

_rr_index: int = 0
_cooldowns: dict[str, float] = {}


def get_music_pool_status() -> str:
    if not HF_TOKEN_POOL:
        return "❌ هیچ توکنی در HF_TOKENS تعریف نشده"
    now = time.monotonic()
    ready = sum(1 for t in HF_TOKEN_POOL if _cooldowns.get(t, 0) <= now)
    cooling = len(HF_TOKEN_POOL) - ready
    return f"✅ {ready} اکانت آماده | ⏳ {cooling} در استراحت (کل: {len(HF_TOKEN_POOL)})"


def _get_ordered_tokens() -> list[tuple[int, str]]:
    global _rr_index
    if not HF_TOKEN_POOL:
        return []
    now = time.monotonic()
    n = len(HF_TOKEN_POOL)
    start = _rr_index % n
    _rr_index = (_rr_index + 1) % n
    return [
        (((start + i) % n) + 1, HF_TOKEN_POOL[(start + i) % n])
        for i in range(n)
        if _cooldowns.get(HF_TOKEN_POOL[(start + i) % n], 0) <= now
    ]


def _is_quota_error(err_text: str) -> bool:
    low = err_text.lower()
    return any(k in low for k in ("quota", "zerogpu", "429", "rate limit", "exceeded", "too many"))


def _score_endpoint(meta: dict, ep_name: str = "") -> int:
    params = meta.get("parameters") or []
    returns = meta.get("returns") or []
    score = 0
    en = ep_name.lower()

    if any(w in en for w in ("clear", "reset", "stop", "cancel", "example", "load", "tab", "toggle")):
        score -= 10
    if any(w in en for w in ("gen", "create", "music", "song", "flash", "compose", "run", "call", "predict")):
        score += 3

    for r in returns:
        r_info = f"{r.get('component', '')} {r.get('label', '')}".lower()
        if "audio" in r_info:
            score += 8
        elif "file" in r_info:
            score += 2

    for p in params:
        key = f"{p.get('parameter_name') or ''} {p.get('label') or ''} {p.get('component') or ''}".lower()
        if any(w in key for w in ("prompt", "caption", "desc", "style", "tag", "text")):
            score += 4
        if "lyric" in key:
            score += 3
        if any(w in key for w in ("duration", "length", "sec")):
            score += 2

    return score


def _pick_endpoint(api_info: dict, space_id: str) -> tuple[str, str | int, list[dict]]:
    named = api_info.get("named_endpoints") or {}
    unnamed = api_info.get("unnamed_endpoints") or {}

    if HF_MUSIC_API_NAME:
        if HF_MUSIC_API_NAME in named:
            return "api_name", HF_MUSIC_API_NAME, named[HF_MUSIC_API_NAME].get("parameters", [])
        if HF_MUSIC_API_NAME.isdigit() and int(HF_MUSIC_API_NAME) in unnamed:
            idx = int(HF_MUSIC_API_NAME)
            return "fn_index", idx, unnamed[idx].get("parameters", [])

    candidates: list[tuple[int, str, str | int, list[dict]]] = []
    for ep_name, meta in named.items():
        sc = _score_endpoint(meta, str(ep_name)) + 1
        candidates.append((sc, "api_name", ep_name, meta.get("parameters", [])))
    for fn_idx, meta in unnamed.items():
        sc = _score_endpoint(meta, "")
        candidates.append((sc, "fn_index", int(fn_idx), meta.get("parameters", [])))

    if not candidates:
        raise _SpaceUnavailableError(f"{space_id.split('/')[-1]}: API closed/empty")

    candidates.sort(key=lambda x: x[0], reverse=True)
    _, mode, ident, params = candidates[0]
    logger.info("Selected endpoint on %s -> %s=%s (score=%d)", space_id, mode, ident, candidates[0][0])
    return mode, ident, params


def _value_for_param(p: dict, prompt: str, lyrics: str, duration: int, prompt_done: bool) -> tuple[object, bool]:
    key = f"{p.get('parameter_name') or ''} {p.get('label') or ''}".lower()
    comp = str(p.get("component") or "").lower()
    ptype = str((p.get("python_type") or {}).get("type", "")).lower()

    if not prompt_done and any(w in key for w in ("prompt", "caption", "desc", "style", "tag")):
        return prompt, True
    if "lyric" in key:
        return lyrics or "", prompt_done
    if any(w in key for w in ("duration", "length", "sec")) and any(t in ptype for t in ("int", "float", "number")):
        return (float(duration) if "float" in ptype else int(duration)), prompt_done
    if "instrumental" in key and "bool" in ptype:
        return (not bool(lyrics)), prompt_done
    if not prompt_done and "textbox" in comp and not p.get("parameter_has_default"):
        return prompt, True

    if p.get("parameter_has_default"):
        return p.get("parameter_default"), prompt_done
    if "str" in ptype:
        return "", prompt_done
    if "bool" in ptype:
        return False, prompt_done
    if "int" in ptype or "float" in ptype:
        return 0, prompt_done
    return None, prompt_done


def _run_predict(client: Client, mode: str, ident: str | int, params: list[dict], prompt: str, lyrics: str, duration: int):
    args: list = []
    kwargs: dict = {}
    prompt_done = False

    for p in params:
        val, prompt_done = _value_for_param(p, prompt, lyrics, duration, prompt_done)
        args.append(val)
        pname = p.get("parameter_name")
        if pname:
            kwargs[pname] = val

    if mode == "api_name":
        if len(kwargs) == len(params):
            return client.predict(**kwargs, api_name=ident)
        return client.predict(*args, api_name=ident)
    return client.predict(*args, fn_index=int(ident))


def _extract_audio(obj, token: str) -> tuple[bytes, str] | None:
    if isinstance(obj, str):
        low = obj.lower()
        if os.path.exists(obj) and low.endswith(AUDIO_EXTS):
            ext = os.path.splitext(low)[1] or ".wav"
            try:
                with open(obj, "rb") as f:
                    return f.read(), ext
            finally:
                try:
                    os.remove(obj)
                except OSError:
                    pass
        if obj.startswith(("http://", "https://")) and any(e in low for e in AUDIO_EXTS):
            r = httpx.get(obj, headers={"Authorization": f"Bearer {token}"}, timeout=60.0, follow_redirects=True)
            if r.status_code == 200 and len(r.content) > 4096:
                ext = next((e for e in AUDIO_EXTS if e in low), ".wav")
                return r.content, ext
    elif isinstance(obj, dict):
        for k in ("path", "url", "audio", "value"):
            if k in obj:
                found = _extract_audio(obj[k], token)
                if found:
                    return found
        for v in obj.values():
            found = _extract_audio(v, token)
            if found:
                return found
    elif isinstance(obj, (list, tuple)):
        for item in obj:
            found = _extract_audio(item, token)
            if found:
                return found
    return None


def _sync_generate_flash(prompt: str, lyrics: str, duration: int) -> tuple[bytes, str, str]:
    tokens = _get_ordered_tokens()
    if not tokens:
        raise RuntimeError("سهمیه همه اکانت‌های ساخت موزیک موقتاً پر شده است؛ لطفاً ساعتی دیگر امتحان کنید.")

    errors: list[str] = []
    for space_id in HF_SPACES:
        short_sp = space_id.split("/")[-1]
        for acc_num, tok in tokens:
            if _cooldowns.get(tok, 0) > time.monotonic():
                continue
            try:
                try:
                    client = Client(space_id, token=tok)
                except TypeError:
                    client = Client(space_id, hf_token=tok)

                try:
                    api_info = client.view_api(all_endpoints=True, return_format="dict")
                except TypeError:
                    api_info = client.view_api(return_format="dict")

                mode, ident, params = _pick_endpoint(api_info, space_id)
                res = _run_predict(client, mode, ident, params, prompt, lyrics, duration)

                found = _extract_audio(res, tok)
                if found:
                    audio_bytes, ext = found
                    return audio_bytes, ext, f"{short_sp} (Acc #{acc_num})"
                raise RuntimeError("No audio in output")

            except _SpaceUnavailableError as exc:
                logger.warning("Space skipped [%s]: %s", space_id, exc)
                errors.append(str(exc))
                break  # بلافاصله برو سراغ Space بعدی
            except Exception as exc:
                err_s = str(exc)
                logger.warning("Music fail [%s | Acc #%d]: %s", space_id, acc_num, err_s[:180])
                errors.append(f"{short_sp}#A{acc_num}: {err_s[:55]}")
                if _is_quota_error(err_s):
                    _cooldowns[tok] = time.monotonic() + COOLDOWN_SECONDS
                    continue
                if any(k in err_s.lower() for k in ("404", "repositorynotfound", "not found", "sleeping", "paused")):
                    break
                continue

    raise RuntimeError(f"ساخت موزیک ناموفق بود ({' | '.join(errors[-3:])[:160]})")


async def generate_music(user_prompt: str, style_tags: str = "", lyrics: str = "") -> tuple[bytes, str, str, str]:
    desc = style_tags.strip() or await enhance_prompt_to_english(
        f"Write a rich English music description (genre, mood, instruments, tempo BPM, studio quality) for: {user_prompt}"
    )
    clean_lyrics = "" if lyrics.strip().lower() in ("", "[instrumental]", "instrumental") else lyrics.strip()
    audio_bytes, ext, info = await asyncio.wait_for(
        asyncio.to_thread(_sync_generate_flash, desc, clean_lyrics, MUSIC_DURATION),
        timeout=180.0,
    )
    return audio_bytes, ext, desc, info

# END_OF_MUSIC_FILE
