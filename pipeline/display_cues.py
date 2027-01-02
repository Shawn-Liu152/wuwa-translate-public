"""Back-project semantic translations onto readable display cue timelines."""
from __future__ import annotations

import math
import re

from pipeline.parser.srt_parser import Subtitle, timestamp_to_ms
from pipeline.postprocess.punctuation import protected_url_spans


_CLAUSE_RE = re.compile(r"[^，。！？；：,.!?;:…]+[，。！？；：,.!?;:…]*")
_VERSION_NUMBER_RE = re.compile(r"(?<!\d)\d+(?:\.(?:\d+|[xX]))+(?![A-Za-z0-9])")
_LATIN_WORD_RE = re.compile(r"[A-Za-z][A-Za-z0-9'_-]*")
# Grammatical connectives containing the single-character boundary hints below.
# This is a bounded boundary guard, not a general Chinese tokenizer/term list.
_CONNECTIVE_RE = re.compile(r"于是|但是|可是|而是|就是|还是|只是|以及|而且|或者|并且|因为|所以")


def _protect_version_number_boundary(text: str, cut: int) -> int:
    """Move a cut inside ``3.1``/``3.x`` or an ASCII Latin word to its boundary."""
    for match in _VERSION_NUMBER_RE.finditer(text):
        if match.start() < cut < match.end():
            return match.end()
    for match in _LATIN_WORD_RE.finditer(text):
        if match.start() < cut < match.end():
            return match.end()
    return cut


def _merge_split_version_numbers(pieces: list[str]) -> list[str]:
    """Repair punctuation-led clause splitting at ``3.|1剧情`` or ``3.|x版本``."""
    merged: list[str] = []
    for piece in pieces:
        if merged and re.search(r"\d+\.$", merged[-1]) and re.match(r"(?:\d|[xX](?![A-Za-z]))", piece):
            merged[-1] += piece
        else:
            merged.append(piece)
    return merged


def _format_timestamp(milliseconds: int) -> str:
    milliseconds = max(0, int(milliseconds))
    hours, remainder = divmod(milliseconds, 3_600_000)
    minutes, remainder = divmod(remainder, 60_000)
    seconds, millis = divmod(remainder, 1_000)
    return f"{hours:02d}:{minutes:02d}:{seconds:02d},{millis:03d}"


def _visible_length(text: str) -> int:
    return len(re.sub(r"\s+", "", text))


def _merge_short_fragments(pieces: list[str], separators: list[str] | None = None) -> list[str]:
    """合并 <4 可见字符的孤儿残片到前一片，避免残句/单字 cue。

    审计实证（KO Job final）：'和负担啊。'、'的人生中，即'、'的她，如今…'
    等孤儿片段来自字符硬切。短残片并入前一片；若首片过短（无前片可并入），
    并入第二片。separators 记录空格文本（韩/英）的切点分隔符，合并时补回
    以免词与词粘连。
    """
    if separators is None:
        separators = [""] * max(0, len(pieces) - 1)
    merged: list[str] = []
    for index, piece in enumerate(pieces):
        if merged and _visible_length(piece) < 4:
            merged[-1] += separators[index - 1] + piece
        else:
            merged.append(piece)
    # 首片过短：并入第二片（无前一片可并入），补回原分隔符
    if len(merged) > 1 and _visible_length(merged[0]) < 4:
        merged[1] = merged[0] + separators[0] + merged[1]
        merged.pop(0)
    return merged


