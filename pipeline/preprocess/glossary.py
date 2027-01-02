"""
Glossary Extractor

从字幕文本中识别游戏专有术语，查询 SQLite 术语库获取中文翻译。

职责：
- 连接并查询 data/glossary.db（SQLite）
- 从字幕 batch 中提取所有出现的术语
- 返回 {english_term: chinese_translation} 映射表
- 支持多游戏术语共存（通过 game 字段区分）
"""
import os
import json
import re
import shutil
import sqlite3
import unicodedata
from contextlib import contextmanager
from difflib import SequenceMatcher
from functools import lru_cache
from pathlib import Path
from typing import Dict, Iterator, List, Optional, Set, Tuple

from pipeline.languages import normalize_language_pair


_KO_TERM_TAIL_RE = re.compile(
    r"^(?:(?:들|님|씨|군|양)?"
    r"(?:이야말로|야말로|이었습니다|였습니다|이었어|였어|이라고|라고|이라는|라는|"
    r"입니다|입니까|이에요|예요|에게서|한테서|에서는|에서도|으로는|으로도|"
    r"에서|에게|한테|께서|으로|이랑|하고|까지|부터|마저|조차|밖에|처럼|같이|보다|마다|대로|"
    r"이라도|라도|이나마|나마|이든|든|이나|나|이야|이다|이라|이고|이며|이면|인데|이죠|인가|인지|이었|"
    r"은|는|이|가|을|를|의|에|께|로|와|과|랑|도|만|야|아|여|다|라|고|며|면|죠|였|인|긴|건|걸|게)"
    r"(?:도|만|는|은|까지|부터|요)?)*$"
)


def korean_term_matches(text: str, term: str) -> bool:
    """Match a Korean term with Hangul left boundary and particle-aware right boundary.

    Prevents short names like ``루시`` (露西) from hijacking longer distinct
    names such as ``루시엘`` (Lucielle) or ``루시안``, while still matching
    normal postpositional inflections (``루시는``, ``스카가``, ``방랑자긴``).
    """
    normalised_term = unicodedata.normalize("NFKC", (term or "").strip())
    normalised_text = unicodedata.normalize("NFKC", text or "")
    if not normalised_term or not normalised_text:
        return False
    pattern = re.compile(rf"(?<![\uac00-\ud7af]){re.escape(normalised_term)}")
    for match in pattern.finditer(normalised_text):
        tail_match = re.match(r"[\uac00-\ud7af]*", normalised_text[match.end():])
        tail = tail_match.group(0) if tail_match else ""
        if not tail or _KO_TERM_TAIL_RE.fullmatch(tail):
            return True
    return False


@lru_cache(maxsize=1024)
def _english_term_pattern(source: str) -> re.Pattern:
    """Bound compiled spelling rules; target translations remain uncached."""
    escaped_term = re.escape(source).replace(r"\ ", r"\s+")
    return re.compile(rf"(?<![A-Za-z0-9]){escaped_term}(?![A-Za-z0-9])", re.IGNORECASE)


_FUZZY_NAME_CATEGORIES = {
    "character", "story_character", "character_alias",
}
_FUZZY_NAME_STOPWORDS = {
    "about", "after", "again", "almost", "because", "before", "being",
    "better", "coming", "could", "every", "first", "going", "great",
    "brand", "cover", "drifter", "flora", "hello", "marina", "maybe",
    "mortify", "morty", "never", "other", "pebble", "people", "really",
    "right", "sweetsweet",
    "should", "still", "their", "there", "these", "thing", "think",
    "those", "through", "today", "wanderer", "where", "which", "would",
}


def _normalise_name(value: str) -> str:
    return "".join(re.findall(r"[a-z0-9]+", value.casefold()))


def _name_mask(normalised: str) -> int:
    # Only ASCII letters/digits reach this point. Each insertion/substitution
    # can introduce at most one new distinct symbol. A transposition adds none.
    mask = 0
    for ch in normalised:
        mask |= 1 << ord(ch)
    return mask


