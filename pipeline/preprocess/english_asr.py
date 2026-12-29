"""Single-source listening hints. Never substitute the suspected reading."""
import re
from bisect import bisect_right

from pipeline.parser.srt_parser import timestamp_to_ms

_BROKEN = re.compile(
    r"\b(?:aren|isn|wasn|weren|wouldn|shouldn|couldn|don|doesn|didn|haven|hasn|hadn|won|can)"
    r"['’](?!t\b)[a-z]{2,}\b", re.I)
_GAME = re.compile(r"\b(?:game|characters?|units?|Rover|trailer|Wuthering Waves|WuWa|resonators?)\b", re.I)
_LAW = re.compile(r"\b(?:court|legal|lawsuit|legislation|lawyers?|policy|criminal|copyright|statute|police)\b", re.I)
_GENERAL = (
    (_BROKEN, "疑似损坏的否定缩写"),
    (re.compile(r"\b(?:I|he|she|it|we|they|you|that|who)['’](?:ll|ve|re|s|d|m)[a-z]{3,}\b", re.I),
     "疑似缩写与后词粘连"),
    (re.compile(r"\b[A-Za-z]+(?:\ufffd|Ã.|â€.)[A-Za-z]+\b|\b[A-Za-z]*[bcdfghjklmnpqrstvwxyz]{9,}[a-z]+\b"),
     "疑似编码损坏或异常词形"),
    (re.compile(r"\b(?:to|of|in|for|at|by) (?:the|a|an) (?:of|to|at|by) (?:an?|the)\b", re.I),
     "疑似介词与冠词连续错位"),
    (re.compile(r"\b(?:he|she|it|we|they|you)(?: [a-z]{3,}s)? (?:am|is|are|was|were) "
                r"(?:get|take|make|go|play|bring|find|give|put|see|do|tell) (?:the|a|an|my|our|your)\b"),
     "疑似助动词与谓语错位"),
)
_CONTEXT = (
    (re.compile(r"\bin terms of law\b", re.I), "游戏语境中的疑似同音词"),
)
_COMPAT = (
    (re.compile(r"\b(?:Postman anthropocene|Rovo|Transcendo|Peace civilization logo)\b", re.I),
     "疑似专名听错"),
    (re.compile(r"\bgot Shona\b", re.I), "疑似词界错误"),
    (re.compile(r"\b(?:going to|gonna) whatever it \w{3,20} is (?:play|do|make) the \w+ again\b", re.I),
     "疑似连续识别错误"),
)


def _name_variants(cues):
    """Compare a singleton to a recurring internal capitalized token in this track."""
    from collections import defaultdict
    seen = defaultdict(list)
    for cue in cues:
        for match in re.finditer(r"(?<=[a-z] )([A-Z][a-z]{5,23})\b", cue.text, re.ASCII):
            seen[match[1]].append(cue)
    # Index the deletion position too so unrelated shifted names do not match.
    variants = defaultdict(set)
    for name, rows in seen.items():
        if len({r.start for r in rows}) < 3:
            continue
        for i in range(3, len(name)):
            variants[(i, name[:i]+name[i+1:])].add(name)
        variants[(-1, name)].add(name)
    for name, rows in seen.items():
        if len(rows) != 1:
            continue
        choices = set()
        for i in range(3, len(name)):
            shorter = name[:i]+name[i+1:]
            choices.update(variants.get((i, shorter), ()))
            choices.update(variants.get((-1, shorter), ()))
        choices = {n for n in choices if not name == n+"s"}
        if len(choices) == 1:
            cue = rows[0]
            yield {"start_ms": timestamp_to_ms(cue.start), "end_ms": timestamp_to_ms(cue.end),
                   "source_span": name, "youtube_text": cue.text, "reason": "asr_context_unverified",
                   "explanation": "与本片多次出现的 " + next(iter(choices)) + " 拼写相近，请回听确认。"}


def english_alerts(cues, *, profile="combined"):
    """Match across adjacent cues, reporting the original pre-normalization span."""
    if profile not in ("generic", "context", "combined"):
        raise ValueError("unknown listening profile")
    rules = _GENERAL
    if profile != "generic":
        rules += _CONTEXT
    if profile == "combined":
        rules += _COMPAT
    chunks, offsets = [], []
    size = 0
    for cue in cues:
        chunk = " ".join(cue.text.split())
        chunks.append(chunk)
        offsets.append(size)
        size += len(chunk) + 1
    text = " ".join(chunks)
    results = []
    last = {}
    for pattern, reason in rules:
        for match in pattern.finditer(text):
            start = bisect_right(offsets, match.start()) - 1
            end = bisect_right(offsets, match.end()-1) - 1
            if any(timestamp_to_ms(cues[i+1].start)-timestamp_to_ms(cues[i].end) > 900
                   for i in range(start, end)):
                continue
            span = match.group()
            nearby = text[max(0, match.start()-110):match.end()+90]
            if span.lower() == "in terms of law" and (not _GAME.search(nearby) or _LAW.search(nearby)):
                continue
            if span.lower() == "got shona" and not re.search(r"\b(?:first|trailer|teaser|game)\b", nearby, re.I):
                continue
            begin = timestamp_to_ms(cues[start].start)
            finish = timestamp_to_ms(cues[end].end)
            previous = last.get(span.casefold())
            if previous and (begin < previous["end_ms"] or
                             (begin == previous["end_ms"] and
                              (finish - begin <= 20 or previous.pop("_bridge", False)))):
                previous["end_ms"] = max(previous["end_ms"], finish)
                previous["_bridge"] = finish - begin <= 20
                continue
            results.append({"start_ms": begin, "end_ms": finish, "source_span": span,
                            "reason": "asr_context_unverified", "explanation": reason + "，请回听原声确认。"})
            results[-1]["youtube_text"] = " ".join(chunks[start:end+1])
            last[span.casefold()] = results[-1]
    marked = {(a["start_ms"], a["source_span"].casefold()) for a in results}
    results.extend(a for a in _name_variants(cues)
                   if (a["start_ms"], a["source_span"].casefold()) not in marked)
    for alert in results:
        alert.pop("_bridge", None)
    return sorted(results, key=lambda a: a["start_ms"])


def bind_alerts(cues, alerts):
    """Bind audio evidence by interval, not ordinal, including segmented runs."""
    ordered = sorted(alerts, key=lambda a: a["start_ms"])
    active, out = [], {}
    pos = 0
    for index, cue in sorted(enumerate(cues), key=lambda pair: pair[1].start):
        start, end = timestamp_to_ms(cue.start), timestamp_to_ms(cue.end)
        while pos < len(ordered) and ordered[pos]["start_ms"] < end:
            active.append(ordered[pos])
            pos += 1
        active = [a for a in active if a["end_ms"] > start]
        if active:
            out[index] = [a for a in active if a["start_ms"] < end]
    return out

