"""
تولید خودکار و ایمن ۵۰۰ پرامپت/پاسخ پرکاربرد ایرانی در data/seed_qa_fa.json
با استفاده از کلیدهای فعلی GROQ_API_KEY یا سایر PROVIDERS در محیط اجرا.
"""
import asyncio
import json
import os
import re
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from config import BRAND_NAME, GROQ_ROUTER_MODEL, PROVIDERS, groq_client
from services.qa_cache import normalize_qa_text

OUT_PATH = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    "data",
    "seed_qa_fa.json",
)

CATEGORIES = [
    ("daily", "روزمره، احوالپرسی، آب‌وهوا، وقت و گفت‌وگوی صمیمی ایرانی", 60),
    ("food", "آشپزی ایرانی، غذاهای ساده و نکات خانه‌داری", 45),
    ("health", "سلامت عمومی، خواب، تمرکز، ورزش سبک و آرامش", 45),
    ("tech", "موبایل، اینترنت، اپلیکیشن‌ها و امنیت دیجیتال", 45),
    ("business", "کسب‌وکار، فروش، تولید محتوا، برندینگ و بازاریابی", 45),
    ("english", "جملات و اصطلاحات کاربردی انگلیسی روزمره با معنی فارسی", 45),
    ("culture", "تاریخ، جغرافیا، جشن‌ها و فرهنگ عمومی ایران و جهان", 45),
    ("messages", "پیام‌های آماده تبریک، تسلیت، عذرخواهی، تشکر و کپشن کوتاه", 45),
    ("finance", "مدیریت مالی شخصی، پس‌انداز و مفاهیم پایه اقتصادی (بدون اعلام عدد قیمت روز)", 40),
    ("fun", "چیستان، جوک سالم، فکت جالب علمی و جملات انگیزشی کوتاه", 45),
]

SYS_PROMPT = (
    f"You generate natural, popular Persian Q&A pairs for an AI voice bot belonging to '{BRAND_NAME}'.\n"
    "Return ONLY a JSON array of objects with keys: q (short common Iranian question), "
    "aliases (array of 1-2 short natural variations), a (concise, warm, fluent Persian answer ideal for TTS voice reading, "
    "1 to 3 sentences, NO markdown, NO URLs, NO prices/phone numbers, NO external AI model names like GPT/Gemini/OpenAI).\n"
    "Do NOT invent facts or real-time numbers."
)


async def _fetch_batch(category: str, desc: str, count: int) -> list[dict]:
    clients = []
    if groq_client:
        clients.append((groq_client, GROQ_ROUTER_MODEL))
    for p in PROVIDERS:
        if p["models"] and p["name"] != "Groq":
            clients.append((p["client"], p["models"][0]))

    prompt = (
        f"Generate exactly {count} unique Iranian Persian Q&A items for category '{category}': {desc}.\n"
        "Output ONLY valid JSON array."
    )
    for cli, mdl in clients:
        try:
            resp = await asyncio.wait_for(
                cli.chat.completions.create(
                    model=mdl,
                    messages=[
                        {"role": "system", "content": SYS_PROMPT},
                        {"role": "user", "content": prompt},
                    ],
                    temperature=0.65,
                    max_tokens=4000,
                ),
                timeout=60.0,
            )
            txt = (resp.choices[0].message.content or "").strip()
            m = re.search(r"\[.*\]", txt, flags=re.DOTALL)
            if not m:
                continue
            data = json.loads(m.group(0))
            if isinstance(data, list):
                return [x for x in data if isinstance(x, dict) and x.get("q") and x.get("a")]
        except Exception as exc:
            print(f"[WARN] {category} via {mdl} failed: {exc}")
    return []


async def main() -> None:
    existing: list[dict] = []
    if os.path.exists(OUT_PATH):
        with open(OUT_PATH, "r", encoding="utf-8") as f:
            raw = json.load(f)
            if isinstance(raw, list):
                existing = raw

    seen_q = {normalize_qa_text(x.get("q", "")) for x in existing if x.get("q")}
    added = 0
    for cat, desc, cnt in CATEGORIES:
        parts = [cnt // 2, cnt - cnt // 2]
        for p_idx, part_cnt in enumerate(parts, start=1):
            print(f"Generating {cat} part {p_idx} ({part_cnt} items)...")
            batch = await _fetch_batch(cat, f"{desc} (batch {p_idx})", part_cnt)
            for item in batch:
                q_norm = normalize_qa_text(str(item["q"]))
                a_clean = re.sub(r"[*`#_]+", "", str(item["a"])).strip()
                if not q_norm or q_norm in seen_q or len(a_clean) < 12 or len(a_clean) > 450:
                    continue
                seen_q.add(q_norm)
                aliases = [str(al).strip() for al in (item.get("aliases") or []) if str(al).strip()]
                existing.append({
                    "id": f"{cat}_{len(existing) + 1}",
                    "category": cat,
                    "q": str(item["q"]).strip(),
                    "aliases": aliases[:3],
                    "a": a_clean,
                })
                added += 1
            await asyncio.sleep(1.5)

    os.makedirs(os.path.dirname(OUT_PATH), exist_ok=True)
    with open(OUT_PATH, "w", encoding="utf-8") as f:
        json.dump(existing, f, ensure_ascii=False, indent=2)
    print(f"Done! Added {added} new items. Total saved: {len(existing)} -> {OUT_PATH}")


if __name__ == "__main__":
    asyncio.run(main())
