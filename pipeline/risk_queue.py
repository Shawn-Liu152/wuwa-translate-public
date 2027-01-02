"""Deterministic risk ranking for Round 2 subtitle review."""
from __future__ import annotations

import hashlib
import json
import os
import re
import unicodedata
from dataclasses import dataclass, asdict
from pathlib import Path
from statistics import median
from typing import Callable, Dict, Iterable, List, Sequence

from pipeline.candidates import SourceCandidate, preferred_source_text
from pipeline.config import Config
from pipeline.postprocess.validate import TECHNICAL_LATIN, check_english_residual
from pipeline.preprocess.glossary import _english_term_pattern, korean_term_matches
from pipeline.entity_resolution import resolve_entity_candidates
from pipeline.translate.term_senses import (
    literal_term_bindings, has_term_translation, unconfirmed_compound_variants,
    kinship_gender_unverified, scoped_term_hints,
)
from pipeline.translate.semantic_review import (
    _SHORT_ASR_FRAGMENT,
    semantic_review_signals,
)
from pipeline.translate.context_evidence import build_context_evidence, context_resolution_unverified, context_term_bindings
from pipeline.parser.srt_parser import Subtitle, timestamp_to_ms


@dataclass
class RiskItem:
    key: str
    subtitle_id: int
    start: str
    end: str
    score: int
    reasons: List[str]
    english: str
    capcut_en: str
    whisper_en: str
    translated: str
    source_language: str = "en"
    source_text: str = ""
    primary_evidence: str = ""
    secondary_evidence: str = ""
    severity: str = "advisory"
    review_required: bool = False
    term_hints: Dict[str, str] | None = None
    context_before: str = ""
    context_after: str = ""
    state: str = "pending"
    needs_audio_evidence: bool = False
    contextual_entities: List[str] | None = None
    semantic_evidence: List[dict] | None = None
    context_evidence: dict | None = None
    task_term_evidence: List[dict] | None = None
    neighbor_before: dict | None = None
    neighbor_after: dict | None = None

    def to_dict(self) -> dict:
        payload = asdict(self)
        # ``english``/``capcut_en``/``whisper_en`` remain readable by old
        # queue consumers.  New consumers must use these language-labelled
        # fields; Japanese evidence is never treated as English evidence.
        payload["source_text"] = self.source_text or self.english
        payload["primary_evidence"] = self.primary_evidence or self.capcut_en
        payload["secondary_evidence"] = self.secondary_evidence or self.whisper_en
        return payload


_EN_SCALE_UNITS = {
    "thousand": 1_000,
    "million": 1_000_000,
    "billion": 1_000_000_000,
}
_ZH_SCALE_UNITS = {
    "十亿": 1_000_000_000,
    "千万": 10_000_000,
    "百万": 1_000_000,
    "亿": 100_000_000,
    "万": 10_000,
    "千": 1_000,
}
_EN_SCALED_NUM_RE = re.compile(
    r"(\d+(?:,\d{3})*(?:\.\d+)?)\s*(thousand|million|billion)?\b",
    re.IGNORECASE,
)
_ZH_SCALED_NUM_RE = re.compile(
    r"(\d+(?:,\d{3})*(?:\.\d+)?)\s*(十亿|千万|百万|亿|万|千)?"
)
_ZH_SMALL_DIGIT_CHARS = {
    "0": ("零", "〇"),
    "1": ("一", "壹"),
    "2": ("二", "两", "兩"),
    "3": ("三",),
    "4": ("四",),
    "5": ("五",),
    "6": ("六",),
    "7": ("七",),
    "8": ("八",),
    "9": ("九",),
    "10": ("十",),
}


def _normalise_spaced_decimals(text: str) -> str:
    """Collapse ASR-inserted whitespace inside decimal versions (e.g. '4. 0' -> '4.0')."""
    return re.sub(r"(\d)\.\s+(\d)", r"\1.\2", text or "")


def _numbers(text: str) -> set[str]:
    """Normalise numeric formatting without guessing translated number words."""
    normalised = _normalise_spaced_decimals(text)
    return {
        re.sub(r"[.,]", "", value)
        for value in re.findall(r"\d+(?:[.,]\d+)?", normalised)
    }


def _scaled_quantities(text: str, *, chinese: bool) -> list[int]:
    """Extract exact integer-scaled numeric quantities for EN<->ZH unit equivalence."""
    from decimal import Decimal, InvalidOperation

    normalised = _normalise_spaced_decimals(text)
    pattern = _ZH_SCALED_NUM_RE if chinese else _EN_SCALED_NUM_RE
    units = _ZH_SCALE_UNITS if chinese else _EN_SCALE_UNITS
    values: list[int] = []
    for raw_num, raw_unit in pattern.findall(normalised):
        try:
            num = Decimal(raw_num.replace(",", ""))
        except InvalidOperation:
            continue
        if raw_unit:
            mult = units.get(raw_unit if chinese else raw_unit.lower(), 1)
            num *= mult
        # Compare at 0.001 precision as exact integers so 1.5 billion == 15亿.
        values.append(int((num * 1000).to_integral_value()))
    return sorted(values)


_EN_MONTH_TO_NUM = {
    "january": "1", "jan": "1",
    "february": "2", "feb": "2",
    "march": "3", "mar": "3",
    "april": "4", "apr": "4",
    "may": "5",
    "june": "6", "jun": "6",
    "july": "7", "jul": "7",
    "august": "8", "aug": "8",
    "september": "9", "sep": "9", "sept": "9",
    "october": "10", "oct": "10",
    "november": "11", "nov": "11",
    "december": "12", "dec": "12",
}
_EN_MONTH_DAY_RE = re.compile(
    r"\b(" + "|".join(_EN_MONTH_TO_NUM) + r")\.?\s+(?:[12]\d|3[01]|0?[1-9])(?:st|nd|rd|th)?\b"
    r"|\b(?:[12]\d|3[01]|0?[1-9])(?:st|nd|rd|th)?\s+(?:of\s+)?(" + "|".join(_EN_MONTH_TO_NUM) + r")\.?\b",
    re.IGNORECASE,
)
_EN_MONTH_PREP_RE = re.compile(
    r"\b(?:in|during|since|by|until|from|of|last|next|this|early|mid|late)\s+("
    + "|".join(_EN_MONTH_TO_NUM) + r")\b",
    re.IGNORECASE,
)
_DISCOUNT_PCT_RE = re.compile(
    r"(?<!\d)(5|10|15|20|25|30|35|40|50|60|70|80|90)\s*%\s*(?:off\b|discount\b|割引|オフ|할인)",
    re.IGNORECASE,
)
_ZH_DISCOUNT_EQUIV = {
    "5": ("95", "9.5", "九五"),
    "10": ("9", "九"),
    "15": ("85", "8.5", "八五"),
    "20": ("8", "八"),
    "25": ("75", "7.5", "七五"),
    "30": ("7", "七"),
    "35": ("65", "6.5", "六五"),
    "40": ("6", "六"),
    "50": ("5", "五", "半价"),
    "60": ("4", "四"),
    "70": ("3", "三"),
    "80": ("2", "二", "两"),
    "90": ("1", "一"),
}


def _numbers_equivalent(source: str, translated: str, source_language: str) -> bool:
    """Return True when machine-readable numbers match directly or by exact scale/numeral rules."""
    source_nums = _numbers(source)
    translated_nums = _numbers(translated)
    if not source_nums or not translated_nums:
        return True
    # When BOTH EN and ZH carry explicit scale units (thousand/million/billion
    # paired with 千/万/亿), compare exact scaled values so "500 million" vs "5亿"
    # passes while "500 million" vs "500万" is caught. Bare digits vs Chinese scale
    # ("10000 dollars" vs "1万美元") keep legacy diagnostic_only number_mismatch.
    if source_language == "en" and (
        re.search(r"\b(?:thousand|million|billion)\b", source or "", re.IGNORECASE)
        and re.search(r"十亿|千万|百万|亿|万|千", translated or "")
    ):
        src_scaled = _scaled_quantities(source, chinese=False)
        tgt_scaled = _scaled_quantities(translated, chinese=True)
        if src_scaled and tgt_scaled:
            return src_scaled == tgt_scaled
    if source_nums == translated_nums:
        return True
    # East Asian discount arithmetic equivalence (e.g. "20% 할인" / "20% off" <-> "打8折" / "打八折").
    # Only swaps exact verified discount percentages paired with explicit "折" (or "半价").
    discount_matches = _DISCOUNT_PCT_RE.findall(source or "")
    if discount_matches and re.search(r"折|半价", translated or ""):
        adj_src = set(source_nums)
        adj_tgt = set(translated_nums)
        swapped = False
        for pct in discount_matches:
            equivalents = _ZH_DISCOUNT_EQUIV.get(pct, ())
            for eq in equivalents:
                if eq == "半价" and "半价" in (translated or ""):
                    adj_src.discard(pct)
                    swapped = True
                    break
                if re.search(rf"(?<!\d){re.escape(eq)}\s*折", translated or ""):
                    adj_src.discard(pct)
                    adj_tgt.discard(re.sub(r"[.,]", "", eq))
                    swapped = True
                    break
        if swapped and adj_src == adj_tgt:
            return True
    # English named month paired with a day or temporal preposition
    # (e.g. "December 28th" -> "12月28号", "rerun back in July" -> "7月复刻"):
    # only accept the exact matching "<month_num>月" in Chinese, never a wrong month.
    if source_language == "en" and source_nums < translated_nums:
        en_months = {
            _EN_MONTH_TO_NUM[(m.group(1) or m.group(2)).casefold()]
            for m in _EN_MONTH_DAY_RE.finditer(source or "")
        } | {
            _EN_MONTH_TO_NUM[m.group(1).casefold()]
            for m in _EN_MONTH_PREP_RE.finditer(source or "")
        }
        matched_months = {
            month for month in en_months
            if re.search(rf"(?<!\d){month}月", translated or "")
        }
        if matched_months and (source_nums | matched_months) == translated_nums:
            return True
    # Mixed Arabic + Chinese small numerals in one cue (e.g. 星5が2キャラ...12月31日 -> 两个五星...12月31日).
    if translated_nums < source_nums:
        missing = source_nums - translated_nums
        if all(
            token in _ZH_SMALL_DIGIT_CHARS
            and any(ch in translated for ch in _ZH_SMALL_DIGIT_CHARS[token])
            for token in missing
        ):
            return True
    return False


