from __future__ import annotations

import asyncio
from collections import OrderedDict
from dataclasses import dataclass, field

import httpx

MAX_PICK_CACHE = 250
MAX_TTS_REPLY_CACHE = 300
MAX_VOICE_ORIGIN_CACHE = 350
MAX_SAMPLE_MSG_CACHE = 1000


def lru_put(cache: OrderedDict, key, value, maxsize: int) -> None:
    cache[key] = value
    cache.move_to_end(key)
    while len(cache) > maxsize:
        cache.popitem(last=False)


def lru_get(cache: OrderedDict, key, default=None):
    if key in cache:
        cache.move_to_end(key)
        return cache[key]
    return default


@dataclass
class BotState:
    disabled_models: set[tuple[str, str]] = field(default_factory=set)
    model_cooldowns: dict[tuple[str, str], float] = field(default_factory=dict)
    last_errors: list[str] = field(default_factory=list)
    last_success_info: str = "هنوز پاسخ موفقی ثبت نشده است."

    active_music_users: set[int] = field(default_factory=set)
    active_music_search_users: set[int] = field(default_factory=set)
    active_social_dl_users: set[int] = field(default_factory=set)
    active_tts_users: set[int] = field(default_factory=set)
    active_guest_users: set[int] = field(default_factory=set)

    # کش‌های LRU محدود در RAM (جلوگیری از پاک‌شدن ناگهانی دکمه‌های کاربران و نشت رم)
    music_search_pick_cache: OrderedDict[str, dict] = field(default_factory=OrderedDict)
    tts_reply_cache: OrderedDict[tuple[int, int], str] = field(default_factory=OrderedDict)
    voice_origin_cache: OrderedDict[tuple[int, int], dict] = field(default_factory=OrderedDict)
    user_sample_msg_cache: OrderedDict[int, tuple[int, int]] = field(default_factory=OrderedDict)

    admin_input_states: dict[int, dict] = field(default_factory=dict)
    admin_sort_selected: dict[int, str] = field(default_factory=dict)
    admin_menu_sort_selected: dict[int, str] = field(default_factory=dict)

    broadcast_running: bool = False
    prewarm_running: bool = False

    draft_http: httpx.AsyncClient | None = None
    draft_http_loop_id: int | None = None

    # asyncio فقط ارجاع ضعیف به تسک‌ها نگه می‌دارد؛ بدون این مجموعه ممکن است ذخیره حافظه نیمه‌کاره حذف شود
    background_tasks: set[asyncio.Task] = field(default_factory=set)


bot_state = BotState()