def _find_function_word_boundary(text: str, cut: int, cursor: int) -> int | None:
    """Prefer nearby clause ends, then grammatical hints without splitting connectives."""
    # A real clause boundary is stronger than a nearby single-character hint.
    # Use Chinese clause punctuation only; URL/decimal punctuation is protected
    # separately below and must not attract this Chinese-specific heuristic.
    punctuation = [
        pos for pos in range(max(cursor + 4, cut - 4), min(len(text), cut + 5))
        if text[pos - 1] in "，。！？；：…" and text[pos] not in "，。！？；：…"
    ]
    if punctuation:
        return min(punctuation, key=lambda pos: abs(pos - cut))

    connectives = [(match.start(), match.end()) for match in _CONNECTIVE_RE.finditer(text)]

    def outside_connective(pos: int) -> int:
        for left, right in connectives:
            if left < pos < right:
                return left if left > cursor else right
        return pos

    boundary_words = "的之把在了和与是就都也又但而或及"
    for offset in range(5):
        for sign in (1, -1):
            pos = cut + sign * offset
            if pos <= cursor or pos >= len(text):
                continue
            if text[pos] in boundary_words:
                if text[pos] == "的":
                    # Keep the attributive particle with its modifier, rather
                    # than starting the next cue with an orphan "的".
                    return pos + 1
                if sign == -1 and text[pos] == "之" and pos + 1 <= cut:
                    # 虚词在切点之前：切在虚词后（如"把|斯特赖德"）
                    return pos + 1
                return outside_connective(pos)
    protected = outside_connective(cut)
    return protected if protected != cut else None


def _split_text(text: str, desired: int) -> list[str]:
    if desired <= 1:
        return [text]
    url_spans = protected_url_spans(text)
    clauses: list[str] = []
    for match in _CLAUSE_RE.finditer(text):
        if clauses and any(a < match.start() < b for a, b in url_spans):
            clauses[-1] += match.group()
        else:
            clauses.append(match.group())
    if len(clauses) >= desired:
        groups: list[str] = []
        remaining = clauses[:]
        for position in range(desired):
            groups_left = desired - position
            if groups_left == 1:
                groups.append("".join(remaining))
                break
            target = sum(_visible_length(item) for item in remaining) / groups_left
            current = ""
            while remaining:
                candidate = current + remaining[0]
                if current and _visible_length(candidate) > target * 1.3:
                    break
                current = candidate
                remaining.pop(0)
                if _visible_length(current) >= target * 0.75:
                    break
            groups.append(current)
        return _merge_split_version_numbers(
            _merge_short_fragments([item for item in groups if item])
        )

    # Punctuation is sparse. Split near balanced character targets, moving
    # punctuation to the preceding piece so no cue begins with an orphan mark.
    # When the text uses spaces (English, Korean), prefer the nearest space
    # boundary so words are never cut in the middle.
    pieces = []
    separators: list[str] = []
    cursor = 0
    for position in range(1, desired):
        target = round(len(text) * position / desired)
        cut = max(cursor + 1, min(len(text) - (desired - position), target))
        while cut < len(text) and text[cut] in "，。！？；：,.!?;:…":
            cut += 1
        # 中文无空格无标点：优先在虚词（的/之/把/在/了等）边界切，
        # 避免把音译专名（如"斯特赖德"）切成两半。
        if cut < len(text) and text[cut] not in "，。！？；：,.!?;:…":
            boundary = _find_function_word_boundary(text, cut, cursor)
            if boundary is not None:
                cut = boundary
        if cut < len(text):
            left_space = text.rfind(" ", max(cursor, cut - 10), cut)
            right_space = text.find(" ", cut, min(len(text), cut + 10))
            if left_space != -1 or right_space != -1:
                if left_space == -1:
                    cut = right_space
                elif right_space == -1:
                    cut = left_space
                elif cut - left_space <= right_space - cut:
                    cut = left_space
                else:
                    cut = right_space
        cut = _protect_version_number_boundary(text, cut)
        for left, right in url_spans:
            if left < cut < right:
                cut = right
                while cut < len(text) and text[cut] in "，。！？；：,.!?;:…":
                    cut += 1
                break
        if cut >= len(text):
            pieces.append(text[cursor:])
            cursor = len(text)
            break
        piece = text[cursor:cut]
        if cut < len(text) and text[cut] == " ":
            separators.append(" ")
            cursor = cut + 1
        else:
            separators.append("")
            cursor = cut
        if piece:
            pieces.append(piece)
    tail = text[cursor:]
    if tail:
        pieces.append(tail)
    return _merge_split_version_numbers(_merge_short_fragments(pieces, separators))


