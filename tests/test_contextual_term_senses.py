"""Ordinary senses and unconfirmed paraphrases must not inherit game names."""
from pathlib import Path
import pytest
from pipeline.candidates import SourceCandidate
from pipeline.parser.srt_parser import Subtitle
from pipeline.risk_queue import build_risk_queue, AUTOMATIC_REVIEW_REASONS
from pipeline.translate.prompt_builder import load_prompt_builder

DATA=Path(__file__).resolve().parents[1]/'data'


def test_literal_window_gets_an_id_scoped_hint_with_mixed_game_sense():
    batch=[Subtitle(1,'00:00:00,000','00:00:03,000','Close the door, not the Window.'),
           Subtitle(2,'00:00:03,000','00:00:06,000','Use the damage Window to attack.')]
    prompt=load_prompt_builder(str(DATA)).build(batch,glossary={'Window':'输出窗口期'},established_terms={'Window':'输出窗口期'})
    assert '参考 ID=1：Window = 窗户' in prompt
    assert '参考 ID=2：Window = 窗户' not in prompt
    assert 'Window = 输出窗口期' in prompt


@pytest.mark.parametrize('target,wrong', [('请关门，别关窗户',False),('请关门，别关窗',False),('请关门，别关输出窗口期',True)])
def test_review_uses_the_same_literal_window_sense(target,wrong):
    source='Close the door, not the Window.'
    candidate=SourceCandidate(key='synthetic',start='00:00:00,000',end='00:00:03,000',primary_evidence=source)
    risks=build_risk_queue([candidate],[Subtitle(1,candidate.start,candidate.end,target)],{'Window':'输出窗口期'})
    assert any('term_mismatch' in risk.reasons for risk in risks) is wrong
    if wrong:
        assert risks[0].term_hints['Window'] == '窗户'


def test_unconfirmed_korean_compound_is_manual_without_guessing_an_alias():
    source='문을 열어. 스트라이드의 문 말고 그냥 보통 문.'
    candidate=SourceCandidate(key='synthetic',start='00:00:00,000',end='00:00:06,000',primary_evidence=source,source_language='ko')
    risks=build_risk_queue([candidate],[Subtitle(1,candidate.start,candidate.end,'开门。不是隧者的门，是普通的门。')],{'스트라이더 게이트':'隧门'},source_language='ko')
    assert len(risks)==1
    assert 'term_variant_unverified' in risks[0].reasons
    assert risks[0].review_required is True
    assert 'term_variant_unverified' not in AUTOMATIC_REVIEW_REASONS
    assert '스트라이드의 문' not in risks[0].term_hints


def test_exact_korean_term_does_not_get_the_variant_warning():
    source='스트라이드 게이트를 열어.'
    candidate=SourceCandidate(key='synthetic',start='00:00:00,000',end='00:00:03,000',primary_evidence=source,source_language='ko')
    risks=build_risk_queue([candidate],[Subtitle(1,candidate.start,candidate.end,'开隧门')],{'스트라이드 게이트':'隧门'},source_language='ko')
    assert not any('term_variant_unverified' in risk.reasons for risk in risks)


@pytest.mark.parametrize('source,glossary', [
    ('Close the door before using the damage window.', {'Window':'输出窗口期'}),
    ('Close the door, not the window.', {'Window':'菲比'}),
    ('Close the browser window beside the door.', {'Window':'输出窗口期'}),
])
def test_context_hints_do_not_override_game_names_or_browser_windows(source,glossary):
    from pipeline.translate.term_senses import literal_term_bindings
    assert literal_term_bindings(source,glossary) == {}


def test_round_two_accepts_literal_window_correction_with_same_binding():
    from pipeline.long_video import _evaluate_round_two_decision
    item={'source_language':'en','source_text':'Close the door, not the Window.',
          'translated':'请关门，别关输出窗口期','reasons':['term_mismatch'],
          'term_hints':{'Window':'窗户'}}
    decision={'decision':'replace','text':'请关门，别关窗','confidence':0.99,'reason':'Window refers to an ordinary physical window.',
              'errors':[{'type':'word_sense','severity':'major','source_span':'Window','translation_span':'输出窗口期','replacement':'窗'}]}
    outcome=_evaluate_round_two_decision(item,decision,{'Window':'输出窗口期'})
    assert outcome['accepted'] is True, outcome


