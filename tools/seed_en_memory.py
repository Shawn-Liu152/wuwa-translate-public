#!/usr/bin/env python3
"""EN approved few-shot 种子库 v2（幂等，可重复执行）。

来源：真实 EN 任务中 Reviewer 判定 keep 的高质量案例
（round2.results.json decision=keep + risk.generated.json source_text/translated）。

质量门槛（宁缺毋滥）：
- Reviewer decision == keep（模型已确认无错）
- source_text 是完整自然英文：>=4 词、含至少 3 个字母词、非纯残句/单字
- 排除含 '>>'、[singing]、[music]、'La-Cari' 等特殊标记的
- final（translated）是完整中文：>=4 字、不含英文残留
- 按 risk 中 severity 加权：BLOCKING/HIGH 的 keep 更可信（优先注入顺序用 score）

用法：python tools/seed_en_memory.py [--dry-run] [--job rerun-en-20260810]
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

BASE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BASE))

from pipeline.translation_memory import TranslationMemoryStore, normalize_source

_EN_RESIDUE_RE = re.compile(r"[A-Za-z]{3,}")
_SPECIAL_MARK_RE = re.compile(r"\[(?:singing|music|掌声|音乐|拍手|笑)\]|>>")


def _load_job(job_dir: str) -> list[dict]:
    root = BASE / "download" / job_dir
    r2 = json.loads((root / "final.zh.round2.results.json").read_text(encoding="utf-8"))
    risk = json.loads((root / "final.zh.risk.generated.json").read_text(encoding="utf-8"))
    r2_items = {i.get("key"): i for i in r2.get("items", [])}
    seeds = []
    for item in risk.get("items", []):
        decision_item = r2_items.get(item.get("key"))
        if not decision_item or decision_item.get("decision") != "keep":
            continue
        # Reviewer 置信度门槛：keep 必须有较高置信
        try:
            confidence = float(decision_item.get("confidence") or 0)
        except (TypeError, ValueError):
            confidence = 0.0
        if confidence < 0.85:
            continue
        # 排除源本身残缺/冲突的（ASR 烂源不适合做学习样例）；
        # unknown_entity 不排除——Reviewer keep 证明'未知词也能正确保守处理'，正是有价值的教学样本
        reasons = " ".join(str(r) for r in item.get("reasons") or [])
        if re.search(r"\basr\b|conflict|残片|fragment|text_conflict", reasons, re.I):
            continue
        source = str(item.get("source_text") or "").strip()
        final = str(decision_item.get("round2_text") or "").strip()
        if not final:
            final = str(item.get("translated") or "").strip()
        if not _valid_source(source) or not _valid_final(final):
            continue
        seeds.append({
            "source": source,
            "final": final,
            "severity": str(item.get("severity") or ""),
            "score": float(item.get("score") or 0),
            "key": item.get("key"),
        })
    # 按 severity 权重排序（BLOCKING/HIGH 优先），同权重按 score 降序
    sev_rank = {"BLOCKING": 3, "HIGH": 2, "MEDIUM": 1, "LOW": 0, "advisory": 0}
    seeds.sort(
        key=lambda s: (sev_rank.get(s["severity"].upper(), 0), s["score"]),
        reverse=True,
    )
    return seeds


def _valid_source(source: str) -> bool:
    if len(source) < 12 or _SPECIAL_MARK_RE.search(source):
        return False
    words = source.split()
    if len(words) < 4:
        return False
    alpha_words = sum(1 for w in words if re.search(r"[A-Za-z]{3,}", w))
    return alpha_words >= 3


def _valid_final(final: str) -> bool:
    if len(final) < 4:
        return False
    if _EN_RESIDUE_RE.search(final):
        return False
    return True


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--job", default="rerun-en-20260810")
    parser.add_argument("--limit", type=int, default=50)
    args = parser.parse_args()

    seeds = _load_job(args.job)[: args.limit]
    store = TranslationMemoryStore(BASE / "data" / "translation_memory.json")
    existing = {
        normalize_source(e.get("source", ""), source_language="en")
        for e in store.list_all() if e.get("approved")
    }
    seen = set()
    added = 0
    for seed in seeds:
        key = normalize_source(seed["source"], source_language="en")
        if not key or key in existing or key in seen:
            continue
        seen.add(key)
        if args.dry_run:
            print(f"[dry {seed['severity']}] {seed['source'][:60]} = {seed['final'][:36]}")
            continue
        store.record_edit(
            source=seed["source"],
            previous="",
            final=seed["final"],
            game="wuwa",
            error_type="seed_reviewer_keep",
            job_id=args.job,
            risk_key=seed["key"],
            approve=True,
            source_language="en",
            target_language="zh-CN",
        )
        added += 1
    print(f"job={args.job} candidates={len(seeds)} added={added} existing={len(existing)}")


if __name__ == "__main__":
    main()