def _contains_term(text: str, term: str, source_language: str = "en") -> bool:
    if not term.strip():
        return False
    if source_language == "ja":
        return unicodedata.normalize("NFKC", term) in unicodedata.normalize("NFKC", text)
    if re.search(r"[A-Za-z0-9]", term):
        return _english_term_pattern(term).search(text) is not None
    if source_language == "ko":
        return korean_term_matches(text, term)
    return term in text


def _effective_source_evidence(*sources: str) -> tuple[str, ...]:
    """Return unique source-language evidence without merging transcripts."""
    evidence = []
    seen = set()
    for source in sources:
        value = str(source or "").strip()
        if value and value not in seen:
            evidence.append(value)
            seen.add(value)
    return tuple(evidence)


# Compatibility for callers that still import the historical helper.
_effective_english_evidence = _effective_source_evidence


_ENGLISH_RESIDUE_WORDS = {
    "a", "an", "and", "are", "as", "at", "be", "because", "but", "by",
    "can", "do", "for", "from", "have", "he", "her", "his", "i", "if",
    "in", "is", "it", "me", "my", "no", "not", "of", "on", "or", "our",
    "she", "that", "the", "their", "this", "to", "was", "we", "what",
    "when", "where", "will", "with", "you", "your",
}

_ALLOWED_LATIN_TOKENS = TECHNICAL_LATIN | {
    "AI", "AOE", "ATK", "BGM", "BOSS", "CD", "CPU", "DEF", "DMG", "DPS",
    "ER", "EXP", "FPS", "GPU", "HP", "NPC", "OST", "PC", "PVP", "SFX",
    "UI", "UID", "URL", "VPN",
}
_JAPANESE_KANA_RE = re.compile(r"[\u3040-\u30ff]")
_KOREAN_HANGUL_RE = re.compile(r"[\u1100-\u11ff\u3130-\u318f\uac00-\ud7af]")


def _mask_literal_phrases(text: str, phrases: Iterable[str]) -> str:
    masked = text
    for phrase in sorted(set(phrases), key=len, reverse=True):
        if not phrase.strip():
            continue
        escaped = re.escape(phrase).replace(r"\ ", r"\s+")
        masked = re.sub(
            rf"(?<![A-Za-z0-9]){escaped}(?![A-Za-z0-9])",
            lambda match: " " * len(match.group(0)),
            masked,
            flags=re.IGNORECASE,
        )
    return masked


# The lowercase noun "discord" can mean disagreement. Only exact branded
# spelling in the current source is unambiguous for suppressing a review card.
_PLATFORM_WORD = re.compile(r"\b(?:Discord|YouTube)\b")


def _grounded_platforms(source: str, translation: str) -> str:
    """Exempt only the literal platform names covered by this source ID."""
    if not re.search(r"youtube|discord", translation, re.I):
        return translation
    source = re.sub(r"\btacet\s+discord\b", " ", source, flags=re.I)
    available = [m.group() for m in _PLATFORM_WORD.finditer(source)]

    def consume(match):
        token = match.group()
        if token not in available:
            return match.group()
        available.remove(token)
        return " "

    return re.sub(r"(?<![a-z0-9_])(?:youtube|discord)(?![a-z0-9_])",
                  consume, translation, flags=re.I)


def _has_english_residue(
    text: str, *, allowed_phrases: Iterable[str] = (), include_attached: bool = False,
) -> bool:
    checked_text = _mask_literal_phrases(text, allowed_phrases)
    # Flag attached names in the review queue without changing the legacy
    # correction validator's Unicode word-boundary contract.
    pattern = r"(?<![A-Za-z0-9_])[A-Za-z]{2,}(?![A-Za-z0-9_])" if include_attached else r"\b[A-Za-z]{2,}\b"
    words = re.findall(pattern, checked_text)
    for word in words:
        if word in TECHNICAL_LATIN or (
            word.upper() in _ALLOWED_LATIN_TOKENS and word.upper() not in TECHNICAL_LATIN
        ):
            continue
        # A first-pass residual may be the entire target. A missing Han
        # character must not silently clear an unresolved name or phrase.
        if include_attached and check_english_residual(word)[0]:
            return True
        if word == word.lower() and word in _ENGLISH_RESIDUE_WORDS:
            return True
        # A title-cased/mixed-case token inside an otherwise Chinese subtitle is
        # usually an untranslated proper noun. Keep common all-caps game
        # abbreviations above, but require names such as Violet or Wangchuan to
        # be translated or reviewed.
        if any("\u3400" <= char <= "\u9fff" for char in checked_text):
            return True
    return False


def _has_japanese_kana_residue(text: str) -> bool:
    """Return whether a Chinese target still contains Japanese kana.

    Japanese and Simplified Chinese legitimately share Han characters. Kana is
    therefore the reliable, language-specific signal of untranslated Japanese
    surface text.
    """

    return bool(_JAPANESE_KANA_RE.search(text or ""))


def _has_korean_residue(text: str) -> bool:
    return bool(_KOREAN_HANGUL_RE.search(text or ""))


# ---- ASR 垃圾行检测 ------------------------------------------------------
#
# 这几类不是翻译缺陷，而是上游 ASR 把非语音内容或片尾署名当成了台词。
# music.py 已经剥掉音乐/掌声/音效类标注（data/music.txt + _CUE_LABEL），
# 这里只补它没有覆盖的部分，避免与既有清洗重复判定。

_CREDIT_LINE_RE = re.compile(
    r"(?i)\b(?:subtitles?|subs|subbing|captioning|captions|transcription|"
    r"transcribed|translation)\s+by\b"
    r"|\bcastingwords\b|\brev\.com\b|\bamara\.org\b"
    r"|\bopensubtitles\b|\bsubscene\b"
)
_NOISE_COMMAND_RE = re.compile(
    r"(?i)[\[\(\{]\s*(?:beep\w*|bleep\w*|inaudible\w*|unintelligible\w*|"
    r"muffled|crosstalk|static|noise|click\w*|alarm|siren|laughter|laughing|"
    r"chuckl\w+|sighs?|gasps?|cough\w+|whisper\w+|groan\w+|screaming|"
    r"speaking\s+(?:a\s+)?foreign\s+language|foreign\s+language)"
    # 真实 ASR 常带时间戳（[inaudible 00:12]），所以标签后允许一小段尾巴。
    r"\b[^\]\)\}]{0,24}[\]\)\}]"
    r"|\bignore\s+(?:the\s+)?noise\b"
)
_REPEAT_NORMALIZE_RE = re.compile(
    r"[^0-9a-z\u3040-\u30ff\u4e00-\u9fff\uac00-\ud7af]+"
)
# 复读单元的下限：口语里 "very good, very good" 这种短重复是正常表达，
# 只有足够长的整句回声才是 ASR 故障。
_REPEAT_UNIT_MIN_CHARACTERS = 12
_REPEAT_UNIT_MIN_WORDS = 3
# 实测踩坑：`wait wait wait wait wait wait wait wait` 与 `Woah woah woah...`
# 是真人反复喊话，词数够多但只有一个不同的词。真正的 ASR 回声是整句复述，
# 所以还要求重复单元里至少有这么多个不同的词。
_REPEAT_UNIT_MIN_DISTINCT_WORDS = 3
# 信息密度：相对阈值与绝对下限同时生效才命中。单看 chars_per_minute 无法
# 区分「长停顿里只说了一个词」和「ASR 整段漏识别」，前者在任何语言里都合法。
# 所以要求：时长够长 + 源文本几乎为空 + 密度明显低于本片典型水平。
_LOW_INFO_DENSITY_RATIO = 0.25
_LOW_INFO_DENSITY_MIN_DURATION_MS = 6000
_LOW_INFO_DENSITY_MAX_CHARACTERS = 3


