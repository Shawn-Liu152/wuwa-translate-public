from itertools import product

from pipeline.preprocess.glossary import GlossaryDB, _edit_distance, _name_mask


def test_name_filter_is_a_lower_bound_even_for_transpositions():
    words = ["".join(w) for n in range(1, 4) for w in product("abc1", repeat=n)]
    for a in words:
        for b in words:
            assert (_name_mask(a) & ~_name_mask(b)).bit_count() <= _edit_distance(a, b)


def test_ranker_preserves_swapped_characters_and_ambiguity(tmp_path):
    db = GlossaryDB(str(tmp_path / "probe.db"))
    db._character_terms_game = "wuwa"
    db._character_terms = [("Marcellus", "马塞勒斯"), ("Solar Ridge", "日岭")]

    def match(text):
        return db._extract_fuzzy_character_terms(text, game="wuwa", exact_matches={})

    assert match("Marcellus") == {"Marcellus": "马塞勒斯"}
    assert match("Macrellus") == {"Macrellus": "马塞勒斯"}
    assert match("Solar Rigde") == {"Solar Rigde": "日岭"}
    assert not match("Xarzzllus")
    db._character_terms.append(("Marcellas", "另一人"))
    assert not match("Marcellos")
    assert not db._extract_fuzzy_character_terms(
        "Macrellus", game="wuwa", exact_matches={"Macrellus": "已知"})