def _edit_distance(left: str, right: str) -> int:
    """Damerau-Levenshtein distance, including adjacent ASR transpositions."""
    if left == right:
        return 0
    if not left:
        return len(right)
    matrix = [
        [0] * (len(right) + 1)
        for _ in range(len(left) + 1)
    ]
    for index in range(len(left) + 1):
        matrix[index][0] = index
    for index in range(len(right) + 1):
        matrix[0][index] = index
    for left_index in range(1, len(left) + 1):
        for right_index in range(1, len(right) + 1):
            substitution = (
                left[left_index - 1] != right[right_index - 1]
            )
            matrix[left_index][right_index] = min(
                matrix[left_index - 1][right_index] + 1,
                matrix[left_index][right_index - 1] + 1,
                matrix[left_index - 1][right_index - 1] + substitution,
            )
            if (
                left_index > 1
                and right_index > 1
                and left[left_index - 1] == right[right_index - 2]
                and left[left_index - 2] == right[right_index - 1]
            ):
                matrix[left_index][right_index] = min(
                    matrix[left_index][right_index],
                    matrix[left_index - 2][right_index - 2] + 1,
                )
    return matrix[-1][-1]


class GlossaryDB:
    """
    SQLite 术语数据库查询器。

    使用方式：
        db = GlossaryDB("data/glossary.db")
        result = db.extract(["Changli", "Echo", "Scar"], game="wuwa")
        # → {"Changli": "长离", "Echo": "声骸", "Scar": "伤痕"}
    """

    def __init__(self, db_path: str, *, read_only: bool = False):
        """
        Args:
            db_path: glossary.db 文件路径
            read_only: 只读加载，禁止新建、迁移与写入。
        """
        self._db_path = db_path
        self._read_only = read_only
        if read_only:
            self._invalidate_cache()
            return
        # A pre-language database is user data.  Keep a one-time, adjacent
        # backup before adding columns so migration is recoverable even if a
        # later application version cannot read the new schema.
        if os.path.exists(db_path):
            with sqlite3.connect(db_path) as probe:
                existing_columns = {
                    row[1] for row in probe.execute(
                        "PRAGMA table_info(glossary)"
                    ).fetchall()
                }
                schema_row = probe.execute(
                    "SELECT sql FROM sqlite_master WHERE type='table' AND name='glossary'"
                ).fetchone()
                schema_sql = str(schema_row[0] if schema_row else "").upper()
            language_columns = {
                "source_language", "source_term", "target_language",
                "target_term",
            }
            backup_path = db_path + ".pre-language-migration.bak"
            legacy_primary_key = "PRIMARY KEY (ENGLISH, GAME)" in schema_sql
            if existing_columns and (
                not language_columns.issubset(existing_columns)
                or legacy_primary_key
            ):
                if not os.path.exists(backup_path):
                    shutil.copy2(db_path, backup_path)
        # 打开时确保表存在
        with self._connect() as conn:
            conn.execute('''
                CREATE TABLE IF NOT EXISTS glossary (
                    english TEXT NOT NULL,
                    chinese TEXT NOT NULL,
                    game TEXT NOT NULL DEFAULT 'wuwa',
                    category TEXT DEFAULT '',
                    source_language TEXT NOT NULL DEFAULT 'en',
                    source_term TEXT NOT NULL DEFAULT '',
                    target_language TEXT NOT NULL DEFAULT 'zh-CN',
                    target_term TEXT NOT NULL DEFAULT '',
                    PRIMARY KEY (source_language, source_term, target_language, game)
                )
            ''')
            conn.execute(
                'CREATE INDEX IF NOT EXISTS idx_game ON glossary(game)'
            )
            conn.execute(
                'CREATE INDEX IF NOT EXISTS idx_category ON glossary(category)'
            )
            columns = {
                row["name"] for row in conn.execute(
                    "PRAGMA table_info(glossary)"
                ).fetchall()
            }
            for name in (
                "source_language", "source_term", "target_language",
                "target_term",
            ):
                if name not in columns:
                    conn.execute(f"ALTER TABLE glossary ADD COLUMN {name} TEXT")
            # 幂等回填：仅当存在 NULL 时才执行 UPDATE。
            # 无条件 UPDATE+commit 会在每次打开时重写数据库页面，
            # 即使逻辑内容不变也会改变文件字节哈希（2026-09-03 实证）。
            needs_backfill = conn.execute(
                "SELECT EXISTS(SELECT 1 FROM glossary WHERE "
                "source_language IS NULL OR source_term IS NULL "
                "OR target_language IS NULL OR target_term IS NULL)"
            ).fetchone()[0]
            if needs_backfill:
                conn.execute(
                    "UPDATE glossary SET source_language=COALESCE(source_language, 'en'), "
                    "source_term=COALESCE(source_term, english), "
                    "target_language=COALESCE(target_language, 'zh-CN'), "
                    "target_term=COALESCE(target_term, chinese)"
                )
            conn.execute(
                "CREATE UNIQUE INDEX IF NOT EXISTS idx_glossary_language_term "
                "ON glossary(source_language, source_term, target_language, game)"
            )
            schema_row = conn.execute(
                "SELECT sql FROM sqlite_master WHERE type='table' AND name='glossary'"
            ).fetchone()
            schema_sql = str(schema_row["sql"] if schema_row else "").upper()
            if "PRIMARY KEY (ENGLISH, GAME)" in schema_sql:
                # The legacy primary key cannot represent an English acronym
                # and the same Japanese source spelling at once.  Rebuild in
                # place after the on-disk backup above, preserving every row.
                conn.execute('''
                    CREATE TABLE glossary_language_v2 (
                        english TEXT NOT NULL,
                        chinese TEXT NOT NULL,
                        game TEXT NOT NULL DEFAULT 'wuwa',
                        category TEXT DEFAULT '',
                        source_language TEXT NOT NULL,
                        source_term TEXT NOT NULL,
                        target_language TEXT NOT NULL,
                        target_term TEXT NOT NULL,
                        PRIMARY KEY (source_language, source_term, target_language, game)
                    )
                ''')
                conn.execute('''
                    INSERT INTO glossary_language_v2
                    (english, chinese, game, category, source_language, source_term, target_language, target_term)
                    SELECT english, chinese, game, category, source_language, source_term, target_language, target_term
                    FROM glossary
                ''')
                conn.execute("DROP TABLE glossary")
                conn.execute("ALTER TABLE glossary_language_v2 RENAME TO glossary")
                conn.execute("CREATE INDEX IF NOT EXISTS idx_game ON glossary(game)")
                conn.execute("CREATE INDEX IF NOT EXISTS idx_category ON glossary(category)")
                conn.execute(
                    "CREATE UNIQUE INDEX IF NOT EXISTS idx_glossary_language_term "
                    "ON glossary(source_language, source_term, target_language, game)"
                )
            conn.commit()
        self._all_terms: Optional[Dict[str, str]] = None
        self._all_terms_game: Optional[str] = None
        self._all_terms_language: Optional[str] = None
        self._character_terms: Optional[List[Tuple[str, str]]] = None
        self._character_terms_game: Optional[str] = None

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        """创建数据库连接"""
        if self._read_only:
            uri = Path(self._db_path).resolve().as_uri() + "?mode=ro"
            conn = sqlite3.connect(uri, uri=True)
        else:
            conn = sqlite3.connect(self._db_path)
        conn.row_factory = sqlite3.Row
        try:
            yield conn
        finally:
            conn.close()

    def _read_only_supplements(self, game: str, language: str) -> Dict[str, str]:
        """Load optional read-only term supplements without touching glossary.db."""
        sup_path = os.path.join(os.path.dirname(self._db_path), "term_supplements.json")
        if not os.path.isfile(sup_path):
            return {}
        try:
            with open(sup_path, encoding="utf-8-sig") as stream:
                payload = json.load(stream)
        except (OSError, ValueError, json.JSONDecodeError):
            return {}
        game_map = payload.get(game)
        if not isinstance(game_map, dict):
            return {}
        lang_map = game_map.get(language)
        if not isinstance(lang_map, dict):
            return {}
        return {
            unicodedata.normalize("NFKC", str(k).strip()): str(v).strip()
            for k, v in lang_map.items()
            if str(k).strip() and str(v).strip()
        }

    def arbitration_terms(self, game: str, language: str) -> Dict[str, str]:
        """Read the task glossary and overlay the JA/KO seeds without writing."""
        rows = self.list_all(game=game, source_language=language) if os.path.isfile(self._db_path) else []
        terms = {row["source_term"]: row["target_term"] for row in rows}
        for source, target in self._read_only_supplements(game, language).items():
            terms.setdefault(source, target)
        if language in {"ja", "ko"}:
            for source, target, seed_game, _, lang, *_ in _shipped_rows(os.path.dirname(self._db_path)):
                if game == seed_game and language == lang:
                    terms.setdefault(source, target)
        self._all_terms = terms
        self._all_terms_game = game
        self._all_terms_language = language
        return terms

    # ---- 写入 ----

    def insert(self, english: str, chinese: str,
               game: str = "wuwa", category: str = "",
               source_language: str = "en", target_language: str = "zh-CN") -> None:
        """
        插入或更新一条术语。

        Args:
            english: 英文术语
            chinese: 中文翻译
            game: 所属游戏
            category: 分类 (character/system/currency/enemy/lore/location)
        """
        pair = normalize_language_pair({
            "source_language": source_language,
            "target_language": target_language,
        })
        source = unicodedata.normalize("NFKC", english.strip())
        target = chinese.strip()
        with self._connect() as conn:
            conn.execute(
                'INSERT OR REPLACE INTO glossary '
                '(english, chinese, game, category, source_language, source_term, target_language, target_term) '
                'VALUES (?, ?, ?, ?, ?, ?, ?, ?)',
                (source, target, game.strip(), category.strip(),
                 pair["source_language"], source, pair["target_language"], target)
            )
            conn.commit()
        self._invalidate_cache()

    def insert_batch(self, terms: List[Tuple[str, str]],
                     game: str = "wuwa", category: str = "",
                     source_language: str = "en", target_language: str = "zh-CN") -> int:
        """
        批量插入术语。

        Args:
            terms: [(english, chinese), ...] 列表
            game: 所属游戏
            category: 分类

        Returns:
            插入的条数
        """
        pair = normalize_language_pair({
            "source_language": source_language,
            "target_language": target_language,
        })
        with self._connect() as conn:
            count = conn.executemany(
                'INSERT OR REPLACE INTO glossary '
                '(english, chinese, game, category, source_language, source_term, target_language, target_term) '
                'VALUES (?, ?, ?, ?, ?, ?, ?, ?)',
                [(unicodedata.normalize("NFKC", e.strip()), c.strip(), game.strip(), category.strip(),
                  pair["source_language"], unicodedata.normalize("NFKC", e.strip()),
                  pair["target_language"], c.strip())
                 for e, c in terms]
            ).rowcount
            conn.commit()
        self._invalidate_cache()
        return count

    def delete(self, english: str, game: str = None,
               source_language: str = "en", target_language: str = "zh-CN") -> bool:
        """删除一条术语，返回是否删除成功"""
        pair = normalize_language_pair({
            "source_language": source_language,
            "target_language": target_language,
        })
        source = unicodedata.normalize("NFKC", english.strip())
        with self._connect() as conn:
            if game:
                cur = conn.execute(
                    'DELETE FROM glossary WHERE source_term=? AND game=? '
                    'AND source_language=? AND target_language=?',
                    (source, game.strip(), pair["source_language"],
                     pair["target_language"])
                )
            else:
                cur = conn.execute(
                    'DELETE FROM glossary WHERE source_term=? '
                    'AND source_language=? AND target_language=?',
                    (source, pair["source_language"], pair["target_language"])
                )
            conn.commit()
        self._invalidate_cache()
        return cur.rowcount > 0

    def update(self, english: str, new_english: str, chinese: str,
               game: str = "wuwa", category: str = "",
               source_language: str = "en", target_language: str = "zh-CN") -> bool:
        """Update or rename one term in a single SQLite transaction."""
        pair = normalize_language_pair({
            "source_language": source_language,
            "target_language": target_language,
        })
        old_source = unicodedata.normalize("NFKC", english.strip())
        new_source = unicodedata.normalize("NFKC", new_english.strip())
        target = chinese.strip()
        clause = "LOWER(source_term)=LOWER(?)" if pair["source_language"] == "en" else "source_term=?"
        with self._connect() as conn:
            cur = conn.execute(
                'UPDATE glossary SET english=?, chinese=?, category=?, '
                'source_term=?, target_term=? WHERE ' + clause
                + ' AND game=? AND source_language=? AND target_language=?',
                (new_source, target, category.strip(), new_source, target,
                 old_source, game.strip(), pair["source_language"],
                 pair["target_language"]),
            )
            conn.commit()
        self._invalidate_cache()
        return cur.rowcount > 0

    # ---- 查询 ----

    def lookup(self, english: str, game: str = None,
               source_language: str = "en", target_language: str = "zh-CN") -> Optional[str]:
        """
        查询单个术语的中文翻译。

        Args:
            english: 英文术语（大小写不敏感）
            game: 限定游戏，None 则返回最先匹配的
        """
        pair = normalize_language_pair({
            "source_language": source_language,
            "target_language": target_language,
        })
        source = unicodedata.normalize("NFKC", english.strip())
        with self._connect() as conn:
            clause = "LOWER(source_term)=LOWER(?)" if pair["source_language"] == "en" else "source_term=?"
            params = [source, pair["source_language"], pair["target_language"]]
            sql = (
                "SELECT target_term FROM glossary WHERE " + clause
                + " AND source_language=? AND target_language=?"
            )
            if game:
                sql += " AND game=?"
                params.append(game.strip())
            row = conn.execute(sql + " ORDER BY source_term", params).fetchone()
        return row['target_term'] if row else None

    def extract(self, terms: List[str], game: str = "wuwa",
                source_language: str = "en") -> Dict[str, str]:
        """
        从术语列表中提取存在的翻译映射。

        对每个 term 做大小写不敏感查询，同时保持返回字典的 key 为原始英文形式。

        Args:
            terms: 英文术语列表（可能包含不在库中的词）
            game: 限定游戏

        Returns:
            {原始英文: 中文翻译} 映射表，只包含在库中存在的术语
        """
        result = {}
        if not terms:
            return result

        for term in dict.fromkeys(term.strip() for term in terms if term.strip()):
            translated = self.lookup(
                term, game=game, source_language=source_language,
            )
            if translated:
                result[term] = translated

        return result

    def extract_from_text(self, text: str, game: str = "wuwa",
                          source_language: str = "en") -> Dict[str, str]:
        """
        从字幕文本中自动识别术语。

        将文本中的每个单词与术语库比对（大小写不敏感）。

        Args:
            text: 字幕文本（单条或多行）
            game: 限定游戏

        Returns:
            {匹配到的英文术语: 中文翻译}
        """
        if not text.strip():
            return {}

        # 从文本中提取所有单词（保留含连字符/撇号的复合词）
        # Match database terms directly so multi-word names such as
        # "Tower of Adversity" are not lost. Boundaries prevent short terms
        # from matching inside unrelated words.
        source_language = normalize_language_pair({
            "source_language": source_language,
        })["source_language"]
        if (self._all_terms is None or self._all_terms_game != game
                or self._all_terms_language != source_language):
            loaded = {
                item["source_term"]: item["target_term"]
                for item in self.list_all(game=game, source_language=source_language)
            }
            for sup_src, sup_tgt in self._read_only_supplements(game, source_language).items():
                loaded.setdefault(sup_src, sup_tgt)
            self._all_terms = loaded
            self._all_terms_game = game
            self._all_terms_language = source_language
        searchable_text = text
        if source_language == "en":
            # A contextually identified multiword brand outranks a nested
            # generic term.  Mask only for this extraction call: the phrase
            # stays task-local and is never written into the glossary.
            from pipeline.entity_resolution import resolve_entity_candidates

            contextual_surfaces = {
                item["surface"]
                for item in resolve_entity_candidates(
                    text, self._all_terms, source_language="en",
                )
                if item.get("classification") == "contextual_entity"
            }
            for surface in sorted(contextual_surfaces, key=len, reverse=True):
                escaped_surface = re.escape(surface).replace(r"\ ", r"\s+")
                searchable_text = re.sub(
                    rf"(?<![A-Za-z0-9]){escaped_surface}(?![A-Za-z0-9])",
                    lambda match: " " * len(match.group(0)),
                    searchable_text,
                    flags=re.IGNORECASE,
                )
        matched = {}
        selected_non_english_terms: list[str] = []
        selected_english_spans: list[tuple[int, int]] = []
        for english, chinese in sorted(
            self._all_terms.items(), key=lambda item: len(item[0]), reverse=True
        ):
            if (source_language in {"ja", "ko"} and any(
                    english in existing for existing in selected_non_english_terms
            )):
                continue
            if source_language == "ja":
                matched_term = (
                    unicodedata.normalize("NFKC", english)
                    in unicodedata.normalize("NFKC", text)
                )
            elif source_language == "ko":
                matched_term = korean_term_matches(text, english)
            else:
                matched_term = False
                for term_match in _english_term_pattern(english).finditer(searchable_text):
                    if any(
                        term_match.start() < end and term_match.end() > start
                        for start, end in selected_english_spans
                    ):
                        continue
                    selected_english_spans.append(term_match.span())
                    matched_term = True
            if matched_term:
                matched[english] = chinese
                if source_language in {"ja", "ko"}:
                    selected_non_english_terms.append(english)
        if source_language == "en":
            matched.update(self._extract_fuzzy_character_terms(
                searchable_text, game=game, exact_matches=matched
            ))
        return matched

    def _extract_fuzzy_character_terms(
        self,
        text: str,
        *,
        game: str,
        exact_matches: Dict[str, str],
    ) -> Dict[str, str]:
        """Match only unambiguous, near-edit ASR spellings of proper names."""
        if (
            self._character_terms is None
            or self._character_terms_game != game
        ):
            self._character_terms = [
                (item["english"], item["chinese"])
                for item in self.list_all(game=game)
                if item.get("category") in _FUZZY_NAME_CATEGORIES
                and "(" not in item["english"]
            ]
            self._character_terms_game = game
        if not self._character_terms:
            return {}

        words = re.findall(r"[A-Za-z][A-Za-z'’-]*", text)
        exact_normalised = {
            _normalise_name(term) for term in exact_matches
        }
        candidates: dict[str, str] = {}
        evaluated: set[str] = set()
        # Keep the surface evaluation order. Rank ties by the original tuple,
        # never by bucket order. The index lives only for this glossary snapshot.
        index_by_size = {}
        for official, chinese in self._character_terms:
            count = len(re.findall(r"[A-Za-z]+", official))
            term = _normalise_name(official)
            index_by_size.setdefault(count, {}).setdefault(len(term), []).append(
                (official, chinese, term, _name_mask(term))
            )
        from pipeline.entity_resolution import _EN_COMMON_WORDS
        for word_count in sorted(index_by_size):
            by_length = index_by_size[word_count]
            if word_count < 1 or word_count > 3:
                continue
            for index in range(0, len(words) - word_count + 1):
                parts = words[index:index + word_count]
                surface = " ".join(parts)
                normalised = _normalise_name(surface)
                has_name_casing = any(
                    part[:1].isupper() for part in parts
                )
                if (
                    len(normalised) < 4
                    or normalised in exact_normalised
                    or normalised in evaluated
                    or normalised in _FUZZY_NAME_STOPWORDS
                    or (word_count == 1 and normalised in _EN_COMMON_WORDS)
                    or (not has_name_casing and len(normalised) < 6)
                ):
                    continue
                evaluated.add(normalised)

                ranked = []
                size = len(normalised)
                mask = _name_mask(normalised)
                radius = 2 if has_name_casing else 1
                for term_size in range(size - radius, size + radius + 1):
                    length = max(size, term_size)
                    limit = 2 if has_name_casing and length > 5 else 1
                    minimum_ratio = (0.80 if length <= 5 else 0.82) if has_name_casing else 0.85
                    for official, chinese, term, term_mask in by_length.get(term_size, ()):
                        if not has_name_casing and normalised[0] != term[0]:
                            continue
                        if ((mask & ~term_mask).bit_count() > limit
                                or (term_mask & ~mask).bit_count() > limit):
                            continue
                        distance = _edit_distance(normalised, term)
                        if distance > limit:
                            continue
                        ratio = SequenceMatcher(None, normalised, term).ratio()
                        if ratio >= minimum_ratio:
                            ranked.append((ratio, -distance, official, chinese))
                ranked.sort(reverse=True)
                if not ranked:
                    continue
                best = ranked[0]
                if (
                    len(ranked) > 1
                    and best[3] != ranked[1][3]
                    and best[0] - ranked[1][0] < 0.08
                ):
                    continue
                candidates[surface] = best[3]
        return candidates

    def extract_batch(self, subtitles: list, game: str = "wuwa",
                      source_language: str = "en") -> Dict[str, str]:
        """
        从多条字幕中提取术语。

        Args:
            subtitles: Subtitle 对象列表（含 .text 属性）
            game: 限定游戏

        Returns:
            所有字幕中匹配到的术语映射
        """
        combined = ' '.join(sub.text for sub in subtitles if sub.text)
        return self.extract_from_text(
            combined, game=game, source_language=source_language,
        )

    def list_all(self, game: str = None, category: str = None,
                 source_language: str = None,
                 target_language: str = "zh-CN") -> List[Dict]:
        """列出术语库中的术语"""
        with self._connect() as conn:
            sql = ('SELECT source_language, source_term, target_language, target_term, '
                   'game, category FROM glossary WHERE 1=1')
            params = []
            if game:
                sql += ' AND game=?'
                params.append(game)
            if category:
                sql += ' AND category=?'
                params.append(category)
            if source_language:
                sql += ' AND source_language=? AND target_language=?'
                params.extend([source_language, target_language])
            sql += ' ORDER BY game, category, source_term'
            rows = conn.execute(sql, params).fetchall()
        return [{
            **dict(row),
            "english": row["source_term"],
            "chinese": row["target_term"],
        } for row in rows]

    def stats(self) -> Dict:
        """返回术语库统计信息"""
        with self._connect() as conn:
            total = conn.execute('SELECT COUNT(*) FROM glossary').fetchone()[0]
            games = conn.execute(
                'SELECT game, COUNT(*) as cnt FROM glossary GROUP BY game ORDER BY cnt DESC'
            ).fetchall()
            categories = conn.execute(
                'SELECT category, COUNT(*) as cnt FROM glossary GROUP BY category ORDER BY cnt DESC'
            ).fetchall()
        return {
            'total': total,
            'by_game': [(r['game'], r['cnt']) for r in games],
            'by_category': [(r['category'], r['cnt']) for r in categories],
        }

    def _invalidate_cache(self):
        """清除缓存"""
        self._all_terms = None
        self._all_terms_game = None
        self._all_terms_language = None
        self._character_terms = None
        self._character_terms_game = None

    def close(self):
        """释放数据库资源（调用后实例不可再用）"""
        pass  # SQLite 连接由 _connect() 托管，每次用完即关