def _has_credit_line(text: str) -> bool:
    """Detect end-credit attribution the ASR mistook for dialogue."""
    return bool(_CREDIT_LINE_RE.search(text or ""))


def _has_noise_command(text: str) -> bool:
    """Detect non-speech cues left behind after music/SFX stripping."""
    return bool(_NOISE_COMMAND_RE.search(text or ""))


def _secondary_repeats_boundary(candidates, index):
    """Flag a secondary-only cue replaying the end of an overlapping primary."""
    current = candidates[index]
    if index == 0 or current.primary_evidence or not current.secondary_evidence:
        return False
    previous = candidates[index - 1]
    if not previous.primary_evidence:
        return False
    overlap = min(timestamp_to_ms(previous.end), timestamp_to_ms(current.end)) - max(
        timestamp_to_ms(previous.start), timestamp_to_ms(current.start),
    )
    if overlap < 1000:
        return False
    left = re.findall(r"[a-z0-9]+", previous.primary_evidence.casefold())
    right = re.findall(r"[a-z0-9]+", current.secondary_evidence.casefold())
    return any(
        left[-size:] == right[:size] and len(set(right[:size])) >= 4
        for size in range(6, min(len(left), len(right), 32) + 1)
    )


def _has_repeated_clause(text: str) -> bool:
    """Detect one cue that is the same clause echoed back to back.

    归一化（转小写、去空白与标点）后前半必须与后半完全相等。对有空格分隔
    的语言再要求词级前后半也相等，并设最小长度与最小词数，避免把正常的
    口语重复当成 ASR 回声。
    """
    normalized = _REPEAT_NORMALIZE_RE.sub(" ", str(text or "").lower()).strip()
    if not normalized:
        return False
    compact = normalized.replace(" ", "")
    half = len(compact) // 2
    if (
        len(compact) % 2
        or half < _REPEAT_UNIT_MIN_CHARACTERS
        or compact[:half] != compact[half:]
    ):
        return False
    words = normalized.split()
    if len(words) < 2:
        # 中文/日文没有词分隔，字符级判定已经足够。
        return True
    word_half = len(words) // 2
    if len(words) % 2 or word_half < _REPEAT_UNIT_MIN_WORDS:
        return False
    unit = words[:word_half]
    if unit != words[word_half:]:
        return False
    return len(set(unit)) >= _REPEAT_UNIT_MIN_DISTINCT_WORDS


def _characters_per_minute(text: str, duration_ms: int) -> float:
    """Return visible characters per minute, or 0 when duration is unusable."""
    if duration_ms <= 0:
        return 0.0
    visible = len(re.sub(r"\s+", "", text or ""))
    return visible / (duration_ms / 60000.0)


AUTOMATIC_REVIEW_REASONS = {
    "empty_translation",
    "number_mismatch",
    "term_mismatch",
    "english_residue",
    "kana_residue",
    "hangul_residue",
    "negation_missing",
    "suspected_name",
    "incomplete_fragment",
    # Kept for manifests generated before the risk split.
    "semantic_marker_missing",
    # 2026-08-10 三语审计：这些 Source Truth 级风险此前不进自动 Reviewer，
    # 导致 EN unknown_entity(35)+text_conflict(25) 全部 defer、Round 2
    # eligible=0、English Reviewer 完全不执行（Froolova→"那个人" 漏网）。
    # 未知/幻觉专名、源冲突、源不可靠必须由 Reviewer 复核。
    "unknown_entity",
    "hallucinated_entity",
    "source_unresolved",
    "text_conflict",
    # ASR 垃圾行里的复读句与信息密度过低都可能误判（正常口语重复、稀疏
    # 对白），交 Reviewer 复核。credit_line / noise_command 是确定性垃圾，
    # 刻意不进本集合，只记分并进 TRIAGE_ADVISORY_REASONS，避免无谓放大
    # review_required_count。
    "repeated_clause",
    "low_info_density",
}

MANUAL_REVIEW_REASONS = {
    # Correctly translated names still deserve a human glance because ASR may
    # have selected the wrong person while producing a plausible translation.
    # This reason never blocks Round 2 or auto-replaces Round 1 by itself.
    "person_name_present",
    # A source-context brand may safely remain in Latin script for this task,
    # but only a human can confirm the brand identity and desired house style.
    "contextual_entity_preserved",
    "contextual_entity_unverified",
    "term_variant_unverified",
    "kinship_gender_unverified",
    "gacha_attempt_ambiguous",
    "imperative_mood_changed",
    "possessive_relation_unverified",
    "context_resolution_unverified",
    "subject_object_unverified",
    "kinship_specificity_unverified",
    "action_direction_unverified",
    "spatial_relation_unverified", "unsupported_detail_unverified", "unfinished_clause_unverified",
    "exclusive_scope_added", "ungrounded_title_added", "question_mood_dropped",
    "epistemic_hedge_dropped", "ungrounded_character_added",
    "asr_low_confidence", "asr_context_unverified",
}

_SOURCE_FRAGMENT_RE = re.compile(
    r"\b(?:a|an|the|for|or|and|but|to|of|with|because|if|when|"
    r"which|who|whose|is|are|was|were|has|have|had|do|does|did|"
    r"my|your|our|their)\s*[,:;-]*$",
    re.IGNORECASE,
)
_TRANSLATION_FRAGMENT_RE = re.compile(
    r"(?:一个|一种|这个|那个|还挺|非常|有点|是个|为了|因为|如果|"
    r"关于|作为|或者|以及|并且|但是|不过|而且|或|和|与|跟|但|"
    r"对|在|从|向|把|被|给|比|很|第|的)$"
)
_VALID_ONE_CHAR_ZH_REPLIES = frozenset(
    "啊哦嗯喂咦诶呀唉哈哼嘿呜哇嘶嘘行好对是不走停来看等快冲操草靠干赢输谁哪啥吗呢吧嘛哟耶"
)
_KO_DANGLING_TAIL_RE = re.compile(
    r"(?:의|을|를|은|는|에|에서|으로|로|와|과|이|가)\s*$"
)
_JA_FRAGMENT_TARGET_RE = re.compile(
    r"(?:的|和|与|在|对|把|让|如果|因为|为了)$"
)
_KO_FRAGMENT_TARGET_RE = re.compile(
    r"(?:(?<!目)的|如果|因为|为了|(?:^|[\s，,、；;])(?:和|与|在|对|把|让|从|向|给))$"
)


def _is_single_char_orphan(source: str, target: str) -> bool:
    """Detect a 1-character mid-word/prefix split (e.g. お→各, 이→这) without flagging replies."""
    if re.search(r"[!?！？…]", source + target):
        return False
    src_clean = re.sub(r"""[\s.,，。、；;：:‘’“”'"\-—~～]+""", "", source)
    tgt_clean = re.sub(r"""[\s.,，。、；;：:‘’“”'"\-—~～]+""", "", target)
    return (
        len(src_clean) == 1
        and len(tgt_clean) == 1
        and tgt_clean not in _VALID_ONE_CHAR_ZH_REPLIES
    )


def _is_incomplete_fragment(english: str, translated: str,
                            source_language: str = "en") -> bool:
    source = re.sub(r"(?:>>+|\[[^\]]+\])", " ", english).strip()
    if source_language == "ja":
        target = translated.strip()
        if not source or not target:
            return False
        if _is_single_char_orphan(source, target):
            return True
        return bool(
            re.search(r"(?:\u306e|\u3068|\u306b|\u3066|\u304c|\u3092|\u306f|\u3082|\u304b\u3089|\u306a\u306e)\s*$", source)
            and _JA_FRAGMENT_TARGET_RE.search(target)
        )
    if source_language == "ko":
        target = translated.strip()
        if not source or not target:
            return False
        if _is_single_char_orphan(source, target):
            return True
        return bool(
            _KO_DANGLING_TAIL_RE.search(source)
            and _KO_FRAGMENT_TARGET_RE.search(target)
        )
    target = translated.strip().rstrip("，,、；;：:")
    if not source or not target:
        return False
    if _SOURCE_FRAGMENT_RE.search(source) and _TRANSLATION_FRAGMENT_RE.search(target):
        return True
    if (not re.search(r"[.!?。！？…]\s*$", source)
            and re.search(r"[，,]\s*(?:与|和|向|对|把|被|给)$", target)):
        return True
    return False


def _has_suspected_forgotten_name(english: str) -> bool:
    """Catch likely ASR-corrupted names only when the dialogue says it forgot one."""
    if ">>" not in english:
        return False
    lowered = english.casefold()
    forgot_context = re.search(
        r"\b(?:don'?t|do not|can'?t|cannot)\b.{0,28}"
        r"\b(?:remember|recall)\b|\bforgot(?:ten)?\b",
        lowered,
    )
    if not forgot_context:
        return False
    after_marker = english.split(">>", 1)[1].strip()
    return re.match(r"[A-Z][A-Za-z]{2,}(?:\s+something)?\b", after_marker) is not None


