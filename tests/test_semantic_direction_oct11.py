"""Source-backed semantic hints catch observed errors without authorizing edits."""
import pytest
from pipeline.translate.semantic_review import semantic_review_signals


@pytest.mark.parametrize('language,source,target,reason', [
    ('en', 'This is the best entrance you have ever seen.', '这是我见过最帅的登场', 'subject_object_unverified'),
    ('ja', 'いとこが録画を手伝ってくれた。', '表哥帮忙录了视频', 'kinship_specificity_unverified'),
    ('ko', '그분의 누나가 도착했어요.', '那位姐姐到了', 'possessive_relation_unverified'),
    ('ja', 'まだ中に入れないで。', '先别进去', 'action_direction_unverified'),
])
def test_exact_error_family_has_current_source_anchor(language, source, target, reason):
    signals = semantic_review_signals(source, target, language)
    matched = [s for s in signals if s['reason'] == reason]
    assert matched
    assert all(s['source_span'] in source for s in matched)


@pytest.mark.parametrize('language,source,target', [
    ('en', 'This is the best entrance you have ever seen.', '这是你见过最帅的登场'),
    ('en', 'This is the best entrance I have ever seen.', '这是我见过最帅的登场'),
    ('en', 'You said I had seen it.', '你说我见过了'),
    ('ja', 'いとこが録画を手伝ってくれた。', '一位堂表亲帮忙录了视频'),
    ('ja', '年上の男性のいとこが来た。', '年长的男性堂表亲来了'),
    ('ko', '그분의 누나가 도착했어요.', '那位的姐姐到了'),
    ('ko', '그분의 누나가 도착했어요.', '那个人的姐姐到了'),
    ('ko', '그분의 누나가 도착했어요.', '她姐姐到了'),
    ('ja', 'まだ中に入れないで。', '先别让人进来'),
    ('ja', 'まだ中に入れないで。', '先别把它放进去'),
    ('ja', 'まだ中に入らないで。', '先别进去'),
])
def test_valid_direction_or_neutral_kinship_is_not_flagged(language, source, target):
    assert semantic_review_signals(source, target, language) == []


@pytest.mark.parametrize('reason', [
    'subject_object_unverified', 'kinship_specificity_unverified', 'action_direction_unverified',
])
@pytest.mark.parametrize('scope', ['off', 'names', 'all'])
def test_new_hints_do_not_spend_round_two_or_release_after_keep(reason, scope, monkeypatch):
    from pipeline.config import Config
    from pipeline.risk_queue import AUTOMATIC_REVIEW_REASONS, triage_risk_item
    monkeypatch.setattr(Config, 'RISK_TRUST_KEEP_SCOPE', scope)
    assert reason not in AUTOMATIC_REVIEW_REASONS
    assert triage_risk_item({'reasons': [reason], 'review_required': True,
        'round2_decision': 'keep', 'round2_confidence': 0.99, 'source_language': 'en'},
        whitelist={'entities': [], 'false_positive_words': []}) == (False, '')


def test_source_guidance_preserves_only_current_id_evidence_and_is_bounded():
    from pipeline.translate.semantic_guidance import source_semantic_guidance
    examples = [('en', 'My sibling handles recordings; I have not given their gender.'),
        ('ja', 'いとこをまだ中に入れないで。'), ('ko', '그분의 누나와 동생이 왔어요.'),
        ('en', 'The tide of fate is turning; blood and sand are breaking the shackles.')]
    for language, source in examples:
        notes = source_semantic_guidance(source, language)
        assert 0 < len(notes) <= 4
        assert all(n['source_span'] and n['source_span'] in source and n['explanation'] for n in notes)
    assert source_semantic_guidance('She is here.', 'en') == []
    assert source_semantic_guidance('Sibling rivalry is common.', 'en') == []
