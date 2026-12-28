"""A located digit is not proof of an equivalent quantity across scales."""
import json
from pathlib import Path
import re

import pytest

from pipeline import long_video
from pipeline.candidates import EnglishCandidate
from pipeline.parser.srt_parser import Subtitle
from pipeline.risk_queue import build_risk_queue
from pipeline.translate.review_policy import application_route, deterministic_decision


SCALED = [
    ('en', 'It costs 10000 dollars.', '这件装备的价格是1万美元，真的很贵'),
    ('en', 'There are 2 million people.', '这里住着200万人，确实不少'),
    ('en', 'There are 2 dozen boxes.', '这里一共有24个箱子'),
    ('en', 'It costs 2 k dollars.', '这件装备的价格是2000美元'),
    ('en', 'It has a 2-million-dollar budget.', '它的预算是2000000美元'),
    ('en', 'It costs 2 million美元.', '这件装备的价格是2000000美元'),
    ('en', 'There are 2000 boxes.', '这里一共有2千个箱子'),
    ('en', 'There are 100000000 people.', '这里住着1亿人'),
    ('en', 'There are 10000 boxes.', '这里一共有1萬个箱子'),
    ('ja', 'ここには2万人います。', '这里一共有20000人'),
    ('ko', '여기에는 2만 명이 있어요.', '这里一共有20000人'),
]


def item_for(language, source, original):
    return {'subtitle_id':1, 'start':'00:00:00,000', 'end':'00:00:08,000',
            'source_text':source, 'english':source, 'translated':original,
            'source_language':language, 'reasons':['number_mismatch']}


@pytest.mark.parametrize('language,source,original', SCALED)
def test_scaled_number_never_authorizes_a_local_digit_substitution(language, source, original):
    item = item_for(language, source, original)
    assert application_route(item) == 'diagnostic_only'
    assert deterministic_decision(item) is None


@pytest.mark.parametrize('language,source,original', SCALED)
def test_external_number_patch_cannot_bypass_scale_authority(language, source, original):
    item = item_for(language, source, original)
    source_digit, old_digit = re.search(r'\d+', source).group(), re.search(r'\d+', original).group()
    proposal = {'decision':'replace', 'confidence':1.0,
        'text':original.replace(old_digit, source_digit),
        'errors':[{'type':'number', 'severity':'major', 'source_span':source_digit,
                   'translation_span':old_digit, 'replacement':source_digit}]}
    result = long_video._evaluate_evidence_review_decision(item, proposal, {})
    assert not result['accepted']
    assert result['text'] == original and result['applied'] == 'round1'
    assert 'independent_patch_proof_missing' in result['validation_reasons']


def test_real_risk_queue_does_not_turn_correct_ten_thousand_into_ten_thousand_wan():
    source, original = SCALED[0][1:]
    candidate = EnglishCandidate(key='1', start='00:00:00,000', end='00:00:08,000',
        capcut_en=source, whisper_en=source, source='capcut', flags=[])
    risks = build_risk_queue([candidate], [Subtitle(1, candidate.start, candidate.end, original)], {})
    assert len(risks) == 1 and 'number_mismatch' in risks[0].reasons
    item = risks[0].to_dict()
    assert application_route(item) == 'diagnostic_only'
    assert deterministic_decision(item) is None


@pytest.mark.parametrize('language,source,original,expected', [
    ('en','Wait 20 seconds.','等10秒','等20秒'),
    ('ja','20秒待って。','等10秒','等20秒'),
    ('ko','20초 기다려요.','等10秒','等20秒'),
])
def test_plain_single_number_still_has_a_local_proof(language, source, original, expected):
    item = item_for(language, source, original)
    decision = deterministic_decision(item)
    assert decision is not None and decision['origin'] == 'deterministic_evidence'
    outcome = long_video._evaluate_evidence_review_decision(item, decision, {})
    assert outcome['accepted'] and outcome['text'] == expected


def test_long_video_keeps_scaled_quantity_without_a_model_or_automatic_patch(tmp_path, monkeypatch):
    from pipeline import main
    from pipeline.parser.srt_parser import parse_srt, save_srt
    source, original = SCALED[0][1:]
    input_path, output = tmp_path/'source.srt', tmp_path/'final.zh.srt'
    save_srt(str(input_path), [Subtitle(1, '00:00:00,000', '00:00:08,000', source)])
    def fake_round1(input_path, output_path, **kwargs):
        row = parse_srt(input_path)[0]
        save_srt(output_path, [Subtitle(row.id, row.start, row.end, original)])
        return 0
    monkeypatch.setattr(main, 'run_pipeline', fake_round1)
    monkeypatch.setattr(long_video, '_round_two',
        lambda *a, **k: pytest.fail('A scale ambiguity must not request a model'))
    assert long_video.run_long_video(str(input_path), str(input_path), str(output),
        'test', 'unused', 8, 'wuwa', False,
        data_dir=str(Path(__file__).parents[1]/'data')) == 0
    paths = long_video._stage_paths(str(output))
    assert parse_srt(paths['round2'])[0].text == original
    results = json.loads(Path(paths['round2_results']).read_text(encoding='utf-8'))
    assert len(results['items']) == 1
    row = results['items'][0]
    assert row['key'] == '00:00:00,000|00:00:08,000|1'
    assert row['review_route'] == 'diagnostic_only' and not row['accepted']
    assert row['state'] == 'review' and row['applied'] == 'round1'
    assert results['metrics']['round2_summary']['deterministic_patch_units'] == 0
    assert results['metrics']['round2_summary']['new_automatic_model_calls'] == 0