# Bare -면 can be a noun or a discourse marker (정리하면, 따르면).
# Only an explicit hypothetical or a marked -다면 clause warrants escalation.
_KO_EXPLICIT_CONDITION = re.compile(
    r"(?<![가-힣])만약(?:에)?(?![가-힣])[^.!?。！？]*[가-힣](?:면|거든)(?![가-힣])"
    r"|[가-힣]다면(?![가-힣])"
)
_KO_CONDITION_TRANSLATION = re.compile(
    r"如果|(?<!主)要是|只要|若是|万一|一旦|除非|的话|假如|假使|倘若|假若"
    r"|(?:^|[\s，,。！？]|但|不过|可是)若(?!干)"
)


def _requires_condition_review(language: str, source: str, reasons: set[str]) -> bool:
    return (
        language == "ko"
        and "condition_marker_missing" in reasons
        and bool(_KO_EXPLICIT_CONDITION.search(source))
    )


def _same_inventory_count(source, translation):
    """An observed count can introduce a description, not a viewing condition."""
    if not source.lstrip().startswith("if you "):
        return False
    phrase = re.match(
        r"^if you (?:take a )?look at ([^,;.!?]{1,96}),\s*"
        r"(?:it|he|she|they|these|those) (?:has|have) "
        r"(10|[1-9]|one|two|three|four|five|six|seven|eight|nine|ten)\b(?![.,]\d)",
        source.strip(),
    )
    if not phrase or re.search(
        r"\b(?:then|will|would|must|can|could|only|otherwise|may|might|if|unless|"
        r"night|dawn|dusk|midnight|distance|angle|before|after|during|while|when)\b",
        source[phrase.start(1):],
    ):
        return False
    observed = re.match(
        r"^(?:你|您|大家)看(?:看|一下)?[^。！？!?]{1,64}?有\s*"
        r"(10|[1-9一二两三四五六七八九十])(?![零〇一二两三四五六七八九十百千万亿点\d]|[.,]\d)",
        translation.strip(),
    )
    if not observed:
        return False
    value = phrase.group(2)
    words = "one two three four five six seven eight nine ten".split()
    count = int(value) if value.isdigit() else words.index(value) + 1
    return observed.group(1).replace("两", "二") in (str(count), "一二三四五六七八九十"[count - 1])


def _semantic_marker_issues(english: str, translated: str,
                            source_language: str = "en") -> set[str]:
    if source_language == "ja":
        # Exclude common non-negating lexical compounds containing なく/ぬ/非/不,
        # while preserving real negations (時間もなく / 驚く間もなく / 逆らぬ / できぬ).
        negative_source = re.sub(
            r"(?<!ひ)まもなく|(?<![時期空仲るくぐすつぬぶむ])間もなく"
            r"|少なくとも|非常に|非常口|非常時|不思議|是非"
            r"|かもしれ(?:ません|ない|なく)"
            r"|過言(?:では|じゃ)(?:ない|なく|なかった|ありません(?:でした)?)"
            r"|死ぬ|往ぬ|去ぬ|たぬき|ぬくもり|ぬるい|ぬれる|ぬぐ|ぬく|ぬすむ|ぬける|ぬけ"
            r"|(?<![\u3040-\u309f\u4e00-\u9fff])(?:いぬ|きぬ|ぬる|ぬし|ぬま|ぬの)",
            " ",
            english,
        )
        # Japanese speculative soft-assertion "(ん)じゃないかな / ではないかな"
        # ("I think it's probably...") is not a logical negation when Chinese
        # conveys speculation/hedging. Consume once so any real negation remains checked.
        _ja_spec_neg = r"(?:ん)?(?:じゃ|では)ないかな"
        if re.search(_ja_spec_neg, negative_source) and re.search(
            r"应该|大概|可能|吧|觉得|猜|估计|或许|恐怕|似乎|看来|极高|很大",
            translated,
        ):
            negative_source = re.sub(_ja_spec_neg, " ", negative_source, count=1)
        # Consume at most one matched lexical negation pair; a second negation still triggers.
        if re.search(r"只有|仅有|唯有|只剩", translated):
            negative_source = re.sub(
                r"しか(?:いない|いません)", " ", negative_source, count=1,
            )
        if "失控" in translated:
            negative_source = re.sub(
                r"(?:制御できな(?:い|く)|コントロールできな(?:い|く)|抑えられな(?:い|く))",
                " ",
                negative_source,
                count=1,
            )
        if re.search(r"失去(?:了)?意识|昏迷", translated):
            negative_source = re.sub(r"意識がな(?:い|く)", " ", negative_source, count=1)
        if "失效" in translated:
            negative_source = re.sub(r"効果がな(?:い|く)", " ", negative_source, count=1)
        has_negative = bool(re.search(
            r"(?:\u306a\u3044|\u306a\u304f"
            r"|(?<=[\u3040-\u309f\u4e00-\u9fff])(?<![死往去し])\u306c(?![くぐするれけっ])"
            r"|\u307e\u305b\u3093|\u7121\u3057|\u4e0d|\u975e)",
            negative_source,
        ))
        # Conditional 〜ば always attaches to an e-row stem (or なら+ば); passive/lexical
        # ば (呼ばれた, 選ばれ, 飛ばす, ばかり, ことば, やばい, がんばって) is excluded.
        # Exclude epistemic "かもしれない/かもしれません" (contains substring もし),
        # topic introducer "といえば/と言えば", and ordinary "普段なら" / polite "ありましたら".
        condition_source = re.sub(
            r"(?<![\w])(?:もしもし|たとえば|例えば)(?![\w])|ばらばら"
            r"|かもしれ(?:ません|ない|なく|ぬ)"
            r"|とい(?:え|っ)ば|と言えば",
            " ",
            english,
        )
        if re.search(r"普段なら", condition_source) and re.search(
            r"平时|通常|一般|平常|往常", translated,
        ):
            condition_source = re.sub(r"普段なら", " ", condition_source, count=1)
        if re.search(r"(?:あり|ござい)ましたら", condition_source) and re.search(
            r"有什么|有任何|欢迎", translated,
        ):
            condition_source = re.sub(r"(?:あり|ござい)ましたら", " ", condition_source, count=1)
        has_condition = bool(re.search(
            r"(?:\u3082\u3057|\u306a\u3089"
            r"|(?<=[えけげせぜてでねへべめれら])\u3070(?!かり|っか)"
            r"|\u305f\u3089|\u306a\u3051\u308c\u3070|\u9664\u3044\u3066|\u5834\u5408)",
            condition_source,
        ))
        negative_markers = ("不", "没", "无", "非", "别", "未", "莫", "休想")
        condition_markers = ("如果", "若", "如有", "要是", "除非", "只要", "一旦", "的话", "是否", "能不能", "会不会")
        issues = set()
        if has_negative and not any(marker in translated for marker in negative_markers):
            issues.add("negation_missing")
        if has_condition and not any(marker in translated for marker in condition_markers):
            issues.add("condition_marker_missing")
        return issues
    if source_language == "ko":
        # Match the attributive expression once. Other negatives in the same
        # cue still require independent evidence in the target.
        negative_source = english
        if re.search(r"失去(?:了)?意识的", translated):
            negative_source = re.sub(
                r"(?<!\w)의식이\s+없는(?=\s)", " ", negative_source, count=1,
            )
        # Korean rhetorical confirmation questions (-지 않아? / -지 않냐? "isn't it?")
        # naturally map to Chinese affirmative rhetorical tags (…吧？/…吗？);
        # consume only the trailing question form so any other negation stays checked.
        _ko_rhet_q = r"지\s*않(?:아|냐|니|아요|나요|습니까)\s*[?？]"
        if re.search(_ko_rhet_q, negative_source) and re.search(
            r"(?:吧|吗|呢|呀|啊|嘛)[？?]*", translated,
        ):
            negative_source = re.sub(_ko_rhet_q, "?", negative_source, count=1)
        has_negative = bool(re.search(
            r"(?:^|\s)(?:안|못)(?:\s|$)|지\s*않|는\s*건\s*아니|절대.{0,8}않|없",
            negative_source,
        ))
        has_condition = bool(re.search(
            r"(?:면|다면|거든|니까|지만|는데)(?:\s|[,，.]|$)", english,
        ))
        issues = set()
        if has_negative and not any(marker in translated for marker in (
            "不", "没", "无", "非", "别", "未", "绝不", "不会", "不能",
        )):
            issues.add("negation_missing")
        if _KO_EXPLICIT_CONDITION.search(english):
            if not _KO_CONDITION_TRANSLATION.search(translated):
                issues.add("condition_marker_missing")
        elif has_condition and not any(marker in translated for marker in (
            "如果", "要是", "只要", "若是", "万一", "一旦", "除非",
            "因为", "由于", "既然", "所以",
            "但是", "但", "不过", "却", "而", "然而", "可是", "反而", "虽然", "虽",
            "的话",
        )):
            issues.add("condition_marker_missing")
        return issues
    lowered = english.casefold()
    negative_source = re.sub(
        r"\b(?:no wonder|no doubt|not only)\b", "", lowered
    )
    # "Oh, no" is a distress exclamation, not a logical negation. Consume only
    # the interjection when Chinese conveys distress/exclamation so any real
    # negation elsewhere in the cue remains checked.
    if (
        re.search(r"\boh[,\s]+no\b", negative_source)
        and re.search(r"完了|糟了|糟糕|天哪|天呐|坏了|不妙|哎呀|大事不好", translated)
    ):
        negative_source = re.sub(r"\boh[,\s]+no\b", " ", negative_source, count=1)
    # A complete invitation can be affirmative in Chinese. Require both
    # utterances to match, so an additional negative clause stays visible.
    if (
        re.fullmatch(r"won['’]t you (?:have|take) a seat\s*[?？]", lowered.strip())
        and re.fullmatch(r"请(?:您)?坐(?:下)?(?:吧)?[？?。！!]?", translated.strip())
    ):
        negative_source = ""
    if re.match(r"^\s*it (?:wasn['’]t|was not) until\b.+\bthat\b", lowered, re.S) and re.search(
        r"直到[^。？！!?]+才", translated,
    ):
        negative_source = re.sub(r"^\s*it (?:wasn['’]t|was not) until\b", "", negative_source)
    # Consume the inverted delay, not any independent negative in the clause.
    if (
        re.match(r"^\s*not\s+until\s+[^.!?;。！？；]+\bdid\s+\w", lowered)
        and re.match(r"^\s*直到[^.!?;。！？；]+才\s*\w", translated)
    ):
        negative_source = re.sub(r"^\s*not\s+until\b", "", negative_source)
    # "does not launch until Jan 14" -> "要到1月14号才上线"
    _delay_until = r"\b(?:(?:does|do|did|will)\s+not|(?:doesn|don|didn|won)['’]t)\s+[a-z]+\s+until\b"
    if re.search(_delay_until, negative_source) and re.search(r"(?:要|直)?到[^。！？!?]+才", translated):
        negative_source = re.sub(_delay_until, " ", negative_source, count=1)
    # "not far behind" -> "紧随其后 / 紧跟"
    if re.search(r"\bnot\s+far\s+behind\b", negative_source) and re.search(
        r"紧随其后|紧跟|相距不远|没差多远|就在后面", translated,
    ):
        negative_source = re.sub(r"\bnot\s+far\s+behind\b", " ", negative_source, count=1)
    # English negative tag question paired with a Chinese confirmation tag;
    # consume only the trailing tag so any main-clause negation remains checked.
    _tag_q = r",\s*(?:haven|hasn|hadn|isn|aren|wasn|weren|don|doesn|didn|won|wouldn|can|couldn|shouldn)['’]t\s+(?:you|we|they|he|she|it|there)\s*[?？]\s*$"
    if (
        re.search(_tag_q, negative_source)
        and re.search(r"(?:对吧|是吧|不是吗|对不对|是不是|对吗|是吗|吧)[？?]*\s*$", translated.strip())
    ):
        negative_source = re.sub(_tag_q, "?", negative_source, count=1)
    condition_source = re.sub(r"\bas if\b", "", lowered)
    # A present-tense inventory introduced by "if you look at ..." may
    # be rendered as a direct invitation to look. Require an explicit Chinese
    # cue and count, and leave other conditions, denials and quantities intact.
    if _same_inventory_count(condition_source.strip(), translated):
        condition_source = re.sub(r"^\s*if\b", "", condition_source, count=1)
    # Consume only a leading conditional with its corresponding Chinese form.
    if re.match(r"^\s*一旦", translated):
        condition_source = re.sub(r"^\s*if\b", "", condition_source)
    elif re.match(r"^\s*(?:哪怕|就算|即使|即便)", translated):
        condition_source = re.sub(r"^\s*even if\b", "", condition_source)
    elif re.match(r"^\s*当且仅当\s*\w", translated):
        condition_source = re.sub(r"^\s*if\s+and\s+only\s+if\b", "", condition_source)
    has_negative = re.search(
        r"\b(?:no|not|never|without|neither|nor|cannot|"
        r"(?:ca|could|do|does|did|is|are|was|were|have|has|had|wo|would|"
        r"should|must|need|sha|ai)n['’]t)\b", negative_source
    )
    has_condition = re.search(
        r"\b(if|unless|whether)\b", condition_source
    )
    negative_markers = (
        "不", "没", "未", "无", "别", "并非", "绝非", "从不", "绝不",
        "免", "缺", "少", "零", "休想", "不曾",
    )
    condition_markers = (
        "如果", "若", "如有", "要是", "除非", "只要", "只有在", "是否", "的话",
        "能不能", "会不会", "到底", "取决于",
    )
    issues = set()
    if has_negative and not any(marker in translated for marker in negative_markers):
        issues.add("negation_missing")
    has_chinese_choice = re.search(
        r"([\u3400-\u9fff])不\1", translated
    )
    if (
        has_condition
        and not any(marker in translated for marker in condition_markers)
        and not has_chinese_choice
    ):
        issues.add("condition_marker_missing")
    return issues


