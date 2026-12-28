# -*- coding: utf-8 -*-
"""第二批审计确认的翻译示例 → translation_memory.json（approved=True）。

来源：2026-08-06 剧情/人名调研轮，音频实证（ko_reaction2.mp3 + large-v3 重转写）
+ 官方译名（WUWA_LORE_GUIDE.md）+ 新模板实测确认。
"""
import sys
import os

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from pipeline.translation_memory import TranslationMemoryStore

STORE = TranslationMemoryStore("data/translation_memory.json")

EXAMPLES = [
    # (source, final, error_type) —— 原文为 ASR 归一化后形式
    ("진짜 내가 갈게 에이메스", "爱弥斯，我真的要去。", "人名"),          # 音频实证：게이드=에이메스
    ("로야의 룬 문자가 전달이 되고", "罗伊族的符文文字被传了过去。", "术语"),  # 音频实证：로얄론=로야의 룬
    ("이게 스트라이더 게이트를 열어", "这是要开隧门啊。", "术语"),        # 官方译名：隧门
    ("내 자가용", "我的私家车", "口语"),                               # Whisper 双确认真实存在
    ("엑소스트라이더의 에너지는 얼마 남지 않았지만", "隧者的能量所剩无几。", "术语"),
    ("아 데니아 씨발년아 저리 안 꺼져", "达妮娅你赶紧给我滚远点！", "脏话"),  # 脏话改写
    ("저희가 같이 탱할게요", "我们俩一起扛吧。", "游戏术语"),            # 탱=tank=扛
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
            job_id="audit-20260806b",
            risk_key="seed-few-shot-2",
            approve=True,
            source_language="ko",
            target_language="zh-CN",
        )
        n += 1
    except Exception as e:
        print(f"跳过: {source[:20]}... {e}")

entries = STORE.list_all()
approved = [e for e in entries if e.get("approved")]
print(f"写入 {n} 条 | 库内总条目 {len(entries)} | 已批准 {len(approved)}")