def _ease_fast_neighbors(pieces, boundaries, spans):
    """Move a shared boundary only within continuous speech in one source cue."""
    joins = {left["end"] for left, right in zip(spans, spans[1:])
             if left["end"] == right["start"]}
    result = list(boundaries)
    # Keep both pieces comfortably below the existing 14 chars/sec warning.
    needs = [max(300, math.ceil(_visible_length(text) * 1000 / 13) + 2) for text in pieces]
    for i, text in enumerate(pieces):
        current = result[i + 1] - result[i]
        length = _visible_length(text)
        if current < 300 or length < 8 or length * 1000 <= 14 * current:
            continue
        shortfall = needs[i] - current
        if shortfall > 1000:
            continue
        if (i and boundaries[i] in joins
                and result[i] - result[i-1] >= needs[i-1] + shortfall):
            result[i] -= shortfall
        elif (i + 1 < len(pieces) and boundaries[i+1] in joins
              and result[i+2] - result[i+1] >= needs[i+1] + shortfall):
            result[i+1] += shortfall
    return result


def _balance_reading_time(pieces, boundaries):
    """Keep the semantic window and all words; move only synthetic boundaries."""
    lengths = [_visible_length(piece) for piece in pieces]
    durations = [b - a for a, b in zip(boundaries, boundaries[1:])]
    if not lengths or min(lengths) == 0 or min(durations) < 300:
        return boundaries
    if not any(n >= 8 and n * 1000 > 14 * d for n, d in zip(lengths, durations)):
        return boundaries
    total = sum(lengths)
    elapsed = 0
    proposal = [boundaries[0]]
    for length in lengths:
        elapsed += length
        proposal.append(boundaries[0] + round(sum(durations) * elapsed / total))
    spans = [b - a for a, b in zip(proposal, proposal[1:])]
    if min(spans) < 300 or max(spans) > 6000:
        return boundaries
    def violations(times):
        return sum(n >= 8 and n * 1000 > 14 * d for n, d in zip(lengths, times))
    return proposal if violations(spans) < violations(durations) else boundaries


