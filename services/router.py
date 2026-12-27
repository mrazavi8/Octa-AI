import asyncio
import json
import logging
import re

from config import GROQ_ROUTER_MODEL, MAX_HISTORY, PROVIDERS, groq_client

logger = logging.getLogger(__name__)

IMG_NOUN_RE = re.compile(
    r"(عکس|عکسی|عکسش|عکسشو|عکساش|عکسهاش|عکسای|عکسشون|عکساشون|تصویر|تصویری|تصویرش|تصویرشو|تصاویر|پوستر|لوگو|نقاشی|طرح|کاور|بنر|والپیپر|آواتار|موکاپ|مکاپ|تصویرسازی|image|photo|picture|poster|logo)",
    re.IGNORECASE,
)
IMG_CREATE_VERB_RE = re.compile(
    r"(بساز|بکش|درست\s*کن|طراحی\s*کن|جنریت|تولید\s*کن|خلق\s*کن|ایجاد\s*کن|generate|create|draw|design)",
    re.IGNORECASE,
)
PROMPT_ASK_RE = re.compile(
    r"(پرامپت|prompt|چطور|چجوری|چگونه|آموزش|معرفی\s*سایت|روش\s*ساخت)",
    re.IGNORECASE,
)
EDIT_RE = re.compile(
    r"(ادیت|ویرایش|تغییر|عوض\s*کن|حذف\s*کن|پاک\s*کن|اضافه\s*کن|تبدیل\s*کن|واقعی\s*کن|باکیفیت\s*کن|روتوش|پس\s*زمینه|بک\s*گراند|رنگش|نورش|لباسش|realistic|edit|remove|replace|change)",
    re.IGNORECASE,
)
MUSIC_RE = re.compile(
    r"(موزیک|آهنگ|اهنگ|موسیقی|ملودی|ترانه|بیت\s*بساز|music|song)",
    re.IGNORECASE,
)
TTS_RE = re.compile(
    r"(ویسش\s*کن|برام\s*بخون|به\s*ویس|تبدیل\s*به\s*ویس|با\s*صدا(?:ی)?\s*بگو|پیام\s*صوتی\s*بساز|برام\s*ویس\s*کن)",
    re.IGNORECASE,
)
TTS_MALE_HINT_RE = re.compile(
    r"(?:(?:با\s*)?صدای|گوینده)\s*(?:مرد(?:انه|ونه)?|آقا|پسر(?:انه|ونه)?)"
    r"|\b(?:مردانه|مردونه|پسرانه|پسرونه|آقا|male)\b",
    re.IGNORECASE,
)

PRONOUN_REF_RE = re.compile(
    r"(عکسش|عکسشو|عکساش|عکسهاش|عکسشون|عکساشون|واقعیش|واقعیشو|تصویرش|تصویرشو|پوسترش|لوگوش|براش|ازش|روش|توش|باهاش|اینو|اونو|همین|همون|قبلی|بالایی|موردش|دربارش|مشابهش)",
    re.IGNORECASE,
)

MEDIA_HINT_RE = re.compile(
    r"(عکس|تصویر|تصاویر|پوستر|لوگو|نقاشی|طرح|کاور|بنر|والپیپر|آواتار|موکاپ|مکاپ|موزیک|آهنگ|اهنگ|موسیقی|ملودی|ویس|صدا|برام\s*بخون|ادیت|ویرایش|image|photo|picture|poster|logo|music|song|voice|audio|draw|generate)",
    re.IGNORECASE,
)

_VAGUE_FILLER_RE = re.compile(
    r"\b(?:عکس|عکسی|عکسش|عکسشو|عکساش|عکسهاش|عکسای|عکسشون|عکساشون|تصویر|تصویری|تصویرش|تصویر