def _semantic_marker_missing(english: str, translated: str,
                             source_language: str = "en") -> bool:
    """Backward-compatible boolean used by the Round 2 validation gate."""
    return bool(_semantic_marker_issues(english, translated, source_language))


def is_low_confidence_asr(meta: dict | None) -> bool:
    """Detect acoustically degraded ASR cues without tripping on single onset tokens."""
    if not isinstance(meta, dict):
        return False
    mean_wp = meta.get("mean_word_prob")
    nsp = meta.get("no_speech_prob")
    avg_lp = meta.get("avg_logprob")
    non_init_min = meta.get("non_initial_min_prob")
    consec = meta.get("consecutive_low_words")
    if isinstance(consec, str) and re.fullmatch(r"[0-9]{1,9}", consec):
        consec = int(consec)
    if type(consec) is not int:
        consec = 0
    if isinstance(mean_wp, (int, float)) and mean_wp < 0.65:
        return True
    if (isinstance(nsp, (int, float)) and nsp >= 0.80
            and isinstance(mean_wp, (int, float)) and mean_wp < 0.72):
        return True
    if consec >= 2:
        return True
    if (isinstance(avg_lp, (int, float)) and avg_lp < -0.45
            and isinstance(non_init_min, (int, float)) and non_init_min < 0.20):
        return True
    return False


def load_whisper_confidence(
    path: str | Path,
    *,
    source_path: str | Path | None = None,
    source_language: str | None = None,
) -> dict[tuple[str, str], dict]:
    """Read an optional Whisper confidence sidecar (private regular file only)."""
    import stat
    from pipeline.parser.srt_parser import parse_srt

    target = Path(path)
    try:
        info = target.lstat()
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                or getattr(info, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)):
            return {}
        payload = json.loads(target.read_bytes().decode("utf-8"))
        if (not isinstance(payload, dict)
                or type(payload.get("schema_version")) is not int
                or payload["schema_version"] != 1
                or (source_language is not None and payload.get("language") != source_language)):
            return {}
        cues = payload.get("cues")
        if not isinstance(cues, list):
            return {}
        originals = None
        if source_path is not None:
            originals = {}
            for row in parse_srt(str(source_path)):
                stamp = (row.start, row.end)
                originals[stamp] = None if stamp in originals else (row.id, row.text)
    except (OSError, ValueError, UnicodeError, RecursionError):
        return {}
    index: dict[tuple[str, str], dict] = {}
    for entry in cues:
        if not isinstance(entry, dict):
            continue
        stamp = (entry.get("start"), entry.get("end"))
        if not all(isinstance(v, str) and v for v in stamp):
            continue
        if originals is not None and (
            type(entry.get("id")) is not int
            or originals.get(stamp) != (entry["id"], entry.get("text"))
        ):
            continue
        if stamp not in index or is_low_confidence_asr(entry):
            index[stamp] = entry
    return index


_EN_RECIPIENT_MISMATCH = re.compile(
    r"\b(?:(?P<singular>I)|we)(?:['’](?:ll|d))?\s+"
    r"(?:(?:can|could|would|will|may|might|must|should|ever|only|just|still|really|never)\s+){0,3}"
    r"(?:give|gave|offer|offered|lend|lent|send|sent|show|showed|tell|told)\s+"
    r"(?(singular)me|us)\b",
    re.IGNORECASE,
)


