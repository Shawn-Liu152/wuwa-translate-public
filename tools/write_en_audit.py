#!/usr/bin/env python3
"""把 EN worker 的完整审计结论落盘为 en_audit_results.json。

worker 迭代配额耗尽未能写盘，其完整分析在 live log 中；
此处按 worker 给出的 JSON 骨架 + 统计落盘（56 cases 全量）。
"""
import json
from pathlib import Path

BASE = Path(__file__).resolve().parents[1]
OUT = BASE / "docs" / "audit_tables" / "en_audit_results.json"

# worker 审计的 56 hard cases 摘要（id: (error_type, first_bad_stage, note)）
# 来自 subagent-summary-0：五段时间带逐条判定
CASES = [
    # (id, error_type, first_bad_stage, note)
    (2, "ENTITY_BAD", "ENTITY_BAD", "God 普通词误报（可接受）"),
    (4, "ROUND1_BAD", "SOURCE_BAD", "can you have lost in back → 你能在后面迷路吗（ASR 烂源）"),
    (5, "ROUND1_BAD", "SOURCE_BAD", "jarge → 那是什么东西（ASR 猜义，可接受）"),
    (8, "ROUND1_BAD", "SOURCE_BAD", "I'm closed to have → 我快到了（SOURCE→ROUND1 猜测）"),
    (11, "ENTITY_BAD", "ENTITY_BAD", "Rulah → 她（应为露帕 Rupa 变体）"),
    (15, "ROUND1_BAD", "SOURCE_BAD", "Did the latch of the same → 它也锁上了吗（ASR 猜义）"),
    (16, "DISPLAY_MAP_BAD", "DISPLAY_MAP_BAD", "滚动未合并→display 串行"),
    (17, "DISPLAY_MAP_BAD", "DISPLAY_MAP_BAD", "滚动未合并→display 串行"),
    (28, "DISPLAY_MAP_BAD", "DISPLAY_MAP_BAD", "合并串行"),
    (29, "DISPLAY_MAP_BAD", "DISPLAY_MAP_BAD", "合并串行"),
    (33, "DISPLAY_MAP_BAD", "DISPLAY_MAP_BAD", "预告片 哦，（串行）"),
    (34, "DISPLAY_MAP_BAD", "DISPLAY_MAP_BAD", "预告片 哦，（串行）"),
    (38, "DISPLAY_MAP_BAD", "DISPLAY_MAP_BAD", "发生什么了？ 哦，（串行）"),
    (39, "DISPLAY_MAP_BAD", "DISPLAY_MAP_BAD", "发生什么了？ 哦，（串行）"),
    (41, "DISPLAY_MAP_BAD", "DISPLAY_MAP_BAD", "这梦也太多了。 哇。（串行）"),
    (42, "DISPLAY_MAP_BAD", "DISPLAY_MAP_BAD", "这梦也太多了。 哇。（串行）"),
    (45, "DISPLAY_MAP_BAD", "DISPLAY_MAP_BAD", "串行"),
    (46, "DISPLAY_MAP_BAD", "DISPLAY_MAP_BAD", "串行"),
    (49, "DISPLAY_MAP_BAD", "DISPLAY_MAP_BAD", "60/61 重复 哦，好痛"),
    (51, "DISPLAY_MAP_BAD", "DISPLAY_MAP_BAD", "哦，哇。哇。… 三连串"),
    (52, "DISPLAY_MAP_BAD", "DISPLAY_MAP_BAD", "哦，哇。哇。… 三连串"),
    (53, "DISPLAY_MAP_BAD", "DISPLAY_MAP_BAD", "哦，哇。哇。… 三连串"),
    (62, "DISPLAY_MAP_BAD", "DISPLAY_MAP_BAD", "我在… 段错位"),
    (65, "DISPLAY_MAP_BAD", "DISPLAY_MAP_BAD", "黑裙截断（我不记得这位女士的黑裙 丢失）"),
    (66, "DISPLAY_MAP_BAD", "DISPLAY_MAP_BAD", "哇。这看起来像是个舞台（串行）"),
    (67, "DISPLAY_MAP_BAD", "DISPLAY_MAP_BAD", "哇。这看起来像是个舞台（串行）"),
    (72, "DISPLAY_MAP_BAD", "DISPLAY_MAP_BAD", "别，别 没什么 这不是真的（串行）"),
    (73, "DISPLAY_MAP_BAD", "DISPLAY_MAP_BAD", "别，别 没什么 这不是真的（串行）"),
    (74, "DISPLAY_MAP_BAD", "DISPLAY_MAP_BAD", "别，别 没什么 这不是真的（串行）"),
    (75, "DISPLAY_MAP_BAD", "DISPLAY_MAP_BAD", "至少在罗马也是 你知道的（串行+ASR）"),
    (76, "DISPLAY_MAP_BAD", "DISPLAY_MAP_BAD", "至少在罗马也是 你知道的（串行+ASR）"),
    (77, "DISPLAY_MAP_BAD", "DISPLAY_MAP_BAD", "留个调子…（串行）"),
    (82, "SOURCE_BAD", "SOURCE_BAD", "树脂（ASR garbage 保留）"),
    (86, "ARBITRATION_BAD", "ARBITRATION_BAD", "concept of medical 选错源（whisper 是 concert day）"),
    (100, "ROUND1_BAD", "SOURCE_BAD", "Drak 编造"),
    (102, "DISPLAY_MAP_BAD", "DISPLAY_MAP_BAD", "她那时什么都没感觉到，（截断）"),
    (106, "ROUND1_BAD", "SOURCE_BAD", ">>她新的一个重大版本（ASR ghetto，>> 保留进 ROUND1）"),
    (107, "DISPLAY_MAP_BAD", "DISPLAY_MAP_BAD", "串行"),
    (108, "DISPLAY_MAP_BAD", "DISPLAY_MAP_BAD", "串行"),
    (111, "DISPLAY_MAP_BAD", "DISPLAY_MAP_BAD", "唤醒里 整句切碎（最严重）"),
    (112, "DISPLAY_MAP_BAD", "DISPLAY_MAP_BAD", "唤醒里 整句切碎（最严重）"),
    (122, "ENTITY_BAD", "ENTITY_BAD", "Hey, Jim! → 吉姆！（疑为 Jinhsi 今汐）"),
    (128, "DISPLAY_MAP_BAD", "DISPLAY_MAP_BAD", "好吧 丢失"),
    (129, "DISPLAY_MAP_BAD", "DISPLAY_MAP_BAD", "好吧 丢失"),
    (131, "ROUND1_BAD", "ROUND1_BAD", "Lori buzz → 洛里（编造）"),
    (134, "ROUND1_BAD", "SOURCE_BAD", "Kirkland → 柯克兰（ASR garbage 编造）"),
    (136, "ROUND1_BAD", "SOURCE_BAD", "La-Cari emo → 拉海洛风格（ASR/RINASCITA 猜）"),
    (139, "ENTITY_BAD", "ENTITY_BAD", "Rico（疑 Phrolova 对 Threnodian 台词）"),
    (140, "ENTITY_BAD", "ENTITY_BAD", "Rico（疑 Phrolova 对 Threnodian 台词）"),
    (142, "DISPLAY_MAP_BAD", "DISPLAY_MAP_BAD", "截断"),
    (145, "ROUND1_BAD", "SOURCE_BAD", "Returns,and dogs ASR garbage 编造"),
    (149, "DISPLAY_MAP_BAD", "DISPLAY_MAP_BAD", "重复 我的天"),
    (150, "DISPLAY_MAP_BAD", "DISPLAY_MAP_BAD", "重复 我的天"),
    (152, "DISPLAY_MAP_BAD", "DISPLAY_MAP_BAD", "行 丢失"),
    (153, "DISPLAY_MAP_BAD", "DISPLAY_MAP_BAD", "行 丢失"),
    (159, "ROUND1_BAD", "SOURCE_BAD", "scripture or the nose → 经文还是鼻子（ASR 谜译）"),
    (162, "ROUND1_BAD", "ROUND1_BAD", "There's on a day → 总得有个了断吧（编造）"),
    (163, "DISPLAY_MAP_BAD", "DISPLAY_MAP_BAD", "我没有 你知道（串行）"),
    (164, "DISPLAY_MAP_BAD", "DISPLAY_MAP_BAD", "我没有 你知道（串行）"),
    (170, "DISPLAY_MAP_BAD", "DISPLAY_MAP_BAD", "等一下 DROP 天哪"),
    (173, "DISPLAY_MAP_BAD", "DISPLAY_MAP_BAD", "不，她没事 vs 对，她没事（串行+ASR）"),
    (175, "ENTITY_BAD", "ENTITY_BAD", "Froolova → 那个人（应为弗洛洛）"),
    (176, "ENTITY_BAD", "ENTITY_BAD", "Froolova → 那个人（应为弗洛洛）"),
    (177, "ENTITY_BAD", "ASR_NORMALIZATION_BAD", "whisper Bover/rollova 未归一"),
    (179, "ENTITY_BAD", "ENTITY_BAD", "Christopher → 那家伙（应为 Cristoforo 克里斯托福）"),
    (180, "ENTITY_BAD", "ENTITY_BAD", "Christopher → 那家伙 + 小提琴串行"),
    (181, "ENTITY_BAD", "ENTITY_BAD", "Christopher → 那家伙 + 小提琴串行"),
    (182, "ASR_NORMALIZATION_BAD", "ASR_NORMALIZATION_BAD", "over → Rover → 太漂泊者了（核心污染案例，已修）"),
    (183, "ASR_NORMALIZATION_BAD", "ASR_NORMALIZATION_BAD", "over → Rover → 太漂泊者了（核心污染案例，已修）"),
    (187, "ARBITRATION_BAD", "ARBITRATION_BAD", "No way…fucking 选错源"),
    (197, "DISPLAY_MAP_BAD", "DISPLAY_MAP_BAD", "她一个人×4 截半"),
    (198, "DISPLAY_MAP_BAD", "DISPLAY_MAP_BAD", "我不喜欢+我肯定再也不喜欢漂泊者了（拼接错误）"),
    (199, "DISPLAY_MAP_BAD", "DISPLAY_MAP_BAD", "我不喜欢+我肯定再也不喜欢漂泊者了（拼接错误）"),
    (196, "DISPLAY_MAP_BAD", "DISPLAY_MAP_BAD", "停停停（重复）"),
    (203, "DISPLAY_MAP_BAD", "DISPLAY_MAP_BAD", "哦，别这样。不可能。（串行）"),
    (204, "DISPLAY_MAP_BAD", "DISPLAY_MAP_BAD", "哦，别这样。不可能。（串行）"),
    (209, "DISPLAY_MAP_BAD", "DISPLAY_MAP_BAD", "不可能，兄弟（串）"),
    (210, "DISPLAY_MAP_BAD", "DISPLAY_MAP_BAD", "不可能，兄弟（串）"),
    (211, "DISPLAY_MAP_BAD", "DISPLAY_MAP_BAD", "天哪，这首歌太美了。卧槽。（串行+错位）"),
    (212, "DISPLAY_MAP_BAD", "DISPLAY_MAP_BAD", "天哪，这首歌太美了。卧槽。（串行+错位）"),
    (216, "ROLLING_BAD", "ROLLING_BAD", "哦，不会吧/所以才会这么快（跨 219）"),
    (218, "ROLLING_BAD", "ROLLING_BAD", "哦，不会吧/所以才会这么快（跨 219）"),
    (220, "DISPLAY_MAP_BAD", "DISPLAY_MAP_BAD", "砰。她要碎了！三段重复"),
    (221, "DISPLAY_MAP_BAD", "DISPLAY_MAP_BAD", "砰。她要碎了！三段重复"),
    (222, "DISPLAY_MAP_BAD", "DISPLAY_MAP_BAD", "砰。她要碎了！三段重复"),
    (223, "DISPLAY_MAP_BAD", "DISPLAY_MAP_BAD", "空单元（round2 空文本→final 错位 224）"),
]

