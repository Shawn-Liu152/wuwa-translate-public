"""Repartition validated English JSON3 onsets. Never infer or rewrite tokens."""
from __future__ import annotations

import re

NO_BREAK_AFTER = frozenset("""
a an the some any each every another this these those my our your his her its their
i we they he she you it am is are was were be being been do does did have has had can
could would should must shall will may might and or but if because as while although
that when whether then until than of on in to from by with for at into onto about
through under over without between against like gonna wanna very just not no more
""".split())
NO_BREAK_BEFORE = frozenset("me him her them us it too though again".split())
CLAUSE = frozenset("and so but yet because when then while if since which although".split())
_END = re.compile(r"""[.?!]+['"”’)]*$""")
_ABBR = re.compile(r"(?i)^(?:mr|mrs|ms|dr|st|vs|prof|e\.g|i\.e|(?:[a-z]\.)+[a-z])\.$")
_SUFFIX = re.compile(r"(?i)['’](?:s|ve|re|m|d|ll|t)$")
_BRACKET_TAG = re.compile(r"\[[^\]\n]{1,48}\]")


def _atomic_token_size(token: str) -> int:
    """Count lexical units inside one JSON3 word segment.

    Speaker prefixes ('>> Lady') and bracketed tags ('[ __ ]',
    '[groaning and screaming]') occupy one timing onset in fine-grained
    YouTube JSON3 tracks and must not disqualify the track as coarse.
    """
    cleaned = re.sub(r"^\s*>>+\s*", "", token).strip()
    if not cleaned:
        return 1
    cleaned = _BRACKET_TAG.sub(" TAG ", cleaned)
    return len(cleaned.split())


def _terminal(text):
    return bool(_END.search(text) and not _ABBR.match(text))


def safe_cut(left, right):
    if _ABBR.match(left):
        return False
    if _terminal(left):
        return True
    if re.match(r"^[,;:.!?\])’]", right) or left.endswith(("(", "-", "“")):
        return False
    l, r = left.lower().rstrip(",;:"), right.lower().rstrip(".,!?")
    if l in NO_BREAK_AFTER or _SUFFIX.search(l) or r in NO_BREAK_BEFORE:
        return False
    if re.fullmatch(r"v?\d+(?:\.\d+)+", l):
        return False
    return not (left.istitle() and right.istitle() and left[-1].isalpha())


def semantic_units(bindings):
    """Return [] to retain all original rows, including ambiguous or coarse tracks.

    Each legal partition has a cost. Minimize it over the next 32 onsets, with
    a high cost for skipped sentence ends and short orphan tails. A JSON3
    word's end is usually the next *onset*, not measured speech cessation.
    """
    rows = bindings["events"]
    if len(rows) < 3 or any(r.get("timing_conflict") for r in rows):
        return []
    cut_rows = sum(not _terminal(r["text"].split()[-1]) and
                   not r["text"].endswith((",", ":", ";")) for r in rows[:-1])
    if cut_rows < max(2, (len(rows)-1)*0.30):
        return []
    words = [w for row in rows for w in row["words"]]
    n = len(words)
    tokens = [w["text"].strip() for w in words]
    ties = {}
    pos = 0
    for row in rows:
        pos += len(row["words"])
        if row.get("boundary_tie"):
            ties[pos] = row["boundary_tie"]
    # Fine-grained YouTube JSON3 tracks can still contain sparse indivisible
    # multiword segments ('going to', 'of the'), speaker-prefixed tokens
    # ('>> Lady'), and bracketed tags ('[ __ ]', '[groaning and screaming]').
    # Allow bounded sparse multiword segments without enabling coarse tracks.
    sizes = [_atomic_token_size(t) for t in tokens]
    if (not n or min(sizes) < 1 or max(sizes) > 3
            or sum(s > 1 for s in sizes) > n // 10
            or [t for token in tokens for t in token.split()] !=
               [t for row in rows for t in row["text"].split()]
            or any(w["end_ms"] <= w["start_ms"] for w in words)):
        return []
    if n in ties:
        return []
    # Only a preflight-attested adjacent pair may overlap. Its supplied end
    # can reach past another word. Keep all crossed cuts closed until clear.
    ends = [words[0]["end_ms"]]
    for i, (a, b) in enumerate(zip(words, words[1:]), 1):
        if i in ties:
            tie = ties[i]
            if (a["start_ms"] != tie.get("start_ms") or a["end_ms"] != tie.get("end_ms")
                    or b["start_ms"] < a["start_ms"]):
                return []
        elif a["end_ms"] > b["start_ms"]:
            return []
        ends.append(max(ends[-1], b["end_ms"]))
    costs = [float("inf")] * (n+1)
    prior = [-1] * (n+1)
    costs[0] = 0
    # Skipping a genuine gap is discouraged more than a long spoken word.
    missed = [0.0]
    penalty = [0.0]
    speaker_bound = [0] * (n + 1)
    for i in range(1, n):
        a, b = words[i-1], words[i]
        left, right = tokens[i-1], tokens[i]
        gap = b["start_ms"] - a["end_ms"]
        delta = b["start_ms"] - a["start_ms"]
        stop = _terminal(left)
        comma = left.endswith((",", ";", ":"))
        split = (0 if stop else 2 if comma else 5 if right.lower() in CLAUSE else 13)
        if gap >= 750:
            split = 0
        elif gap >= 450 or delta >= 750:
            split = max(0, split-5)
        elif delta >= 450:
            split = max(0, split-1)
        locked = ends[i-1] > b["start_ms"]
        speaker = not locked and right.startswith(">>")
        if speaker:
            split = 0
        speaker_bound[i+1] = i if speaker else speaker_bound[i]
        allowed = not locked and (speaker or safe_cut(left.split()[-1], right.split()[0]))
        penalty.append(split if allowed else float("inf"))
        miss = 40 if gap >= 750 else 9 if stop else 2 if gap >= 450 else 0
        missed.append(missed[-1]+miss)
    penalty.append(0)
    for end in range(1, n+1):
        if penalty[end] == float("inf"):
            continue
        for start in range(max(speaker_bound[end], end-32), end):
            if costs[start] == float("inf"):
                continue
            size = end-start
            duration = ends[end-1]-words[start]["start_ms"]
            tail = (12 if size <= 3 else 0) + (6 if duration < 850 else 0)
            stretch = (max(0,duration-6250)/900)**2 + (max(0,size-17)/3)**2
            crossing = missed[end-1]-missed[start]
            score = costs[start]+2+penalty[end]+tail+stretch+crossing
            if score < costs[end]:
                costs[end], prior[end] = score, start
    if prior[n] == -1:
        return []
    result = []
    while n:
        start = prior[n]
        part = words[start:n]
        result.append({"start_ms":part[0]["start_ms"], "end_ms":ends[n-1],
                       "event_index":part[0]["event_index"], "text":" ".join(tokens[start:n]),
                       "first":[part[0]["event_index"],part[0]["segment_index"]],
                       "last":[part[-1]["event_index"],part[-1]["segment_index"]],
                       "words":part})
        n = start
    return list(reversed(result))

