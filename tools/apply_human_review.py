#!/usr/bin/env python3
"""Apply the explicit 2026-08-13 human review allowlists, idempotently."""
from __future__ import annotations

import json
import sys
from pathlib import Path

BASE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BASE))

from pipeline.translation_memory import TranslationMemoryStore, normalize_source


CONFIRMED_GOLD = {
    "en": {
        "entity_guard:00:01:34,579|00:01:35,540|50",
        "entity_guard:00:01:59,340|00:02:00,079|57",
        "entity_guard:00:03:20,422|00:03:21,920|16",
        "entity_guard:00:04:42,629|00:04:44,629|24",
        "entity_guard:00:06:13,139|00:06:15,040|113",
        "entity_guard:00:06:57,019|00:06:57,360|133",
        "entity_guard:00:07:40,800|00:07:41,560|142",
        "entity_guard:00:07:51,239|00:07:52,860|144",
        "entity_guard:00:09:08,389|00:09:12,070|34",
        "entity_guard:00:10:59,839|00:11:00,735|53",
    },
    "ja": {
        "arbitration:00:02:06,670|00:02:08,720|9",
        "arbitration:00:04:47,670|00:04:51,189|22",
        "arbitration:00:05:48,453|00:05:50,590|26",
        "arbitration:00:06:02,510|00:06:06,629|28",
        "arbitration:00:07:39,805|00:07:47,010|36",
        "arbitration:00:08:29,240|00:08:38,389|40",
        "arbitration:00:11:38,750|00:11:43,269|56",
        "arbitration:00:21:26,424|00:21:29,044|99",
        "arbitration:00:25:42,200|00:25:52,029|117",
        "arbitration:00:35:09,769|00:35:12,710|143",
    },
    "ko": {
        "arbitration:00:01:06,910|00:01:14,040|8",
        "arbitration:00:01:45,719|00:01:59,590|13",
        "arbitration:00:02:50,200|00:02:55,270|18",
        "arbitration:00:03:36,789|00:03:38,760|24",
        "arbitration:00:06:11,909|00:06:16,589|37",
        "arbitration:00:06:25,960|00:06:30,000|39",
        "arbitration:00:07:42,039|00:07:46,029|44",
        "arbitration:00:09:22,350|00:09:25,509|54",
        "arbitration:00:10:49,720|00:10:53,040|62",
        "arbitration:00:12:22,230|00:12:30,628|69",
    },
}

# Manually checked against the real EN blind source and Round-2 output.
EN_MEMORY = [
    ("Its hull was marked with Solaris script.", "它的外壳上刻着索拉里斯文字。"),
    ("It's been so long since I last saw Solaris.", "我很久没看到索拉里斯了。"),
    ("Did the void stop consuming me?", "虚空不再吞噬我了吗？"),
    ("Did you just say that time and space have no meaning?", "你刚才是说时间和空间没有意义？"),
    ("It's too dangerous. Too dangerous.", "太危险了。太危险了。"),
    ("I heard the exo strider's cry for help.", "我听到了隧者的呼救声。"),
    ("Youhu, this is where we came from.", "釉瑚，这就是我们的来处。"),
    ("She's counting the days.", "她在数着日子。"),
    ("I mean, we're in the Strider Gate right now. So, yeah, we are fighting in space.", "我们现在就在隧门里，所以对，我们在太空里打架。"),
    ("Synchronization limit removed. Ooh.", "同步限制已解除。哦。"),
    ("Of course. Designation change complete.", "当然，改名完成。"),
    ("Very well, permission granted.", "好吧，准许了。"),
    ("Farewell, Arbiter.", "再见了，仲裁者。"),
    ("We will meet again in the boundless sea of stars.", "我们会在无边星海中再次相遇。"),
    ("Feels weirdly nostalgic.", "感觉莫名怀旧。"),
    ("So, this wasn't a story about heroes saving the world.", "所以，这不是英雄拯救世界的故事。"),
    ("It was the world saving its heroes, right?", "而是世界拯救了它的英雄，对吧？"),
]


def main() -> int:
    promoted = {}
    for language, ids in CONFIRMED_GOLD.items():
        path = BASE / "benchmarks" / f"{language}_reaction_benchmark.json"
        payload = json.loads(path.read_text(encoding="utf-8"))
        found = set()
        for entry in payload["entries"]:
            if entry.get("id") in ids:
                entry["gold_status"] = "confirmed"
                entry["human_reviewed_at"] = "2026-08-13"
                found.add(entry["id"])
        missing = ids - found
        if missing:
            raise RuntimeError(f"missing {language} gold IDs: {sorted(missing)}")
        path.write_text(
            json.dumps(payload, ensure_ascii=False, indent=1) + "\n",
            encoding="utf-8",
        )
        promoted[language] = len(found)

    store = TranslationMemoryStore(BASE / "data" / "translation_memory.json")
    existing = {
        (item.get("source_normalized"), item.get("final"))
        for item in store.list_all()
        if item.get("approved") and item.get("source_language") == "en"
    }
    for source, final in EN_MEMORY:
        if (normalize_source(source, "en"), final) in existing:
            continue
        store.record_edit(
            source=source,
            previous="（人工审核前未批准）",
            final=final,
            game="wuwa",
            error_type="人工确认高质量译文",
            job_id="blind3-wJQJaAMLHGg",
            risk_key="human-review-20260813",
            approve=True,
            source_language="en",
        )
    en_approved = sum(
        1 for item in store.list_all()
        if item.get("approved") and item.get("source_language") == "en"
    )
    print(json.dumps({
        "confirmed_gold": promoted,
        "en_memory_allowlist": len(EN_MEMORY),
        "en_approved_total": en_approved,
    }, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
