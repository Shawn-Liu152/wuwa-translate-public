import pytest
from pipeline.risk_queue import _semantic_marker_issues, build_risk_queue
from pipeline.parser.srt_parser import Subtitle
from pipeline.candidates import EnglishCandidate


@pytest.mark.parametrize('source', [
    "Even the victorious couldn't.", 'Even the victorious couldn’t.',
    "I can't go.", 'I cannot go.', "She won't go.", "They didn't try.",
    "She isn't ready.", "We aren't leaving.", "It wasn't open.",
    "They weren't there.", "I haven't obtained her.", "He hasn't started.",
    "We hadn't won.", "You shouldn't use it.", "I wouldn't go.",
    "You mustn't open it.", "You needn't wait.",
])
def test_missing_contracted_negation_requests_review(source):
    assert 'negation_missing' in _semantic_marker_issues(source, '已经完成')


@pytest.mark.parametrize('source', ["I couldn't go.", "No wonder she's strong.", "Not only her."])
def test_correct_negation_and_existing_nonnegative_exceptions_remain_clear(source):
    translation = '我去不了' if 'could' in source else '难怪她很强' if 'wonder' in source else '还有其他人'
    assert 'negation_missing' not in _semantic_marker_issues(source, translation)


def test_real_couldnt_omission_is_mandatory_review():
    candidate = EnglishCandidate(key='1', start='00:00:00,000', end='00:00:03,000',
                                 capcut_en="Even the victorious couldn't.",
                                 whisper_en='', source='capcut', flags=[])
    subtitle = Subtitle(1, candidate.start, candidate.end, '连胜者都……')
    risks = build_risk_queue([candidate], [subtitle], glossary={}, person_glossary={})
    assert any('negation_missing' in risk.reasons and risk.review_required for risk in risks)
