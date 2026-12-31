from __future__ import annotations

import asyncio
import logging
import re
import time
from collections import deque

from openai import (
    APIConnectionError,
    APITimeoutError,
    AsyncOpenAI,
    AuthenticationError,
    NotFoundError,
    PermissionDeniedError,
    RateLimitError,
)
from telegram import Message
from telegram.error import TelegramError

from config import PROVIDERS, STREAM_EDIT_INTERVAL, SYSTEM_PROMPT, clean_env
from handlers.state import bot_state
from handlers.utils import _record_history_turn, _sanitize_model_leak, send_message_draft

logger = logging.getLogger(__name__)

NON_RETRY_STREAM_ERRORS = (
    APITimeoutError,
    APIConnectionError,
    AuthenticationError,
    PermissionDeniedError,
    RateLimitError,
    NotFoundError,
    TimeoutError,
    asyncio.TimeoutError,
)

DRAFT_STREAM_INTERVAL = 0.25
GUEST_STREAM_INTERVAL = 1.6
MODEL_COOLDOWN_SECONDS = 900
AUTH_COOLDOWN_SECONDS = 3600

CHAT_PROVIDER_ORDER = clean_env("CHAT_PROVIDER_ORDER", "tooken,groq,gemini")
FAST_CHAT_PROVIDER_ORDER = clean_env("FAST_CHAT_PROVIDER_ORDER", "groq,gemini,tooken")


def _get_ordered_providers(is_fast: bool = False) -> list[dict]:
    raw_order = FAST_CHAT_PROVIDER_ORDER if is_fast else CHAT_PROVIDER_ORDER
    order_tokens = [t.strip().lower() for t in raw_order.split(",") if t.strip()]
    if not order_tokens:
        return list(PROVIDERS)

    def _rank(provider: dict) -> int:
        pname = provider["name"].lower()
        for idx, tok in enumerate(order_tokens):
            if tok in pname:
                return idx
        return len(order_tokens)

    return sorted(PROVIDERS, key=_rank)


def _get_models_for_provider(provider: dict, is_fast: bool = False) -> list[str]:
    models = list(provider["models"])
    if not is_fast:
        return models
    heavy_tags = ("argon", "astra", "pro", "opus", "sonnet", "r1", "o1", "o3", "120b")
    fast_list = [m for m in models if not any(t in m.lower() for t in heavy_tags)]
    slow_list = [m for m in models if any(t in m.lower() for t in heavy_tags)]
    return fast_list + slow_list


def get_model_timeouts(model: str, has_image: bool, is_fast: bool = False) -> tuple[float, float]:
    if is_fast:
        return (5.0, 12.0)
    low = model.lower()
    if any(k in low for k in ("pro", "argon", "astra", "claude")):
        return (14.0, 35.0) if has_image else (8.0, 26.0)
    return (11.0, 25.0) if has_image else (6.0, 18.0)


async def call_model(
    client: AsyncOpenAI,
    model: str,
    messages: list[dict],
    status_message: Message | None,
    has_image: bool,
    chat_id: int,
    draft_id: int | None = None,
    first_token_event: asyncio.Event | None = None,
    is_fast: bool = False,
    on_stream_text=None,
) -> tuple[str, float]:
    first_tok_timeout, req_timeout = get_model_timeouts(model, has_image, is_fast)
    ttft = 0.0

    async def _run_stream() -> str:
        nonlocal ttft
        collected = ""
        last_edit = 0.0
        t0 = time.monotonic()

        stream = await asyncio.wait_for(
            client.chat.completions.create(
                model=model,
                messages=messages,
                temperature=0.6,
                stream=True,
                timeout=req_timeout,
            ),
            timeout=first_tok_timeout,
        )
        aiter = stream.__aiter__()
        try:
            while True:
                if not collected:
                    wait_left = first_tok_timeout - (time.monotonic() - t0)
                    if wait_left <= 0:
                        raise asyncio.TimeoutError(f"تایم‌اوت شروع پاسخ ({first_tok_timeout:.0f}s)")
                    step_timeout = wait_left
                else:
                    step_timeout = req_timeout

                try:
                    chunk = await asyncio.wait_for(aiter.__anext__(), timeout=step_timeout)
                except StopAsyncIteration:
                    break

                if not getattr(chunk, "choices", None):
                    continue
                delta_obj = chunk.choices[0].delta
                delta = getattr(delta_obj, "content", None) if delta_obj else None
                if not delta:
                    continue

                if not collected:
                    ttft = time.monotonic() - t0
                    if first_token_event and not first_token_event.is_set():
                        first_token_event.set()

                collected += delta
                now = time.monotonic()

                if draft_id is not None:
                    if (now - last_edit >= DRAFT_STREAM_INTERVAL or last_edit == 0.0) and len(collected) < 3950:
                        safe_preview = _sanitize_model_leak(collected).replace("**", "")
                        await send_message_draft(chat_id, draft_id, safe_preview)
                        last_edit = now
                elif status_message is not None:
                    if (
                        len(collected) >= 12
                        and now - last_edit >= STREAM_EDIT_INTERVAL
                        and len(collected) < 3900
                    ):
                        try:
                            safe_preview = _sanitize_model_leak(collected).replace("**", "")
                            await status_message.edit_text(safe_preview + " ▌")
                            last_edit = now
                        except TelegramError:
                            pass
                elif on_stream_text is not None:
                    if (
                        len(collected) >= 18
                        and now - last_edit >= GUEST_STREAM_INTERVAL
                        and len(collected) < 3400
                    ):
                        safe_preview = _sanitize_model_leak(collected).replace("**", "")
                        await on_stream_text(safe_preview + " ▌")
                        last_edit = now
        finally:
            close_fn = getattr(stream, "close", None)
            if callable(close_fn):
                try:
                    await close_fn()
                except Exception:
                    pass
        return _sanitize_model_leak(collected)

    try:
        stream_result = await asyncio.wait_for(_run_stream(), timeout=req_timeout + 10.0)
        if stream_result.strip():
            return stream_result, ttft
    except Exception as stream_exc:
        err_str = str(stream_exc)
        if isinstance(stream_exc, NON_RETRY_STREAM_ERRORS) or any(
            code in err_str for code in ("401", "403", "404", "429", "500", "502", "503", "504")
        ):
            raise

    t1 = time.monotonic()
    response = await asyncio.wait_for(
        client.chat.completions.create(
            model=model,
            messages=messages,
            temperature=0.6,
            stream=False,
            timeout=req_timeout,
        ),
        timeout=req_timeout + 5.0,
    )
    content = (
        response.choices[0].message.content
        if response.choices and response.choices[0].message
        else ""
    )
    if content and content.strip():
        if first_token_event:
            first_token_event.set()
        return _sanitize_model_leak(content), (time.monotonic() - t1)
    raise RuntimeError("پاسخ خالی از سرور دریافت شد.")


