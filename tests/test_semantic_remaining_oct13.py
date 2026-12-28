"""Narrow remaining omissions/additions; cues never authorize a rewrite."""
import json
import pytest
from pipeline.translate.semantic_guidance import source_semantic_guidance
from pipeline.translate.semantic_review import semantic_review_signals


@pytest.mark.parametrize('language,source,span', [
    ('en', 'The traveler hid the message beneath', 'beneath'),
    ('en', 'A box is beneath the table.', 'beneath'),
    ('ja', '本人はまだ廊下にいます。', '廊下にいます'),
    ('ja', '彼女が扉を閉めたのは、', 'のは、'),
    ('ko', '저분의 친구가 왔고 저분은 기다렸어요.', '저분의 친구'),
])
def test_v3_reminders_are_anchored_and_preserve_remaining_meaning(language, source, span):
    notes = source_semantic_guidance(source, language, scope_layout='source-local-v3')
    assert any(n['source_span'] == span for n in notes)
    assert len(notes) <= 4 and all(n['source_span'] in source for n in notes)
    if language == 'ko':
        assert any('两个人' in n['explanation'] for n in notes)


@pytest.mark.parametrize('language,source,target,reason', [
    ('en', 'The traveler hid the message beneath', '旅人把消息藏在', 'spatial_relation_unverified'),
    ('en', 'A box is beneath the table.', '箱子在桌子旁', 'spatial_relation_unverified'),
    ('ja', '本人はまだ廊下にいます。', '本人还站在走廊里', 'unsupported_detail_unverified'),
    ('ja', '本人はまだ廊下にいます。', '本人还坐在走廊里', 'unsupported_detail_unverified'),
    ('ja', '彼女が扉を閉めたのは、', '她关门的原因是', 'unfinished_clause_unverified'),
    ('ko', '저분의 친구가 왔고 저분은 기다렸어요.', '那位朋友来了，那位在等', 'possessive_relation_unverified'),
    ('en', 'A box is beneath the table. Put it down tomorrow.', '箱子在桌旁，明天放下来', 'spatial_relation_unverified'),
    ('ja', '本人は廊下にいます。友達は座っています。', '本人站在走廊里，朋友坐着', 'unsupported_detail_unverified'),
    ('ja', '彼女は朝から待っていた。扉を閉めたのは、', '她从早上就在等，关门的原因是', 'unfinished_clause_unverified'),
    ('ja', '本人は廊下にいます。', '本人站立于走廊', 'unsupported_detail_unverified'),
    ('ja', '彼女が扉を閉めたのは、', '她关门不是因为风大', 'unfinished_clause_unverified'),
    ('ja', '彼女が理由を聞いたのは、', '她询问原因是因为风大', 'unfinished_clause_unverified'),
    ('ja', '彼女が理由を聞いたのは、', '她询问原因的原因是……', 'unfinished_clause_unverified'),
    ('ja', '彼女がそのために扉を閉めたのは、', '她为了那个关门是因为风大', 'unfinished_clause_unverified'),
    ('ja', '彼女は理由を聞いた。扉を閉めたのは、', '她问了原因，关门的原因是……', 'unfinished_clause_unverified'),
    ('ja', '彼女はそのために待っていた。扉を閉めたのは、', '她为此等待，关门是为了……', 'unfinished_clause_unverified'),
    ('ko', '저분의 친구가 왔고 저분은 기다렸어요.', '那人朋友来了，那人在等', 'possessive_relation_unverified'),
])
def test_remaining_error_families_are_found(language, source, target, reason):
    found = [s for s in semantic_review_signals(source, target, language) if s['reason'] == reason]
    assert found and all(s['source_span'] in source for s in found)


@pytest.mark.parametrize('language,source,target', [
    ('en', 'The traveler hid the message beneath', '旅人把消息藏在下面……'),
    ('en', 'A box is beneath the table.', '箱子在桌下'),
    ('en', 'That work is beneath me.', '我不屑做这工作'),
    ('en', 'Her voice sank beneath a whisper.', '她声音低得几乎听不见'),
    ('ja', '本人はまだ廊下にいます。', '本人还在走廊里'),
    ('ja', '本人は廊下に立っています。', '本人站在走廊里'),
    ('ja', '本人は廊下にいます。友達は立っています。', '本人还在走廊里，朋友站着'),
    ('ja', '彼女が扉を閉めたのは、', '她关上门是……'),
    ('ja', '彼女が扉を閉めたのは、風が強いから。', '她关门是因为风大'),
    ('ko', '저분의 친구가 왔고 저분은 기다렸어요.', '那位的朋友来了，那位在等'),
    ('en', 'A box is beneath the table.', '箱子藏在桌子底下'),
    ('ja', '本人は廊下にいます。友達は座っています。', '本人在走廊里，朋友坐着'),
    ('ja', '彼女は朝から待っていた。扉を閉めたのは、', '她从早上就在等，关上门是……'),
    ('ja', '入口にいるのは駅員です。', '在入口的是车站工作人员'),
    ('ja', '彼女が理由を聞いたのは、', '她询问原因是在……'),
    ('ja', '彼女が原因を説明したのは、', '她解释原因是在……'),
    ('ja', '彼女が理由を話したのは、', '她谈论原因是在……'),
    ('ja', '彼女がそのために扉を閉めたのは、', '她为了那个关上门是在……'),
    ('ja', '彼女が風が強いので扉を閉めたのは、', '她因为风大关门是在……'),
])
def test_confirmed_or_out_of_scope_expressions_are_not_flagged(language, source, target):
    assert semantic_review_signals(source, target, language) == []


@pytest.mark.parametrize('reason', ['spatial_relation_unverified', 'unsupported_detail_unverified', 'unfinished_clause_unverified'])
@pytest.mark.parametrize('scope', ['off', 'names', 'all'])
def test_remaining_signals_stay_manual_after_high_confidence_keep(reason, scope, monkeypatch):
    from pipeline.config import Config
    from pipeline.risk_queue import AUTOMATIC_REVIEW_REASONS, MANUAL_REVIEW_REASONS, triage_risk_item
    monkeypatch.setattr(Config, 'RISK_TRUST_KEEP_SCOPE', scope)
    assert reason in MANUAL_REVIEW_REASONS and reason not in AUTOMATIC_REVIEW_REASONS
    assert triage_risk_item({'reasons':[reason], 'review_required':True,
        'round2_decision':'keep', 'round2_confidence':0.99, 'source_language':'en'},
        whitelist={'entities':[], 'false_positive_words':[]}) == (False, '')


def test_unvalidated_v3_is_not_default_and_paid_layouts_are_preserved(tmp_path):
    from pipeline.main import _round_one_term_scope
    path = tmp_path/'manifest.json'
    assert _round_one_term_scope(str(path), False, False) == 'source-local-v2'
    for layout in ('legacy-global-v1', 'source-local-v1', 'source-local-v2', 'source-local-v3'):
        path.write_text(json.dumps({'schema_version':1,'options':{'prompt_term_scope':layout}}), encoding='utf-8')
        assert _round_one_term_scope(str(path), True, False) == layout
        assert _round_one_term_scope(str(path), True, True) == 'source-local-v2'
    from pipeline.translate.prompt_builder import load_prompt_builder
    from pathlib import Path
    assert load_prompt_builder(str(Path(__file__).resolve().parents[1]/'data')).term_scope_layout == 'source-local-v2'
