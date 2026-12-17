import asyncio
import logging
import os
import time
import httpx
from gradio_client import Client

from config import clean_env
from services.media import enhance_prompt_to_english

logger = logging.getLogger(__name__)

COOLDOWN_SECONDS = 3600  # یک ساعت استراحت برای توکنی که سهمیه ZeroGPU آن تمام شود
AUDIO_EXTS = (".wav", ".mp3", ".flac", ".ogg", ".m4a")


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
    """گزارش وضعیت اکانت‌های Hugging Face برای نمایش در دستور /debug"""
    if not HF_TOKEN_POOL:
        return "❌ هیچ توکنی در HF_TOKENS تعریف نشده"
    now = time.monotonic()
    ready = sum(1 for t in HF_TOKEN_POOL if _cooldowns.get(t, 0) <= now)
    cooling = len(HF_TOKEN_POOL) - ready
    return f"✅ {ready} اکانت آماده | ⏳ {cooling} در استراحت (کل: {len(HF_TOKEN_POOL)})"


def _get_ordered_tokens() -> list[tuple[int, str]]:
    """انتخاب چرخشی (Round-Robin) توکن‌های سالم بدون Cooldown"""
    global _rr_index
    if not HF_TOKEN_POOL:
        return []
    now = time.monotonic()
    n = len(HF_TOKEN_POOL)
    start = _rr_index % n
    _rr_index = (_rr_index + 1) % n

    ordered = []
    for offset in range(n):
        idx = (start + offset) % n
        tok = HF_TOKEN_POOL[idx]
        if _cooldowns.get(tok, 0) <= now:
            ordered.append((idx + 1, tok))
    return ordered


def _is_quota_error(err_text: str) -> bool:
    low = err_text.lower()
    return any(k in low for k in ("quota", "zerogpu", "429", "rate limit", "exceeded", "too many"))


def _pick_endpoint(api_info: dict) -> tuple[str, list[dict]]:
    named = api_info.get("named_endpoints") or {}
    if HF_MUSIC_API_NAME and HF_MUSIC_API_NAME in named:
        return HF_MUSIC_API_NAME, named[HF_MUSIC_API_NAME].get("parameters", [])

    best_ep, best_params, best_score = "", [], -1
    for ep_name, meta in named.items():
        params = meta.get("parameters", [])
        score = 0
        en = ep_name.lower()
        if any(w in en for w in ("gen", "create", "music", "song", "flash", "compose", "call")):
            score += 3
        for p in params:
            key = f"{p.get('parameter_name', '')} {p.get('label', '')}".lower()
            if any(w in key for w in ("prompt", "caption", "desc", "style", "tag")):
                score += 4
            if "lyric" in key:
                score += 3
            if any(w in key for w in ("duration", "length", "sec")):
                score += 2
        if score > best_score:
            best_ep, best_params, best_score = ep_name, params, score

    if not best_ep:
        raise RuntimeError("No valid Gradio endpoint found on Space")
    return best_ep, best_params


def _build_kwargs(params: list[dict], prompt: str, lyrics: str, duration: int) -> dict:
    kwargs: dict = {}
    prompt_filled = False
    for p in params:
        pname = p.get("parameter_name")
        if not pname:
            continue
        key = f"{pname} {p.get('label', '')}".lower()
        ptype = str((p.get("python_type") or {}).get("type", "")).lower()

        if not prompt_filled and any(w in key for w in ("prompt", "caption", "desc", "style", "tag")):
            kwargs[pname] = prompt
            prompt_filled = True
        elif "lyric" in key:
            kwargs[pname] = lyrics or ""
        elif any(w in key for w in ("duration", "length", "sec")) and any(t in ptype for t in ("int", "float", "number")):
            kwargs[pname] = float(duration) if "float" in ptype else int(duration)
        elif "instrumental" in key and "bool" in ptype:
            kwargs[pname] = not bool(lyrics)
        elif not p.get("parameter_has_default"):
            if "str" in ptype:
                kwargs[pname] = ""
            elif "bool" in ptype:
                kwargs[pname] = False
            elif "int" in ptype or "float" in ptype:
                kwargs[pname] = 0
            else:
                kwargs[pname] = None
    return kwargs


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
        for acc_num, tok in tokens:
            if _cooldowns.get(tok, 0) > time.monotonic():
                continue
            try:
                try:
                    client = Client(space_id, token=tok)
                except TypeError:
                    client = Client(space_id, hf_token=tok)

                api_info = client.view_api(return_format="dict")
                ep_name, params = _pick_endpoint(api_info)
                kwargs = _build_kwargs(params, prompt, lyrics, duration)
                res = client.predict(**kwargs, api_name=ep_name)

                found = _extract_audio(res, tok)
                if found:
                    audio_bytes, ext = found
                    return audio_bytes, ext, f"{space_id} (Acc #{acc_num})"
                raise RuntimeError("خروجی صوتی در پاسخ Space یافت نشد")
            except Exception as exc:
                err_s = str(exc)
                logger.warning("Music fail [%s | Acc #%d]: %s", space_id, acc_num, err_s[:160])
                errors.append(f"Acc#{acc_num}: {err_s[:70]}")
                if _is_quota_error(err_s):
                    _cooldowns[tok] = time.monotonic() + COOLDOWN_SECONDS
                    continue  # بلافاصله اکانت بعدی را امتحان کن
                if "404" in err_s or "RepositoryNotFound" in err_s or "not found" in err_s.lower():
                    break  # این Space مشکل دارد؛ برو سراغ Space بعدی
                continue

    raise RuntimeError(f"ساخت موزیک ناموفق بود ({' | '.join(errors[-3:])[:160]})")


async def generate_music(user_prompt: str, style_tags: str = "", lyrics: str = "") -> tuple[bytes, str, str, str]:
    """تولید موزیک با ACE-Music-V1-Flash؛ خروجی: (بایت صوت، پسوند، توصیف سبک، اطلاعات سرور)"""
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