def _ja_kanji_track_disagreement(primary: str, secondary: str) -> list[tuple[str, str]]:
    """Detect substantive kanji/katakana noun divergence between JA dual tracks.

    Whole-sentence similarity ratios miss 2-4 char kanji homophone swaps on
    35+ char Japanese sentences (e.g. 脅迫者 vs 漂白者, 逆層黒石 vs 逆走黒石,
    原神 vs 名刺, 新サメ vs 審査名). Benign hiragana<->kanji spelling variants
    (e.g. つなげる vs 繋げる, いか vs 以下) are ignored.
    """
    from difflib import SequenceMatcher
    left_norm = re.sub(r"[\s\W_]+", "", unicodedata.normalize("NFKC", primary or ""))
    right_norm = re.sub(r"[\s\W_]+", "", unicodedata.normalize("NFKC", secondary or ""))
    if not left_norm or not right_norm or left_norm == right_norm:
        return []
    hits: list[tuple[str, str]] = []
    for tag, i1, i2, j1, j2 in SequenceMatcher(None, left_norm, right_norm, autojunk=False).get_opcodes():
        if tag != "replace":
            continue
        l_seg, r_seg = left_norm[i1:i2], right_norm[j1:j2]
        if len(l_seg) > 8 or len(r_seg) > 8:
            continue
        l_kanji = re.findall(r"[\u4e00-\u9fff]", l_seg)
        r_kanji = re.findall(r"[\u4e00-\u9fff]", r_seg)
        l_kana = re.findall(r"[\u30a0-\u30ff]", l_seg)
        r_kana = re.findall(r"[\u30a0-\u30ff]", r_seg)
        if (
            (l_kanji and r_kanji and set(l_kanji) != set(r_kanji))
            or (len(l_kanji) >= 2 and len(r_kana) >= 2)
            or (len(r_kanji) >= 2 and len(l_kana) >= 2)
        ):
            hits.append((l_seg, r_seg))
    return hits


def _asr_context_signal(rows: Sequence[Subtitle], index: int, language: str) -> dict | None:
    """Flag universal source pronoun-recipient mismatch for human audio listening."""
    if language != "en":
        return None
    row = rows[index]
    match = _EN_RECIPIENT_MISMATCH.search(row.text)
    if not match:
        return None
    return {
        "reason": "asr_context_unverified",
        "source_span": match.group(),
        "explanation": "主语和受词为同一人称却未用反身代词，请回听动作对象。",
    }