def redistribute_translation(
    subtitle: Subtitle,
    source_spans: list[dict],
    *,
    target_chars: int = 18,
    max_duration_ms: int = 6_000,
) -> list[Subtitle]:
    """Split one semantic translation using its original display boundaries."""
    text = str(subtitle.text or "").strip()
    if not text:
        return []
    start_ms = timestamp_to_ms(subtitle.start)
    end_ms = timestamp_to_ms(subtitle.end)
    duration_ms = max(1, end_ms - start_ms)
    spans = [
        {
            "start": max(start_ms, timestamp_to_ms(str(item["start"]))),
            "end": min(end_ms, timestamp_to_ms(str(item["end"]))),
        }
        for item in source_spans
        if item.get("start") and item.get("end")
    ]
    spans = [item for item in spans if item["end"] > item["start"]]
    text_len = _visible_length(text)
    char_based = math.ceil(text_len / max(target_chars, 1))
    time_based = math.ceil(duration_ms / max(max_duration_ms, 1))
    # Guard: never split text shorter than target_chars regardless of
    # duration — reaction videos have long pauses where the spoken text
    # is very short, and forcing a split produces unreadable fragments
    # like "所以" + "嘛。".
    if text_len < target_chars:
        desired = 1
    else:
        # Cap desired so each piece has at least ~6 visible characters;
        # this prevents 20-char text from being split into 3+ pieces by
        # a long duration alone.
        min_piece = 6
        max_by_length = max(1, text_len // min_piece)
        # m-02: desired 还必须受 source spans 数量约束 —— 每个显示 cue 的
        # 时间边界来自各 span 的 end（+ 最终 end_ms），最多 len(spans)+1 段。
        # 审计实证：33s 超长 cue 只有 1 个 source span 时按 6s 硬切成 5-6 片，
        # 产生 "和负担啊。"、"的人生中，即" 等孤儿残句。
        max_by_spans = max(len(spans), 1) + 1
        desired = max(
            1,
            min(char_based, max_by_spans),
            min(time_based, max_by_length, max_by_spans),
        )
    if desired <= 1:
        return [Subtitle(subtitle.id, subtitle.start, subtitle.end, text)]

    pieces = _split_text(text, desired)
    desired = len(pieces)
    boundaries = [start_ms]
    candidate_boundaries = [item["end"] for item in spans[:-1]]
    for position in range(1, desired):
        target = start_ms + round(duration_ms * position / desired)
        if candidate_boundaries:
            available = [value for value in candidate_boundaries if value > boundaries[-1]]
            boundary = min(available, key=lambda value: abs(value - target)) if available else target
            candidate_boundaries = [value for value in candidate_boundaries if value > boundary]
        else:
            boundary = target
        boundary = max(boundaries[-1] + 1, min(end_ms - (desired - position), boundary))
        boundaries.append(boundary)
    boundaries.append(end_ms)
    if len(spans) <= 1:
        boundaries = _balance_reading_time(pieces, boundaries)
    elif len(spans) == len(pieces):
        boundaries = _ease_fast_neighbors(pieces, boundaries, spans)
    return [
        Subtitle(
            subtitle.id if index == 0 else int(f"{subtitle.id}{index}"),
            _format_timestamp(boundaries[index]),
            _format_timestamp(boundaries[index + 1]),
            piece,
        )
        for index, piece in enumerate(pieces)
    ]


def redistribute_subtitles(
    subtitles: list[Subtitle], mapping: dict[str, list[dict]],
) -> list[Subtitle]:
    output: list[Subtitle] = []
    previous_end_ms: int | None = None
    for subtitle in subtitles:
        pieces = redistribute_translation(
            subtitle, mapping.get(str(subtitle.id), []),
        )
        # A source micro-boundary belongs to this semantic unit. Keep its words
        # in this unit's window instead of attaching them to an unrelated prior
        # line across a pause (a real 10ms boundary shifted 60+ sentence prefixes).
        index = 0
        while len(pieces) > 1 and index < len(pieces):
            piece = pieces[index]
            if timestamp_to_ms(piece.end) - timestamp_to_ms(piece.start) >= 300:
                index += 1
                continue
            if index + 1 < len(pieces):
                following = pieces[index + 1]
                following.text = f"{piece.text} {following.text}".strip()
                following.start = piece.start
                pieces.pop(index)
            else:
                previous = pieces[index - 1]
                previous.text = f"{previous.text} {piece.text}".strip()
                previous.end = piece.end
                pieces.pop(index)
                index -= 1
        for piece in pieces:
            # 双源证据边界交叉（YouTube 与 Whisper 同段落不同边界）时，
            # 回填的显示 cue 会互相重叠/包含。全局 clamp：后一条显示 cue
            # 不得早于前一条结束（+1ms 保证严格递增）。
            start_ms = timestamp_to_ms(piece.start)
            if previous_end_ms is not None:
                start_ms = max(start_ms, previous_end_ms + 1)
            end_ms = max(start_ms + 1, timestamp_to_ms(piece.end))
            if start_ms != timestamp_to_ms(piece.start):
                piece.start = _format_timestamp(start_ms)
            if end_ms != timestamp_to_ms(piece.end):
                piece.end = _format_timestamp(end_ms)
            # 1ms 废 cue 兜底：clamp 后不足 300ms 的片段并入前一条显示 cue，
            # 避免瞬间闪烁不可读（部分重叠的双源候选被 clamp 截断时发生）。
            if end_ms - start_ms < 300 and output and piece.text.strip():
                previous = output[-1]
                previous.text = (previous.text + " " + piece.text).strip()
                # m-03: 并入后必须把前一条的 end 延至被并入片段的实际结束
                # 时间，否则时间轴出现缝隙/错位（审计实证：<300ms 短片段
                # 拼入前行时不延时 → display-map 段数与 final 段数不一致）。
                previous.end = _format_timestamp(end_ms)
                previous_end_ms = end_ms
                continue
            output.append(piece)
            previous_end_ms = max(previous_end_ms or 0, end_ms)
    for index, subtitle in enumerate(output, start=1):
        subtitle.id = index
    return output


def enforce_reading_rhythm(
    subtitles: list[Subtitle],
    *,
    target_chars: int = 18,
    max_duration_ms: int = 6_000,
) -> list[Subtitle]:
    """Deterministically split only cues that are both long and text-dense.

    A short reaction held over a long pause is intentionally left alone.  The
    pass activates only when a cue exceeds the duration limit *and* contains
    enough text for at least two useful pieces.  This keeps text and the outer
    time window unchanged, and makes a second pass a no-op.
    """
    output: list[Subtitle] = []
    minimum_piece_chars = 6
    for cue in subtitles:
        text = str(cue.text or "").strip()
        start_ms = timestamp_to_ms(cue.start)
        end_ms = timestamp_to_ms(cue.end)
        duration_ms = max(1, end_ms - start_ms)
        visible = _visible_length(text)
        if (
            duration_ms <= max_duration_ms
            or visible < max(target_chars * 2, minimum_piece_chars * 2)
        ):
            output.append(Subtitle(cue.id, cue.start, cue.end, text))
            continue

        desired = max(
            math.ceil(duration_ms / max(max_duration_ms, 1)),
            math.ceil(visible / max(target_chars, 1)),
        )
        desired = min(desired, max(2, visible // minimum_piece_chars))
        pieces = _split_text(text, desired)
        if len(pieces) <= 1:
            output.append(Subtitle(cue.id, cue.start, cue.end, text))
            continue

        boundaries = [
            start_ms + round(duration_ms * index / len(pieces))
            for index in range(len(pieces) + 1)
        ]
        boundaries[0] = start_ms
        boundaries[-1] = end_ms
        boundaries = _balance_reading_time(pieces, boundaries)
        output.extend(
            Subtitle(
                cue.id,
                _format_timestamp(boundaries[index]),
                _format_timestamp(boundaries[index + 1]),
                piece,
            )
            for index, piece in enumerate(pieces)
        )

    for index, cue in enumerate(output, start=1):
        cue.id = index
    return output


def enforce_minimum_duration(
    subtitles: list[Subtitle],
    *,
    min_ms: int = 300,
    max_extension_ms: int = 1_000,
) -> list[Subtitle]:
    """Post-pass guaranteeing every display cue is at least ``min_ms`` long.

    ``redistribute_subtitles`` 的 <300ms 兜底把短片段并入**前一条**，但首条
    display cue 没有前一条可并，会漏出 10ms 闪帧 cue（2026-09-06 真实任务
    实测：'00:00:03,550 --> 00:00:03,560'）。本后处理补上这个洞：

    - 有右邻且空隙足够 → 顺延 end 到 ``min(start+max_extension_ms,
      next_start-1)``，数学上不产生任何新重叠（validator 的 >250ms 重叠
      是 error 红线）；
    - 相邻无空隙 → 文本空格并入下一条后删除本条，下一条时间窗保持不动；
    - 末条无右邻 → 直接顺延到最小可读时长。

    处理后无 <min_ms 残留，因此幂等：审校页每次保存都会重写 reviewed SRT
    并重跑本函数，二次执行必须零改动。调用点：``long_video._publish_final``
    与 ``jobs.JobManager._write_reviewed_srt`` 两条发布管线。
    """
    result: list[Subtitle] = list(subtitles)
    index = 0
    while index < len(result):
        cue = result[index]
        start_ms = timestamp_to_ms(cue.start)
        end_ms = timestamp_to_ms(cue.end)
        if end_ms - start_ms >= min_ms:
            index += 1
            continue
        if index + 1 >= len(result):
            cue.end = _format_timestamp(max(end_ms, start_ms + min_ms))
            index += 1
            continue
        next_start_ms = timestamp_to_ms(result[index + 1].start)
        target_end = min(start_ms + max_extension_ms, next_start_ms - 1)
        if target_end - start_ms >= min_ms and target_end > end_ms:
            cue.end = _format_timestamp(target_end)
            index += 1
            continue
        # 空隙不足以达到 min_ms：文本前向并入下一条并删除本条。
        # 不改下一条的 start/end，避免与上一条产生新重叠。
        result[index + 1].text = f"{cue.text} {result[index + 1].text}".strip()
        result.pop(index)
        # 不前进 index：归并后的下一条自身可能仍 <min_ms，需要继续处理。
    for position, cue in enumerate(result, start=1):
        cue.id = position
    return result


def render_final_subtitles(
    subtitles: list[Subtitle], mapping: dict[str, list[dict]] | None = None,
    *, media_end_ms: int | None = None, layout: str = "legacy",
    protected_terms: tuple[str, ...] = (), diagnostics: list[dict] | None = None,
) -> list[Subtitle]:
    """Use the established first-publication display rules for every revision.

    Callers retain their validation and transactional publication. Semantic
    source files and edit records remain separate from these derived cues.
    """
    from pipeline.preprocess.dedupe import clean_export_subtitles
    from pipeline.media_timeline import constrain_media_end
    from pipeline.postprocess.punctuation import normalize_punctuation, strip_display_full_stops

    subtitles = clean_export_subtitles(subtitles)
    subtitles = constrain_media_end(subtitles, media_end_ms)
    for subtitle in subtitles:
        subtitle.text = normalize_punctuation(subtitle.text)
    if mapping is not None:
        subtitles = redistribute_subtitles(subtitles, mapping)
        # Splitting can move an internal sentence stop to the end of a cue.
        for subtitle in subtitles:
            subtitle.text = strip_display_full_stops(subtitle.text)
    subtitles = enforce_reading_rhythm(subtitles)
    subtitles = enforce_minimum_duration(subtitles)
    subtitles = constrain_media_end(subtitles, media_end_ms)
    if layout == "legacy":
        return subtitles
    if layout != "balanced-v1":
        raise ValueError("unsupported display layout")
    result, findings = balance_display_layout(subtitles, protected_terms=protected_terms)
    if diagnostics is not None:
        diagnostics.extend(findings)
    return result

# q73 experiment: strictly visual, opt-in. Never redistribute or trim text here.
_BALANCED_BOUNDARY = re.compile(
    r"(?:于是|但是|可是|而是|就是|还是|只是|以及|而且|或者|并且|因为|所以|"
    r"如果|虽然|即使|然后|不过|因此|直到|也就是|看来|一个|一种|有些|"
    r"不仅|甚至|又说|我们|你们|他们|她们|一起|之后|之前|那种|这种|"
    r"可以|可能|需要|已经|会有|将会|就会|必须|为了|发生|有关|"
    r"将|把|被|与|和|在|让|从|向|给|对|却|也|都|就|还|才|为|而)"
)
_UNBREAKABLE = re.compile(
    r"(?:[a-zA-Z0-9_]+(?:[.:\-+/@#%][a-zA-Z0-9_]+)*[%％]?"
    r"|\d+(?:[.年月日:，,/：\-]\d+)*[年个月日号秒分时万亿倍元％%]?"
    r"|—{2,}|…{2,}|[《“「【（][^》”」】）]*[》”」】）])"
)
_CLOSING = "，。！？；：、,.!?;:…）》」”】’％%—"
_OPENING = "（《「“【‘"


def _balanced_break(text: str, protected_terms: tuple[str, ...]) -> str:
    """Insert at most one LF at a defensible boundary, otherwise keep the warning."""
    total = _visible_length(text)
    if not 22 < total <= 44 or len(text.splitlines()) != 1 or len(text) > 256:
        return text
    # Existing line breaks/markup are not layout hints we can safely reinterpret.
    if any(mark in text for mark in ("\r", "\n", "\\", "{", "}", "<", ">", "\u200d")):
        return text
    import unicodedata
    spans = protected_url_spans(text)
    # Match each family separately so nested quotation spans stay protected.
    for opening, closing in (("‘", "’"), ('"', '"'), ("“", "”"), ("「", "」"), ("『", "』"), ("《", "》")):
        spans.extend(m.span() for m in re.finditer(opening + "[^" + closing + "]+" + closing, text))
    for regex in (_UNBREAKABLE, _CONNECTIVE_RE, _VERSION_NUMBER_RE):
        spans.extend(m.span() for m in regex.finditer(text))
    spans.extend(m.span() for m in re.finditer(r"\d+(?:[.年月日:，,/：\-]\d+)*[年个月日号秒分时万亿倍元％%]?", text))
    for term in protected_terms:
        if term and term in text:
            spans.extend((m.start(), m.start() + len(term))
                         for m in re.finditer("(?=" + re.escape(term) + ")", text))
    choices = []
    for cut in range(1, len(text)):
        left, right = text[:cut], text[cut:]
        width = _visible_length(left)
        if not (6 <= width <= 22 and 6 <= total - width <= 22):
            continue
        if any(a < cut < b for a, b in spans):
            continue
        # Never replace a space with LF, trim it, or leave a space next to LF.
        # Prefer another semantic boundary or retain the unresolved-width flag.
        before, after = left[-1], right[0]
        if (before.isspace() or after.isspace()
                or before in _OPENING or after in _CLOSING
                or unicodedata.category(after).startswith("M")):
            continue
        if before in "，。！？；：、,.!?;:…":
            penalty = 0
        elif _BALANCED_BOUNDARY.match(right):
            penalty = 6
        elif before in "的了过着":
            penalty = 10
        else:
            continue
        choices.append((abs(total - 2 * width) + penalty, cut))
    if not choices:
        return text
    _, cut = min(choices)
    return text[:cut] + "\n" + text[cut:]


def balance_display_layout(
    cues: list[Subtitle], *, protected_terms: tuple[str, ...] = (),
) -> tuple[list[Subtitle], list[dict]]:
    """Preserve exact q72.1 content/timing. Diagnostics never clear validation."""
    output, diagnostics = [], []
    for cue in cues:
        text = _balanced_break(cue.text, protected_terms)
        output.append(Subtitle(cue.id, cue.start, cue.end, text))
        chars = _visible_length(text)
        duration = timestamp_to_ms(cue.end) - timestamp_to_ms(cue.start)
        widths = [_visible_length(line) for line in text.splitlines()]
        flags = []
        if duration > 0 and chars >= 8 and chars * 1000 > 14 * duration:
            flags.append("fast_reading")
        if max(widths, default=0) > 22:
            flags.append("unresolved_width")
        if duration > 7000:
            flags.append("long_hold")
        if flags:
            diagnostics.append({
                "version": "balanced-v1", "cue_id": cue.id,
                "start": cue.start, "end": cue.end,
                "visible_chars": chars, "line_widths": widths,
                "duration_ms": duration,
                "cps": round(chars * 1000 / duration, 3) if duration > 0 else None,
                "extra_ms_for_14_cps": max(0, math.ceil(chars * 1000 / 14) - duration),
                "flags": flags, "action": "review_without_borrowing_time",
            })
    return output, diagnostics