_SHIPPED_MULTILINGUAL_SEEDS = {
    "ja_person_terms.json": ("ja", {
        "character", "character_alias", "story_character",
    }),
    "ja_place_terms.json": ("ja", {"location"}),
    "ko_person_terms.json": ("ko", {
        "character", "character_alias", "story_character",
    }),
}


def _shipped_rows(data_dir: str):
    rows = []
    for filename, (expected_language, allowed_categories) in _SHIPPED_MULTILINGUAL_SEEDS.items():
        source = os.path.join(data_dir, filename)
        if not os.path.isfile(source):
            continue
        try:
            with open(source, encoding="utf-8") as stream:
                payload = json.load(stream)
        except (OSError, ValueError, json.JSONDecodeError):
            continue
        if (
            payload.get("source_language") != expected_language
            or payload.get("target_language") != "zh-CN"
            or not isinstance(payload.get("terms"), list)
        ):
            continue
        for item in payload["terms"]:
            if not isinstance(item, dict):
                continue
            source_term = unicodedata.normalize(
                "NFKC", str(item.get("source", "")).strip(),
            )
            target_term = str(item.get("target", "")).strip()
            category = str(item.get("category", "")).strip()
            if source_term and target_term and category in allowed_categories:
                rows.append((
                    source_term, target_term,
                    str(payload.get("game") or "wuwa"), category,
                    expected_language, source_term, "zh-CN", target_term,
                ))
    return rows


def _seed_shipped_multilingual_terms(db: GlossaryDB, data_dir: str) -> None:
    """Add shipped non-English terms without replacing user-maintained entries."""
    rows = _shipped_rows(data_dir)
    if not rows:
        return
    with db._connect() as conn:
        conn.executemany(
            'INSERT OR IGNORE INTO glossary '
            '(english, chinese, game, category, source_language, source_term, target_language, target_term) '
            'VALUES (?, ?, ?, ?, ?, ?, ?, ?)',
            rows,
        )
        conn.commit()
    db._invalidate_cache()


def load_glossary_db(data_dir: str = None) -> GlossaryDB:
    """
    便捷加载 GlossaryDB。

    Args:
        data_dir: data/ 目录路径，默认使用项目 data/ 目录

    Returns:
        GlossaryDB 实例
    """
    if data_dir is None:
        data_dir = os.path.join(
            os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))),
            "data",
        )
    db_path = os.path.join(data_dir, "glossary.db")
    database = GlossaryDB(db_path)
    _seed_shipped_multilingual_terms(database, data_dir)
    return database
