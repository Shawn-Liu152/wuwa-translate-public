"""Conservative source-backed hints must remain human review even after keep."""
import pytest


@pytest.mark.parametrize('source,target,reason', [
    ('I pulled for Changli, but I did not get her.', '我抽了长离，但没抽到她', 'gacha_attempt_ambiguous'),
    ("I didn't pull Changli; I only did 20 pulls.", '我没抽长离，我只抽了20抽', 'gacha_attempt_ambiguous'),
    ('Open the gate, not the Strider Gate.', '开的是门，不是隧门', 'imperative_mood_changed'),
    ('扉を閉めて。まだ始めないで。', '门已经关了，还没开始', 'imperative_mood_changed'),
    ('문을 닫아 줘. 창문 말고.', '门已经关了，不是窗户', 'imperative_mood_changed'),
    ('Who said she is your sister? She is my teammate.', '谁说是姐姐了？是队友', 'possessive_relation_unverified'),
    ('私の友達で、あなたの妹ではない。', '是朋友，不是你妹妹', 'possessive_relation_unverified'),
    ('누가 내 누나라고 했어? 그냥 팀원이야.', '谁说是姐姐了？只是队友', 'possessive_relation_unverified'),
])
def test_signal_carries_exact_canonical_source_evidence(source,target,reason):
    from pipeline.translate.semantic_review import semantic_review_signals
    language = 'ja' if '扉' in source or '私' in source else 'ko' if '문' in source or '누가' in source else 'en'
    signals=semantic_review_signals(source,target,language)
    matches=[item for item in signals if item['reason']==reason]
    assert matches
    assert all(item['source_span'] and item['source_span'] in source for item in matches)


@pytest.mark.parametrize('language,source,target', [
    ('en','I pulled for Changli, but I did not get her.','我为了抽长离抽卡，但没抽到她'),
    ('en','I pulled for Changli 20 times.','我抽了20次长离'),
    ('en','I pulled the lever.','我拉了拉杆'),
    ('en',"I didn't pull Changli; I only did 20 pulls.",'我没抽到长离，我只抽了20抽'),
    ('en',"I didn't pull for Changli.",'我没去抽长离'),
    ('en','I pulled Changli on my twentieth pull.','我第20抽抽到了长离'),
    ('en','The gate is open.','门已经开了'),
    ('en','Open world games are fun.','开放世界游戏好玩'),
    ('ja','扉を閉めた。','门已经关了'),
    ('ja','扉を閉めて。','把门关上'),
    ('ko','문을 닫았어.','门已经关了'),
    ('ko','문을 닫아 줘.','把门关上'),
    ('ja','姉が来た。','姐姐来了'),
    ('ko','누가 내 누나라고 했어?','谁说是我姐姐了？'),
    ('en','She is my teammate, not your sister.','是我队友，不是你姐妹'),
    ('ja','私の友達で、あなたの妹ではない。','是我的朋友，不是你妹妹'),
])
def test_narrow_rules_preserve_valid_translations_and_do_not_guess_owner(language,source,target):
    from pipeline.translate.semantic_review import semantic_review_signals
    assert semantic_review_signals(source,target,language)==[]


def test_risk_queue_persists_only_canonical_evidence():
    from pipeline.candidates import SourceCandidate
    from pipeline.parser.srt_parser import Subtitle
    from pipeline.risk_queue import build_risk_queue
    candidate=SourceCandidate(key='source-1',start='00:00:00,000',end='00:00:04,000',
        primary_evidence='The gate is already open.',secondary_evidence='Raw source differs.',
        canonical_source_text='Open the gate, not the Strider Gate.')
    rows=build_risk_queue([candidate],[Subtitle(1,candidate.start,candidate.end,'开的是门，不是隧门')])
    item=next(row for row in rows if 'imperative_mood_changed' in row.reasons)
    assert item.review_required
    evidence=item.to_dict()['semantic_evidence']
    assert evidence and all(signal['source_span'] in item.source_text for signal in evidence)


@pytest.mark.parametrize('reason',['gacha_attempt_ambiguous','imperative_mood_changed','possessive_relation_unverified'])
@pytest.mark.parametrize('scope',['off','names','all'])
def test_new_semantic_hints_cannot_be_auto_released_by_keep(reason,scope,monkeypatch):
    from pipeline.risk_queue import AUTOMATIC_REVIEW_REASONS, triage_risk_item
    from pipeline.config import Config
    monkeypatch.setattr(Config,'RISK_TRUST_KEEP_SCOPE',scope)
    result=triage_risk_item({'reasons':[reason],'review_required':True,'source_language':'en',
        'round2_decision':'keep','round2_confidence':0.99},
        whitelist={'entities':[],'false_positive_words':[]})
    assert reason not in AUTOMATIC_REVIEW_REASONS
    assert result==(False,'')