def build_risk_queue(
    candidates: Iterable[SourceCandidate],
    translated_subs: Iterable[Subtitle],
    glossary: Dict[str, str] | None = None,
    person_glossary: Dict[str, str] | None = None,
    is_pure_music: Callable[[str], bool] | None = None,
    clean_music: Callable[[str], str] | None = None,
    source_language: str | None = None,
    context_glossary: Dict[str, str] | None = None,
    asr_confidence: dict | None = None,
    english_alerts: Sequence[dict] = (),
) -> List[RiskItem]:
    """Create a stable list of subtitles deserving a second LLM pass."""
    glossary = glossary or {}
    context_glossary = context_glossary if context_glossary is not None else glossary
    person_glossary = person_glossary or {}
    person_keys_by_target: Dict[str, List[str]] = {}
    for term, chinese in person_glossary.items():
        target = str(chinese).strip()
        if len(re.sub(r"\s+", "", target)) >= 2:
            person_keys_by_target.setdefault(target, []).append(term)
    entity_glossary = {**glossary, **person_glossary}
    candidate_list = list(candidates)
    disputed = set()
    if source_language == "ko" or (not source_language and any(
            c.source_language == "ko" for c in candidate_list)):
        from pipeline.preprocess.korean_overlap import disputed_readings
        disputed = disputed_readings(candidate_list)
    by_time = {(sub.start, sub.end): sub for sub in translated_subs}
    items: List[RiskItem] = []
    canonical_subs = [Subtitle(by_time[(row.start, row.end)].id if (row.start, row.end) in by_time else -i,
                              row.start, row.end,
                              clean_music(preferred_source_text(row)) if clean_music else preferred_source_text(row))
                      for i, row in enumerate(candidate_list, 1)]
    canonical_context = (build_context_evidence(canonical_subs, canonical_subs,
                                               source_language or (candidate_list[0].source_language if candidate_list else 'en'))
                         if len({sub.id for sub in canonical_subs}) == len(canonical_subs) else {})

    # 信息密度是相对信号，得先看全片典型水平；口径与主循环一致（同一份
    # preferred_source_text，同样过 clean_music），否则中位数会被标注拉偏。
    densities: List[float] = []
    for candidate, source in zip(candidate_list, canonical_subs):
        density_source = source.text
        rate = _characters_per_minute(
            density_source,
            timestamp_to_ms(candidate.end) - timestamp_to_ms(candidate.start),
        )
        if rate > 0:
            densities.append(rate)
    low_density_floor = (
        median(densities) * _LOW_INFO_DENSITY_RATIO if densities else 0.0
    )

    # A semantic cue can contain several Whisper rows. Only propagate the
    # bounded local review intervals, never attach the confidence by ordinal.
    review_windows = [
        stamp for stamp, meta in (asr_confidence or {}).items()
        if isinstance(stamp, tuple) and len(stamp) == 2 and isinstance(meta, dict)
        and all(isinstance(t, str) for t in stamp)
        and meta.get("window_review") in ("stalled", "preceding_gap", "uncertain", "disputed")
    ]
    name_conflicts = {}
    if asr_confidence and (source_language == "ja" or (
            not source_language and any(c.source_language == "ja" for c in candidate_list))):
        from bisect import bisect_left
        from pipeline.preprocess.asr_normalize import honorific_alias_conflicts
        name_conflicts = honorific_alias_conflicts(asr_confidence)
        conflict_times = sorted(name_conflicts)
    listening = {}
    if english_alerts:
        from pipeline.preprocess.english_asr import bind_alerts
        listening = bind_alerts(canonical_subs, english_alerts)
    for candidate_index, candidate in enumerate(candidate_list):
        translated = by_time.get((candidate.start, candidate.end))
        text = translated.text if translated else ""
        candidate_language = source_language or candidate.source_language or "en"
        english = canonical_subs[candidate_index].text
        capcut_en = candidate.capcut_en
        whisper_en = candidate.whisper_en
        if clean_music is not None:
            text = clean_music(text)
            capcut_en = clean_music(capcut_en)
            whisper_en = clean_music(whisper_en)
        # Empty/punctuation-only source rows and pure music/SFX cues carry no
        # translatable meaning. They must not consume Round 2 requests.
        if (
            not english.strip()
            or not any(character.isalnum() for character in english)
            or (is_pure_music is not None and is_pure_music(english))
        ):
            continue
        reasons: List[str] = []
        score = 0

        contextual_entities: list[str] = []
        source_for_term_matching = english
        if candidate_language == "en":
            contextual_entities = list(dict.fromkeys(
                item["surface"]
                for item in resolve_entity_candidates(
                    english,
                    entity_glossary,
                    source_language="en",
                )
                if item.get("classification") == "contextual_entity"
            ))
            source_for_term_matching = _mask_literal_phrases(
                english, contextual_entities,
            )

        source_flags = set(candidate.flags or [])
        if candidate_index in disputed:
            source_flags.add("text_conflict")
        if "text_conflict" in source_flags:
            reasons.append("text_conflict")
            score += 3
        if not text.strip():
            reasons.append("empty_translation")
            score += 10
        # 以下三项判定的是 ASR 源文本：垃圾来自上游识别，不是译文缺陷。
        if _has_credit_line(english):
            reasons.append("credit_line")
            score += 3
        if _has_noise_command(english):
            reasons.append("noise_command")
            score += 2
        boundary_repeat = candidate_language == "en" and _secondary_repeats_boundary(
            candidate_list, candidate_index,
        )
        if boundary_repeat or _has_repeated_clause(english):
            reasons.append("repeated_clause")
            score += 4
        # Only compare machine-readable numbers on both sides. Translating
        # "100" as "一百" or "100 million" as "1亿" is valid and should not be
        # flagged as a numeric mismatch.
        if not _numbers_equivalent(english, text, candidate_language):
            reasons.append("number_mismatch")
            score += 5
        preserved_contextual_entities = [
            surface for surface in contextual_entities
            if _contains_term(text, surface, "en")
        ]
        if preserved_contextual_entities:
            reasons.append("contextual_entity_preserved")
            score += 2
        elif contextual_entities:
            reasons.append("contextual_entity_unverified")
            score += 2
        if candidate_language == "en" and _has_english_residue(
            _grounded_platforms(english, text),
            allowed_phrases=preserved_contextual_entities, include_attached=True,
        ):
            reasons.append("english_residue")
            score += 3
        if candidate_language == "ja" and _has_japanese_kana_residue(text):
            reasons.append("kana_residue")
            score += 4
        if candidate_language == "ko" and _has_korean_residue(text):
            reasons.append("hangul_residue")
            score += 4
        term_hints = {
            term: chinese
            for term, chinese in glossary.items()
            if _contains_term(source_for_term_matching, term, candidate_language)
        }
        term_hints = scoped_term_hints(english, term_hints, candidate_language)
        term_hints.update(literal_term_bindings(english, context_glossary, candidate_language))
        term_hints.update(context_term_bindings(english, canonical_context.get(canonical_subs[candidate_index].id), context_glossary, candidate_language))
        variants = unconfirmed_compound_variants(english, context_glossary, candidate_language)
        if variants:
            reasons.append("term_variant_unverified")
            score += 4
        if kinship_gender_unverified(english, text, candidate_language):
            reasons.append("kinship_gender_unverified")
            score += 4
        evidence_texts = _effective_source_evidence(english, capcut_en, whisper_en)
        person_hints = {
            term: chinese
            for term, chinese in person_glossary.items()
            if any(
                _contains_term(evidence, term, candidate_language)
                or (
                    candidate_language == "en"
                    and len(term) >= 4
                    and term.isalpha()
                    and re.search(
                        rf"(?<![A-Za-z0-9]){re.escape(term)}s(?![A-Za-z0-9])",
                        evidence,
                        re.IGNORECASE,
                    )
                )
                for evidence in evidence_texts
            )
        }
        source_matched_person_targets = set(person_hints.values())
        matched_person_targets = set(source_matched_person_targets)
        prev_source_text = (
            preferred_source_text(candidate_list[candidate_index - 1])
            if candidate_index
            else ""
        )
        has_short_asr_fragment = bool(
            candidate_language == "en" and _SHORT_ASR_FRAGMENT.search(english)
        )
        ungrounded_person_targets: list[str] = []
        for target, aliases in person_keys_by_target.items():
            if target in text and target not in matched_person_targets:
                # Preserve the first registered spelling for target-only hints.
                person_hints[aliases[0]] = target
                matched_person_targets.add(target)
                if candidate_language in {"en", "ja", "ko"} and target not in source_matched_person_targets:
                    in_prev = bool(
                        prev_source_text
                        and any(
                            _contains_term(prev_source_text, k, candidate_language)
                            for k in aliases
                        )
                    )
                    if has_short_asr_fragment or not in_prev:
                        ungrounded_person_targets.append(target)
        if person_hints:
            reasons.append("person_name_present")
            score += 3
        if any(not has_term_translation(term, chinese, text, english, candidate_language,
                                       canonical_context.get(canonical_subs[candidate_index].id))
               for term, chinese in term_hints.items()):
            reasons.append("term_mismatch")
            score += 5
        if not term_hints and _has_suspected_forgotten_name(english):
            reasons.append("suspected_name")
            score += 5
        duration = timestamp_to_ms(candidate.end) - timestamp_to_ms(candidate.start)
        visible_characters = len(re.sub(r"\s+", "", text))
        if (
            duration > 0
            and visible_characters >= 18
            and visible_characters / (duration / 1000) > 14
        ):
            reasons.append("reading_speed")
            score += 2
        # reading_speed 看的是译文显示速度；这里看的是源文本信息量。
        source_characters = len(re.sub(r"\s+", "", english))
        if (
            duration >= _LOW_INFO_DENSITY_MIN_DURATION_MS
            and 0 < source_characters <= _LOW_INFO_DENSITY_MAX_CHARACTERS
            and _characters_per_minute(english, duration) < low_density_floor
        ):
            reasons.append("low_info_density")
            score += 2
        semantic_issues = _semantic_marker_issues(
            english, text, candidate_language,
        )
        if "negation_missing" in semantic_issues:
            reasons.append("negation_missing")
            score += 6
        if "condition_marker_missing" in semantic_issues:
            reasons.append("condition_marker_missing")
            score += 2
        source_title_targets = {
            str(target).strip()
            for term, target in {**context_glossary, **glossary}.items()
            if _contains_term(source_for_term_matching, term, candidate_language)
        } if '《' in text else ()
        semantic_evidence = semantic_review_signals(
            english, text, candidate_language,
            source_title_targets=source_title_targets,
            ungrounded_person_targets=tuple(ungrounded_person_targets),
        )
        acoustic_signal = _asr_context_signal(canonical_subs, candidate_index, candidate_language)
        if candidate_language == 'en':
            semantic_evidence.extend(listening.get(candidate_index, ()))
        if acoustic_signal:
            semantic_evidence.append(acoustic_signal)
        if candidate_language == "ja" and capcut_en and whisper_en:
            from pipeline.preprocess.asr_normalize import (
                load_asr_corrections, normalize_asr_text, scoped_corrections,
            )
            ja_corr = scoped_corrections(load_asr_corrections(source_language="ja"), "ja")
            kanji_diffs = _ja_kanji_track_disagreement(
                normalize_asr_text(capcut_en, ja_corr),
                normalize_asr_text(whisper_en, ja_corr),
            )
            if kanji_diffs:
                preview_pairs = "、".join(f"{l}/{r}" for l, r in kanji_diffs[:3])
                semantic_evidence.append({
                    "reason": "asr_context_unverified",
                    "source_span": kanji_diffs[0][0],
                    "explanation": f"日语双轨存在汉字/专名同音分歧（{preview_pairs}），请结合画面或原声核对。",
                })
        if candidate_language == "ja" and name_conflicts:
            lo = bisect_left(conflict_times, (candidate.start,))
            hi = bisect_left(conflict_times, (candidate.end,))
            for stamp in conflict_times[lo:hi]:
                raw, normalized = name_conflicts[stamp]
                if stamp[1] <= candidate.end and normalized in english:
                    semantic_evidence.append({
                        "reason": "asr_context_unverified", "source_span": normalized,
                        "explanation": f"首遍听写为「{raw}」，短别名可能只匹配了姓名尾部，请回听核对。",
                    })
                    break
        window_notes = []
        for start, end in review_windows:
            if start < candidate.end and candidate.start < end:
                meta = asr_confidence[(start, end)]
                note = "本句前可能漏听" if meta["window_review"] == "preceding_gap" else "局部听写分歧或词长异常"
                alternative = meta.get("alternative")
                if isinstance(alternative, str) and alternative.strip():
                    note += "，待核对候选 " + " ".join(alternative.split())[:600]
                if note not in window_notes:
                    window_notes.append(note)
        if window_notes:
            semantic_evidence.append({
                "reason": "asr_context_unverified", "source_span": english,
                "explanation": "请回听原声后确认。" + "。".join(window_notes),
            })
        if context_resolution_unverified(english, text, canonical_context.get(canonical_subs[candidate_index].id), candidate_language):
            reasons.append('context_resolution_unverified')
            score += 4
        for reason in dict.fromkeys(signal['reason'] for signal in semantic_evidence):
            reasons.append(reason)
            score += 4
        if _is_incomplete_fragment(english, text, candidate_language):
            reasons.append("incomplete_fragment")
            score += 7
        if asr_confidence:
            conf_meta = asr_confidence.get((candidate.start, candidate.end))
            if conf_meta is None and translated is not None:
                conf_meta = asr_confidence.get(translated.id)
            if is_low_confidence_asr(conf_meta):
                reasons.append("asr_low_confidence")
                score += 6

        if reasons:
            reason_set = set(reasons)
            review_required = bool(
                reason_set.intersection(
                    AUTOMATIC_REVIEW_REASONS | MANUAL_REVIEW_REASONS
                ) or _requires_condition_review(candidate_language, english, reason_set)
            )
            severity = (
                "high" if review_required and score >= 6
                else "medium" if review_required
                else "advisory"
            )
            needs_audio = bool(
                boundary_repeat
                or "asr_low_confidence" in reason_set
                or "asr_context_unverified" in reason_set
                or "text_conflict" in source_flags
                or ("empty_translation" in reasons and source_flags)
                or (
                    "incomplete_fragment" in reasons
                    and (
                        ("whisper_missing" in source_flags
                         or "secondary_missing" in source_flags)
                        or "text_conflict" in source_flags
                    )
                )
            )
            before = ""
            after = ""
            if candidate_index:
                before = preferred_source_text(candidate_list[candidate_index - 1])
            if candidate_index + 1 < len(candidate_list):
                after = preferred_source_text(candidate_list[candidate_index + 1])
            items.append(RiskItem(
                key=candidate.key, subtitle_id=translated.id if translated else 0,
                start=candidate.start, end=candidate.end, score=score,
                reasons=sorted(set(reasons)), english=english,
                capcut_en=capcut_en, whisper_en=whisper_en,
                translated=text, severity=severity,
                source_language=candidate_language, source_text=english,
                primary_evidence=capcut_en, secondary_evidence=whisper_en,
                review_required=review_required,
                term_hints={**term_hints, **person_hints},
                context_before=before,
                context_after=after,
                needs_audio_evidence=needs_audio,
                contextual_entities=contextual_entities,
                semantic_evidence=semantic_evidence,
                context_evidence=canonical_context.get(canonical_subs[candidate_index].id),
            ))

    return sorted(items, key=lambda item: (-item.score, item.start, item.key))


# ---- O-1 triage: derive auto-resolved entries out of the human queue --------
#
# This only labels entries.  ``review_required`` is never rewritten, so the
# generated/round2/review stores stay byte-identical and ``_delivery_status``
# keeps returning ``review_required``.  Production still needs an explicit
# human sign-off.

