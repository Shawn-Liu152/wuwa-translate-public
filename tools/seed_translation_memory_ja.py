# -*- coding: utf-8 -*-
"""日语 few-shot 示例 seed → translation_memory.json（approved=True）。

来源：2026-08-06 日语实测（deepseek-v4-flash 翻译真实 ja 素材，
质量经核对确认）+ 日语剧情任务（3afbc43a6e9b）部分成功批次。
"""
import sys
import os

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from pipeline.translation_memory import TranslationMemoryStore

STORE = TranslationMemoryStore("data/translation_memory.json")

EXAMPLES = [
    # (source, final, error_type)
    ("肩の力を抜いて腰を下ろして", "放轻松坐下吧", "口语"),
    ("これが私の決意。後悔はしてない。", "这就是我的决心，我不后悔。", "台词"),
    ("誰かと一緒にこの星空を分け合いたい?", "有人想和我一起分享这片星空吗？", "台词"),
    ("ちょっと待って、今のやばくない？", "等等，刚才那个也太牛了吧？", "口语"),
    ("これ引けちゃったんだけど！やった！", "这个居然抽到了！太好了！", "口语"),
    ("もう無理だわ、これ", "这我真的受不了了", "口语"),
    ("家族と言っても並んで歩ける道のりは一瞬だけ。離れ離れになる。", "虽然说是家人，能并肩走的路也只是一瞬间，然后就会分开。", "台词"),
]

n = 0
for source, final, error_type in EXAMPLES:
    try:
        STORE.record_edit(
            source=source,
            previous="",
            final=final,
            game="wuwa",
            error_type=error_type,
            job_id="audit-20260806c",
            risk_key="seed-few-shot-ja",
            approve=True,
            source_language="ja",
            target_language="zh-CN",
        )
        n += 1
    except Exception as e:
        print(f"跳过: {source[:20]}... {e}")

entries = STORE.list_all()
approved = [e for e in entries if e.get("approved")]
ja = [e for e in entries if e.get("source_language") == "ja" and e.get("approved")]
ko = [e for e in entries if e.get("source_language") == "ko" and e.get("approved")]
print(f"写入 {n} 条 | 库内 {len(entries)} | 已批准 {len(approved)}（ko={len(ko)}, ja={len(ja)}）")
