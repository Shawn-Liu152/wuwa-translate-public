"""ASR 听错归一化：把转写变体修正为标准形式。

数据来源：真实 reaction 素材审计（2026-08-06）暴露的听错模式——
同一个人名/术语被 YouTube 自动字幕与 Whisper 转写出多个变体
（如 데미야/데니야 → 데니아）。归一化在 union 构建前执行，
保证术语匹配、翻译输入使用标准形式。
"""
from __future__ import annotations

import json
from functools import lru_cache
import os
import re
from typing import Dict

_CORRECTIONS_PATH = os.path.join(
    os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))),
    "data", "asr_corrections.json",
)
_EN_CORRECTIONS_PATH = os.path.join(
    os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))),
    "data", "asr_corrections_en.json",
)


def load_asr_corrections(
    path: str | None = None, source_language: str | None = None,
) -> Dict[str, str]:
    """加载 ASR 修正表 {变体: 标准形式}，按长度降序。"""
    if path is None:
        path = _EN_CORRECTIONS_PATH if source_language == "en" else _CORRECTIONS_PATH
    if not os.path.exists(path):
        return {}
    with open(path, encoding="utf-8-sig") as f:
        raw = json.load(f)
    return dict(sorted(raw.items(), key=lambda kv: len(kv[0]), reverse=True))


def scoped_corrections(corrections: Dict[str, str], language: str) -> Dict[str, str]:
    """The shared table also contains Latin aliases with language-specific targets."""
    excluded = {"ja": r"[\u1100-\u11ff\u3130-\u318f가-힣]", "ko": r"[\u3040-\u30ff]"}
    if language not in excluded:
        return corrections
    other = re.compile(excluded[language])
    return {k: v for k, v in corrections.items() if not other.search(k + v)}


@lru_cache(maxsize=32)
def _patterns(items: tuple[tuple[str, str], ...]):
    rules = []
    for key, replacement in sorted(items, key=lambda pair: len(pair[0]), reverse=True):
        if not key:
            continue
        if re.search(r"[A-Za-z]", key) and not re.search(
            r"[\u1100-\u11ff\u3130-\u318f\uac00-\ud7af\u3040-\u30ff\u4e00-\u9fff]", key
        ):
            guard = (r"(?!\s+(?:rates?|chief|chair|policy|governor|meeting|interest|officials?|decision|hike)\b)"
                     if key.casefold() == "new fed" else "")
            pattern = re.compile(
                rf"(?<![A-Za-z0-9]){re.escape(key)}(?![A-Za-z0-9])" + guard, re.IGNORECASE,
            )
            rules.append((pattern, replacement))
        elif key in {"ネオニオン", "スタートウォッチ学園", "サメイ", "ネウニオン", "ルシュル", "ヒューキ", "カルテジャ", "ラファエルロ", "アベシスト", "アビシスト", "アミシスト"}:
            # A distinct longer katakana name must not be normalized by prefix.
            pattern = re.compile(rf"(?<![ァ-ヿ]){re.escape(key)}(?![ァ-ヿ])")
            rules.append((pattern, replacement))
        elif key in {"콜레모스", "카르티시야"}:
            from pipeline.preprocess.glossary import korean_term_matches

            def replace_name(match, source=key, target=replacement):
                token = match.group(0)
                return target + token[len(source):] if korean_term_matches(token, source) else token

            rules.append((re.compile(rf"(?<![가-힣]){re.escape(key)}[가-힣]*"), replace_name))
        else:
            rules.append((key, replacement))
    return tuple(rules)


_EN_ARROW_COMBAT_SLOT_RE = re.compile(
    r"(?<![A-Za-z0-9])arrow(?=\s+(?:echo(?:\s+skill)?|gauntlet|tune\s+rupture|"
    r"main\s+dps|sub[- ]dps|dps|resonator|rover|attribute|damage)\b)",
    re.IGNORECASE,
)


def normalize_asr_text(text: str, corrections: Dict[str, str] | None = None) -> str:
    """Apply the same ordered, literal replacements to input and arbitration."""
    if not text:
        return text
    if corrections is None:
        corrections = load_asr_corrections()
    for pattern, replacement in _patterns(tuple(corrections.items())):
        if isinstance(pattern, str):
            text = text.replace(pattern, replacement)
        else:
            text = pattern.sub(replacement if callable(replacement) else lambda m: replacement, text)
    if _EN_ARROW_COMBAT_SLOT_RE.search(text):
        text = _EN_ARROW_COMBAT_SLOT_RE.sub(
            lambda m: "Aero" if m.group(0)[0].isupper() else "aero",
            text,
        )
    return text


def honorific_alias_conflicts(confidence: dict, corrections=None) -> dict:
    """Find possible alias suffix collisions without changing a paid source.

    Require the longer spelling independently in the same transcript and
    retain the exact timed evidence. A particle before a name is not enough.
    """
    if not confidence:
        return {}
    raw = {stamp: meta["text"] for stamp, meta in confidence.items()
           if isinstance(stamp, tuple) and len(stamp) == 2
           and all(isinstance(x, str) for x in stamp)
           and isinstance(meta, dict) and isinstance(meta.get("text"), str)}
    if not raw:
        return {}
    if corrections is None:
        corrections = load_asr_corrections()
    forms = {}
    for key, replacement in corrections.items():
        pair = re.fullmatch(r"([ぁ-ゖ]{1,3})(さん|ちゃん|くん|さま)", key)
        if pair and re.fullmatch(r"[ァ-ヺー]+", replacement):
            forms[key] = (pair[1], replacement)
    if not forms:
        return {}
    aliases = re.compile(r"([ぁ-ゖ]{2})(" + "|".join(map(re.escape, forms)) + ")")
    bare = re.compile(r"(?=([ぁ-ゖ]{2,5})(?:って|です|だけ|[はがをとで]|$))")
    # Keep each independent spelling indexed by its first occurrence.
    mentions = {}
    for stamp, text in raw.items():
        for match in bare.finditer(text):
            mentions.setdefault(match[1], stamp)
    conflicts = {}
    for stamp, text in raw.items():
        for match in aliases.finditer(text):
            stem, target = forms[match[2]]
            name = match[1] + stem
            if name in mentions and mentions[name] != stamp:
                conflicts[stamp] = (match[0], match[1] + target)
                break
    return conflicts
