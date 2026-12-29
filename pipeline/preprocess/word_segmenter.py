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
    if len(rows) < 3 or any(r.get("timing_conflict") or r.get("boundary_tie") for r in rows):
        return []
    cut_rows = sum(not _terminal(r["text"].split()[-1]) and
                   not r["text"].endswith((",", ":", ";")) for r in rows[:-1])
    if cut_rows < max(2, (len(rows)-1)*0.30):
        return []
    words = [w for row in rows for w in row["words"]]
    n = len(words)
    tokens = [w["text"].strip() for w in words]
    if (any(len(t.split()) != 1 for t in tokens)
            or tokens != [t for r in rows for t in r["text"].split()]
            or any(w["end_ms"] <= w["start_ms"] for w in words)
            or any(a["end_ms"] > b["start_ms"] for a, b in zip(words, words[1:]))):
        return []
    costs = [float("inf")] * (n+1)
    prior = [-1] * (n+1)
    costs[0] = 0
    # Skipping a genuine gap is discouraged more than a long spoken word.
    missed = [0.0]
    penalty = [0.0]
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
        penalty.append(split if safe_cut(left, right) else float("inf"))
        miss = 40 if gap >= 750 else 9 if stop else 2 if gap >= 450 else 0
        missed.append(missed[-1]+miss)
    penalty.append(0)
    for end in range(1, n+1):
        if penalty[end] == float("inf"):
            continue
        for start in range(max(0,end-32),end):
            if costs[start] == float("inf"):
                continue
            size = end-start
            duration = words[end-1]["end_ms"]-words[start]["start_ms"]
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
        result.append({"start_ms":part[0]["start_ms"], "end_ms":part[-1]["end_ms"],
                       "event_index":part[0]["event_index"], "text":" ".join(tokens[start:n]),
                       "first":[part[0]["event_index"],part[0]["segment_index"]],
                       "last":[part[-1]["event_index"],part[-1]["segment_index"]],
                       "words":part})
        n = start
    return list(reversed(result))