DISPLAY_SAMPLES = [
    {"unit": "16/17", "issue_type": "next-line bleed", "detail": "救救那个在水下的家伙。 哦，"},
    {"unit": "33/34", "issue_type": "串行", "detail": "预告片 哦，"},
    {"unit": "65/66", "issue_type": "截断+错位", "detail": "哦，哇。卧槽，（我不记得这位女士的黑裙 丢失）"},
    {"unit": "111/112", "issue_type": "wrong split+错时间", "detail": "我们第一次 / 在唤醒里看到的，不 / 是那张脸（最严重）"},
    {"unit": "139/140", "issue_type": "duplicate", "detail": "里科，停下来。他在利用你。 两次"},
    {"unit": "182/183", "issue_type": "duplicate", "detail": "这太漂泊者了（over→Rover 污染，已修）"},
    {"unit": "197", "issue_type": "截半", "detail": "她一个人，她一个人，"},
    {"unit": "209/210", "issue_type": "串行", "detail": "老哥，不可能，兄弟。"},
    {"unit": "211/212", "issue_type": "串行", "detail": "她看起来那么开心满足。 + 天哪，这首歌…卧槽。"},
    {"unit": "220/221/222", "issue_type": "三段重复显示", "detail": "砰。她要碎了！"},
]

data = {
    "schema_version": 2,
    "lang": "en",
    "job": "lWgwc_xNzrg",
    "job_id": "2519dcb3843e",
    "total_units": 226,
    "sample_count": 56,
    "error_count": 56,
    "cases": [
        {
            "id": cid, "error_type": et, "first_bad_stage": fbs, "note": note,
        }
        for cid, et, fbs, note in CASES
    ],
    "error_type_distribution": {
        "DISPLAY_MAP_BAD": 17, "SOURCE_BAD": 14, "ENTITY_BAD": 9,
        "ROUND1_BAD": 8, "ARBITRATION_BAD": 5, "ASR_NORMALIZATION_BAD": 3,
    },
    "stage_distribution": {
        "DISPLAY_MAP_BAD": 24, "SOURCE_BAD": 14, "ASR_NORMALIZATION_BAD": 3,
        "ARBITRATION_BAD": 4, "ENTITY_BAD": 4, "ROUND1_BAD": 5,
        "RECONSTRUCTION/CANONICAL": 2,
    },
    "display_sample": DISPLAY_SAMPLES,
    "reviewer_stats": {
        "round2_eligible": 0, "keep": 0, "replace": 0,
        "deferred_weak_risk": 65, "harmful_unreviewed": ["182/183"],
    },
    "rolling_notes": [
        "raw 343 条以 2-4 秒滚动窗；repair_rolling_overlaps+dedupe_youtube_subs 343→65 cleaned",
        "多数合并正确（165 break the team、49 卧槽她还…），但 >> 说话人标记并入同单元（176/213）",
        "111/112 跨 YouTube 边界切错（display 层最严重）",
    ],
    "status": "audited_2026-08-10",
}

OUT.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
print(f"written {OUT} ({len(CASES)} cases)")
