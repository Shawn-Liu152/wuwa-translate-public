"""Bounded per-task hints, distinct from confirmed task evidence."""
import json
import re


def _clean(value, limit):
    if (not isinstance(value, str) or not value.strip() or len(value) > limit
            or any(ord(c) < 32 or 0xd800 <= ord(c) <= 0xdfff for c in value)
            or "【" in value or "】" in value):
        raise ValueError("任务提示须为有长度限制的单行纯文本")
    return value.strip()


def job_options(context=None, terms=None):
    result = {}
    if context not in (None, ""):
        result["video_context"] = _clean(context, 800)
    if terms not in (None, ""):
        if isinstance(terms, str):
            if len(terms) > 24000:
                raise ValueError("任务词表过长")
            try:
                pairs = json.loads(terms, object_pairs_hook=lambda p: tuple(p))
            except (ValueError, RecursionError):
                raise ValueError("任务词表需要 JSON 对象") from None
        else:
            pairs = tuple(terms.items()) if isinstance(terms, dict) else None
        if not isinstance(pairs, tuple) or len(pairs) > 100:
            raise ValueError("任务词表需要不超过 100 对词的 JSON 对象")
        clean, seen = {}, set()
        for key, val in pairs:
            term = _clean(key, 80)
            if term.casefold() in seen:
                raise ValueError("任务词表含重复词")
            seen.add(term.casefold())
            clean[term] = _clean(val, 100)
        if clean:
            result["job_glossary_overrides"] = clean
    return result


def local_term_hints(text, terms):
    return {term: target for term, target in terms.items()
            if (re.search(r"(?<![a-z0-9])" + re.escape(term) + r"(?![a-z0-9])", text, re.I)
                if term.isascii() else term in text)}


_TOKEN = re.compile(r"\b(?:drip marketing|[A-Z][A-Za-z]{2,})\b", re.ASCII)
_TITLE = re.compile(r"[A-Z]{2,}(?: [A-Z]{2,}){1,6}")
_IGNORE = set("""the and are for why this that here how you but not from can have has see
what who yes she now hey just they then well there all your really when like alright yeah
okay right honestly let wait guess wow huh got was one does did would should could look
first finally even maybe pretty think notice also cuz its out about actually after before
don didn isn aren haven won gonna want very still once much where will with into these
those come more last some something now our his her their because too sure said other
every which who been only back music applause laugh laughs laughter basically guys please however obviously through ooh english japanese korean chinese
thank today next any time tell say said ohh god never nope probably again new game""".split())


def grouped_snapshot(items, cues, glossary):
    """Annotate existing cards only. Keep risk identity, scores and decisions intact."""
    known = {term.casefold() for term in glossary}
    groups, by_id = {}, {}
    for cue in cues:
        text = cue.text.strip()
        tokens = [text] if _TITLE.fullmatch(text) else _TOKEN.findall(text)
        for token in tokens:
            key = token.casefold()
            if key in known or key in _IGNORE:
                continue
            group = groups.setdefault(key, {"term": token, "key": key, "count": 0, "subtitle_ids": []})
            group["count"] += 1
            ids = group["subtitle_ids"]
            if not ids or ids[-1] != cue.id:
                ids.append(cue.id)
                by_id.setdefault(cue.id, []).append(group)
    result = []
    for item in items:
        raw = item.to_dict() if not isinstance(item, dict) else dict(item)
        matches = [g for g in by_id.get(raw["subtitle_id"], ()) if g["count"] >= 2]
        if matches:
            # Avoid quadratic JSON growth for long, repetitive commentary.
            raw["unknown_entity_groups"] = [
                group if len(group["subtitle_ids"]) <= 64 else
                {**group, "subtitle_ids": group["subtitle_ids"][:64], "ids_truncated": True}
                for group in matches]
        result.append(raw)
    return result