def _mark_model_failure(mkey: tuple[str, str], exc: Exception) -> None:
    """کد وضعیت واقعی ملاک است؛ جستجوی خام «404» در متن خطا (مثلاً «Used 5404 tokens») مدل سالم را حذف می‌کرد."""
    code = getattr(exc, "status_code", None)
    if not isinstance(code, int):
        match = re.search(r"\b(401|403|404)\b", str(exc))
        code = int(match.group(1)) if match else 0
    if code == 404:
        bot_state.disabled_models.add(mkey)
    elif code in (401, 403):
        bot_state.model_cooldowns[mkey] = time.monotonic() + AUTH_COOLDOWN_SECONDS
    else:
        bot_state.model_cooldowns[mkey] = time.monotonic() + MODEL_COOLDOWN_SECONDS


async def generate_ai_reply(
    user_id: int,
    chat_id: int,
    prompt_text: str,
    image_data_urls: list[str] | None,
    status_message: Message | None,
    history: deque,
    draft_id: int | None = None,
    first_token_event: asyncio.Event | None = None,
    is_fast: bool = False,
) -> str:
    img_urls = [u for u in (image_data_urls or []) if u][:2]
    has_image = bool(img_urls)
    use_fast = is_fast and not has_image
    ordered = _get_ordered_providers(is_fast=use_fast)
    if not ordered:
        return "⚠️ هیچ کلید API هوش مصنوعی در تنظیمات سرور تعریف نشده است."

    base_messages = [{"role": "system", "content": SYSTEM_PROMPT}] + list(history)
    current_errors: list[str] = []

    for ignore_cooldown in (False, True):
        tried_any = False
        now = time.monotonic()

        for provider in ordered:
            if has_image and not provider.get("supports_vision", False):
                continue

            if has_image:
                content_parts: list[dict] = [{"type": "text", "text": prompt_text}]
                for u in img_urls:
                    content_parts.append({"type": "image_url", "image_url": {"url": u}})
                user_message = {"role": "user", "content": content_parts}
            else:
                user_message = {"role": "user", "content": prompt_text}
            messages = base_messages + [user_message]

            for model in _get_models_for_provider(provider, is_fast=use_fast):
                mkey = (provider["name"], model)
                if mkey in bot_state.disabled_models:
                    continue
                if not ignore_cooldown and bot_state.model_cooldowns.get(mkey, 0) > now:
                    continue

                tried_any = True
                start_time = time.monotonic()
                try:
                    reply, ttft = await call_model(
                        provider["client"],
                        model,
                        messages,
                        status_message,
                        has_image,
                        chat_id=chat_id,
                        draft_id=draft_id,
                        first_token_event=first_token_event,
                        is_fast=use_fast,
                    )
                    elapsed = time.monotonic() - start_time
                    bot_state.model_cooldowns.pop(mkey, None)

                    img_prefix = f"[{len(img_urls)} تصویر پیوست‌شده]\n" if len(img_urls) > 1 else "[تصویر پیوست‌شده]\n"
                    history_entry = f"{img_prefix}{prompt_text}" if has_image else prompt_text
                    await _record_history_turn(user_id, history, history_entry, reply)

                    mode_tag = f"Vision×{len(img_urls)}" if len(img_urls) > 1 else ("Vision" if has_image else ("Fast" if use_fast else "Pro"))
                    bot_state.last_success_info = (
                        f"{provider['name']} ({model} - {mode_tag}) "
                        f"در {elapsed:.2f} ثانیه (شروع: {ttft:.2f}s)"
                    )
                    bot_state.last_errors = current_errors
                    return reply
                except Exception as exc:
                    err_s = str(exc)
                    _mark_model_failure(mkey, exc)

                    short_err = f"{provider['name']} [{model}]: {type(exc).__name__} - {err_s[:140]}"
                    current_errors.append(short_err)
                    logger.warning("خطا در %s", short_err)

        if tried_any:
            break

    bot_state.last_errors = current_errors
    return "الان سرورهای هوش مصنوعی شلوغ هستند؛ لطفاً چند ثانیه دیگر دوباره پیام بدهید."
