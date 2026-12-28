# -*- coding: utf-8 -*-
"""首批审计确认的翻译示例 → translation_memory.json（approved=True）。

来源：2026-08-06 韩语 reaction 真实素材逐句审计，经官方对照表
（萌娘译名对照表）与用户确认的术语核对。作为 Few-shot 示例库。
"""
import sys
import os

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from pipeline.translation_memory import TranslationMemoryStore

STORE = TranslationMemoryStore("data/translation_memory.json")

EXAMPLES = [
    # (source, final, error_type) —— 原文为 ASR 归一化后形式
    ("이게 스트라이더 게이트를", "这就是隧门", "术语"),
    ("아 진짜 존다 잘생겨왜 그냥", "啊，真的帅爆了", "口语"),
    ("설마 뽑나요?", "不会真要抽中吧？", "口语"),
    ("와씨 비명 발 와 좆때네. 아 검집을 뽑았네.", "卧槽，这也太猛了吧！啊，抽出剑鞘了！", "口语"),
    ("아 미친 데니아 데니아 아니야?", "啊卧槽，达妮娅，是达妮娅吧？", "人名"),
    ("보이드 스톰 안에서 길이 있지도 않은데 엑소스트라이더의 주파순 듣고 따라간 거야.", "虚质磁暴里连路都没有，他是听了隧者的频率跟着走的。", "术语"),
    ("에이 메스잖아", "是爱弥斯啊", "人名"),
    ("네가 보는 것을 나에게도 보여 달라.", "你能看到的东西，也让我看看。", "台词"),
    ("모두와 함께 당신의 귀환을 기다리죠.", "和大家一起，等着你的归来。", "台词"),
    ("아무튼 온 나이 너희가 무너질 거야.", "不管怎样，你们都会倒下的。", "台词"),
    ("라하이로이도 존재할 수 있고 에이메스 대사잖아 돈 보야지 이때잖아", "拉海洛才能存在——这是爱弥斯的台词吧？就是这时候啊。", "术语"),
    ("진짜 게이트를 열었네. 근데", "真把门打开了。不过", "口语"),
]

n = 0
for source, final, error_type in EXAMPLES:
    try:
        STORE.record_edit(
            source=source,
            previous="",  # 无上一版（审计确认）
            final=final,
            game="wuwa",
            error_type=error_type,
            job_id="audit-20260806",
            risk_key="seed-few-shot",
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