def test_gender_neutral_korean_sibling_with_gendered_target_needs_human_review():
    source='그 사람은 내 동생이 아니라 네 팀원이야.'
    candidate=SourceCandidate(key='synthetic',start='00:00:00,000',end='00:00:04,000',primary_evidence=source,source_language='ko')
    risks=build_risk_queue([candidate],[Subtitle(1,candidate.start,candidate.end,'那个人不是我弟弟，是你队员。')],source_language='ko')
    assert any('kinship_gender_unverified' in risk.reasons and risk.review_required for risk in risks)
    assert 'kinship_gender_unverified' not in AUTOMATIC_REVIEW_REASONS


@pytest.mark.parametrize('source,target', [
    ('내 남동생이야.','是我弟弟。'),
    ('내 여동생이야.','是我妹妹。'),
    ('내 동생은 여자야.','我妹妹是女生。'),
])
def test_explicit_korean_sibling_gender_does_not_get_uncertainty_warning(source,target):
    candidate=SourceCandidate(key='synthetic',start='00:00:00,000',end='00:00:04,000',primary_evidence=source,source_language='ko')
    risks=build_risk_queue([candidate],[Subtitle(1,candidate.start,candidate.end,target)],source_language='ko')
    assert not any('kinship_gender_unverified' in risk.reasons for risk in risks)


def test_context_registry_adds_manual_hint_without_broadening_hard_terms():
    source='문을 열어. 스트라이드의 문 말고 그냥 보통 문.'
    candidate=SourceCandidate(key='synthetic',start='00:00:00,000',end='00:00:06,000',primary_evidence=source,source_language='ko')
    risks=build_risk_queue([candidate],[Subtitle(1,candidate.start,candidate.end,'开门，不是隧者的门')],
        source_language='ko', context_glossary={'스트라이더 게이트':'隧门'})
    assert risks[0].reasons == ['term_variant_unverified']
    assert risks[0].term_hints == {}


def test_context_only_combat_terms_do_not_become_required_review_terms():
    source='Use the damage Window.'
    candidate=SourceCandidate(key='synthetic',start='00:00:00,000',end='00:00:03,000',primary_evidence=source)
    assert build_risk_queue([candidate],[Subtitle(1,candidate.start,candidate.end,'利用爆发时机')],
        context_glossary={'Window':'输出窗口期'}) == []


@pytest.mark.parametrize('reason', ['term_variant_unverified', 'kinship_gender_unverified'])
@pytest.mark.parametrize('scope', ['off', 'names', 'all'])
def test_unconfirmed_term_and_gender_stay_manual_even_with_trusted_keep(monkeypatch,reason,scope):
    from pipeline.config import Config
    from pipeline.risk_queue import triage_risk_item
    monkeypatch.setattr(Config, 'RISK_TRUST_KEEP_SCOPE', scope)
    item={'review_required':True,'reasons':[reason,'person_name_present','condition_marker_missing'],
          'round2_decision':'keep','round2_confidence':1.0}
    assert triage_risk_item(item,whitelist={'entities':[],'false_positive_words':[]}) == (False,'')


def test_unconfirmed_japanese_gate_compound_is_manual_without_assigning_a_name():
    source='門を開けて。ストライドの門じゃなくて、普通の門。'
    candidate=SourceCandidate(key='synthetic',start='00:00:00,000',end='00:00:06,000',primary_evidence=source,source_language='ja')
    risks=build_risk_queue([candidate],[Subtitle(1,candidate.start,candidate.end,'开门。不是隧门，是普通的门。')],
        source_language='ja',context_glossary={'エクソストライダー':'隧者'})
    assert risks[0].reasons == ['term_variant_unverified']
    assert risks[0].review_required is True
    assert risks[0].term_hints == {}


@pytest.mark.parametrize('source,registry', [
    ('ストライドの門を開けて。',{'ストライドの門':'隧门'}),
    ('ボスの門を開けて。',{'エクソストライダー':'隧者'}),
    ('チェックポイントの門を開けて。',{'エクソストライダー':'隧者'}),
])
def test_registered_or_unrelated_japanese_gate_does_not_get_variant_warning(source,registry):
    from pipeline.translate.term_senses import unconfirmed_compound_variants
    assert unconfirmed_compound_variants(source,registry,'ja') == []