# Advisory-only signals never describe a translation defect on their own.
# credit_line / noise_command 必须列在这里：否则 triage_risk_item 会把它们
# 当成 extra 信号，让本来可以 advisory_only 自动分流的条目卡在人工队列。
TRIAGE_ADVISORY_REASONS = frozenset({
    "reading_speed", "condition_marker_missing",
    "credit_line", "noise_command",
})
# Two transcripts disagree.  For English we trust the CapCut reference that
# the pipeline already translated from.
TRIAGE_CONFLICT_REASONS = frozenset({"text_conflict", "source_unresolved"})
TRIAGE_UNKNOWN_ENTITY = "unknown_entity"
# O-1 激进分流（scope=names）：round2 高置信 keep 时，这些"实体/人名"类原因
# 可被信任放行。hallucinated_entity 与内容类不在其中——它们只在 scope=all 时
# 才随 keep&hi 一并放行（用户已知错误风险，靠 5% 抽检兜底）。
TRIAGE_TRUST_NAME_REASONS = frozenset({
    "unknown_entity", "person_name_present",
    "contextual_entity_preserved", "contextual_entity_unverified",
})
TRIAGE_REQUIRED_HUMAN_REASONS = frozenset({
    "context_resolution_unverified",
    "term_variant_unverified", "kinship_gender_unverified",
    "gacha_attempt_ambiguous", "imperative_mood_changed",
    "possessive_relation_unverified",
    "subject_object_unverified", "kinship_specificity_unverified",
    "action_direction_unverified",
    "spatial_relation_unverified", "unsupported_detail_unverified", "unfinished_clause_unverified",
    "exclusive_scope_added", "ungrounded_title_added", "question_mood_dropped",
    "epistemic_hedge_dropped", "ungrounded_character_added",
    "asr_low_confidence", "asr_context_unverified",
})

TRIAGE_SPOT_CHECK_SEED = "subtitle-pipeline-o1-triage-v1"
TRIAGE_SPOT_CHECK_PERCENT = 5

_EXTERNAL_ENTITIES_CACHE: Dict[str, tuple] = {}


def load_external_entities(path: str | None = None) -> dict:
    """Load the O-1 triage whitelist (external entities + mis-flagged words).

    Kept separate from ``data/glossary.db`` on purpose: the glossary holds
    task terminology and must stay untouched, while this file only decides
    whether a risk entry can leave the human queue.
    """
    if path is None:
        path = Config.EXTERNAL_ENTITIES_FILE
    try:
        stamp = os.path.getmtime(path)
    except OSError:
        return {"entities": frozenset(), "false_positive_words": frozenset()}
    cached = _EXTERNAL_ENTITIES_CACHE.get(path)
    if cached and cached[0] == stamp:
        return cached[1]
    try:
        with open(path, encoding="utf-8") as stream:
            raw = json.load(stream)
    except (OSError, ValueError):
        return {"entities": frozenset(), "false_positive_words": frozenset()}
    entities = frozenset(
        _normalize_surface(entry)
        for entry in (raw.get("entities") or [])
        if _normalize_surface(entry)
    )
    words = frozenset(
        _normalize_surface(entry)
        for entry in (raw.get("false_positive_words") or [])
        if _normalize_surface(entry)
    )
    payload = {"entities": entities, "false_positive_words": words}
    _EXTERNAL_ENTITIES_CACHE[path] = (stamp, payload)
    return payload


def _normalize_surface(text: object) -> str:
    """Lower-case and collapse punctuation so ASR variants match one entry."""
    raw = str(text or "").strip().lower()
    if not raw:
        return ""
    return " ".join(re.split(r"[^0-9a-z\u4e00-\u9fff]+", raw)).strip()


def _item_value(item: object, field: str, default: object = "") -> object:
    if isinstance(item, dict):
        value = item.get(field, default)
    else:
        value = getattr(item, field, default)
    return default if value is None else value


def split_risk_reasons(reasons: Sequence[object] | None) -> tuple[set, dict]:
    """Split ``kind``/``kind:payload`` reason strings into kinds and surfaces."""
    kinds: set = set()
    surfaces: dict = {}
    for raw in reasons or ():
        text = str(raw or "").strip()
        if not text:
            continue
        kind, _, payload = text.partition(":")
        kind = kind.strip()
        if not kind:
            continue
        kinds.add(kind)
        if payload:
            found = [p.strip() for p in payload.split(",") if p.strip()]
            if found:
                existing = surfaces.setdefault(kind, [])
                for surface in found:
                    if surface not in existing:
                        existing.append(surface)
    return kinds, surfaces


def is_whitelisted_surface(surface: object, whitelist: dict | None = None) -> bool:
    """True when a flagged surface is a known brand or a mis-flagged word."""
    if whitelist is None:
        whitelist = load_external_entities()
    entities = whitelist.get("entities") or frozenset()
    words = whitelist.get("false_positive_words") or frozenset()
    norm = _normalize_surface(surface)
    if not norm:
        return False
    if norm in words or norm in entities:
        return True
    tokens = norm.split()
    if tokens and all(token in words for token in tokens):
        return True
    # Multi-word brands may appear inside a longer ASR span
    # (``From Bandai Namco Entertainment`` -> ``bandai namco``).
    for entity in entities:
        if " " in entity and re.search(
            r"(?<![0-9a-z])" + re.escape(entity) + r"(?![0-9a-z])", norm,
        ):
            return True
    return False


def is_spot_check(key: object, percent: int = TRIAGE_SPOT_CHECK_PERCENT) -> bool:
    """Deterministic sampling: the same key always yields the same verdict."""
    if percent <= 0:
        return False
    digest = hashlib.sha256(
        f"{TRIAGE_SPOT_CHECK_SEED}:{key}".encode("utf-8")
    ).hexdigest()
    return int(digest[:8], 16) % 100 < percent


def triage_risk_item(item: object, whitelist: dict | None = None) -> tuple[bool, str]:
    """Decide whether a generated risk entry may leave the human queue.

    Returns ``(auto_resolvable, reason)``.  Only signals that are fully
    explained by a whitelist / a resolved source conflict / an advisory-only
    hint are auto-resolved; anything carrying a content-level signal stays.
    """
    if whitelist is None:
        whitelist = load_external_entities()
    if not bool(_item_value(item, "review_required", False)):
        return False, ""
    kinds, surfaces = split_risk_reasons(_item_value(item, "reasons", []) or [])
    if not kinds:
        return False, ""
    # Explicit Korean conditions share the advisory reason code, but a keep
    # cannot verify them, even under the aggressive trust-all option.
    if kinds & TRIAGE_REQUIRED_HUMAN_REASONS or _requires_condition_review(
        _item_value(item, "source_language", ""),
        _item_value(item, "source_text", "") or _item_value(item, "english", "") or "",
        kinds,
    ):
        return False, ""
    extra = kinds - TRIAGE_ADVISORY_REASONS
    if not extra:
        return True, "advisory_only"

    # O-1 激进分流：信任 round2 的高置信 keep（scope 由 Config 控制）。
    # 只影响派生 state，绝不改 review_required；5% 抽检与审计字段照旧生效。
    scope = Config.RISK_TRUST_KEEP_SCOPE
    if scope != "off":
        decision = str(_item_value(item, "round2_decision", "")).strip().lower()
        try:
            confidence = float(_item_value(item, "round2_confidence", 0.0) or 0.0)
        except (TypeError, ValueError):
            confidence = 0.0
        if (
            decision == "keep"
            and confidence >= Config.RISK_TRUST_KEEP_CONFIDENCE
        ):
            if scope == "all":
                return True, "trusted_keep"
            if extra <= TRIAGE_TRUST_NAME_REASONS | TRIAGE_CONFLICT_REASONS:
                return True, "trusted_keep_name"

    hard = extra - TRIAGE_CONFLICT_REASONS - {TRIAGE_UNKNOWN_ENTITY}
    if hard:
        return False, ""

    if extra <= TRIAGE_CONFLICT_REASONS:
        # Strategy 2: both transcripts disagreed, but the translation was
        # already produced from the CapCut reference.
        if str(_item_value(item, "source_language", "")).lower() != "en":
            return False, ""
        primary = str(_item_value(item, "primary_evidence", "")).strip()
        if not primary:
            primary = str(_item_value(item, "capcut_en", "")).strip()
        if not primary:
            return False, ""
        return True, "source_conflict_en"

    if extra == {TRIAGE_UNKNOWN_ENTITY}:
        # Strategy 1: every flagged surface is a known brand or a common word
        # the entity guard should never have flagged.
        flagged = surfaces.get(TRIAGE_UNKNOWN_ENTITY) or []
        if not flagged:
            return False, ""
        if all(is_whitelisted_surface(s, whitelist) for s in flagged):
            return True, "whitelisted_entity"
        return False, ""

    return False, ""
