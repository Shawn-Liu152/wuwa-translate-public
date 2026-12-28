"""DRAFT acceptance contract; NOT RUN. Only run after copying to q24/c/tests.

The proposed API is tools.source_concerns.write_source_concerns. These tests
describe behavior and evidence boundaries, not a preferred implementation.
See source-concerns-test-contract.md for the output contract being proposed.
"""
from __future__ import annotations

import builtins
import hashlib
import importlib
import io
import json
import os
from pathlib import Path
import re

import pytest


VIDEO_URL = 'https://www.youtube.com/watch?v=Mjq-2Fwb730'


def source_file(tmp_path, rows):
    path = tmp_path / 'canonical.en.srt'
    path.write_text('\n\n'.join(
        f'{sid}\n{start} --> {end}\n{text}' for sid, start, end, text in rows
    ) + '\n', encoding='utf-8')
    return path


@pytest.fixture
def report_api(monkeypatch):
    # No actual secret is opened/read, including during first module import.
    # Guard both builtin and pathlib/io open routes and explicit getenv calls.
    original_open, original_io_open = builtins.open, io.open
    original_getenv = os.getenv
    original_get = os._Environ.get
    forbidden_names = {'.env', 'youtube_cookies.txt', 'cookies.txt', 'secrets.json',
                       'credentials.json', 'api_key.txt'}

    def check_path(file):
        if isinstance(file, (str, bytes, os.PathLike)):
            path = Path(os.fsdecode(file))
            if path.name.casefold() in forbidden_names:
                pytest.fail('Source concern reporter attempted a secret-file read')

    def guarded_open(file, *args, **kwargs):
        check_path(file)
        return original_open(file, *args, **kwargs)

    def guarded_io_open(file, *args, **kwargs):
        check_path(file)
        return original_io_open(file, *args, **kwargs)

    def check_env(key):
        if re.search(r'(?i)api.?key|token|secret|cookie|password|credential', str(key)):
            pytest.fail('Source concern reporter attempted credential environment access')

    def guarded_getenv(key, default=None):
        check_env(key)
        return original_getenv(key, default)

    def guarded_env_get(env, key, default=None):
        check_env(key)
        return original_get(env, key, default)

    monkeypatch.setattr(builtins, 'open', guarded_open)
    monkeypatch.setattr(io, 'open', guarded_io_open)
    monkeypatch.setattr(os, 'getenv', guarded_getenv)
    monkeypatch.setattr(os._Environ, 'get', guarded_env_get)
    module = importlib.import_module('tools.source_concerns')
    return module.write_source_concerns


def create_report(report_api, tmp_path, rows, **kwargs):
    source = source_file(tmp_path, rows)
    target = tmp_path / 'source-concerns.json'
    report = report_api(source, target, **kwargs)
    assert json.loads(target.read_text(encoding='utf-8')) == report
    html = target.with_suffix('.html').read_text(encoding='utf-8')
    return source, target, report, html


def reasons(report, sid):
    return {reason for item in report['items'] if item['source_id'] == sid
            for reason in item['reason_codes']}


def forbidden_authority_fields(value):
    if isinstance(value, dict):
        assert 'state' not in value
        assert 'human_gold' not in value
        assert 'gold' not in value
        assert value.get('actor') != 'human'
        assert value.get('origin') != 'human'
        assert value.get('verified') is not True
        for child in value.values():
            forbidden_authority_fields(child)
    elif isinstance(value, list):
        for child in value:
            forbidden_authority_fields(child)


def test_original_seconds_are_used_in_youtube_link_and_clip_is_zero_based(report_api, tmp_path):
    source, _, report, _ = create_report(report_api, tmp_path, [
        (1, '00:00:30,125', '00:00:32,900', 'Len arrived.'),
    ], clip_start_ms=30000, source_url=VIDEO_URL, generation=7)
    row = next(item for item in report['items'] if item['source_id'] == 1)
    assert (row['original_start_ms'], row['original_end_ms']) == (30125, 32900)
    assert (row['clip_start_ms'], row['clip_end_ms']) == (125, 2900)
    assert row['location_url'] == VIDEO_URL + '&t=30s'
    assert '&t=0s' not in row['location_url']
    assert report['source_sha256'] == hashlib.sha256(source.read_bytes()).hexdigest()


def test_exact_30_seconds_maps_to_exact_zero(report_api, tmp_path):
    _, _, report, _ = create_report(report_api, tmp_path, [
        (1, '00:00:30,000', '00:00:32,000', 'Len arrived.'),
    ], clip_start_ms=30000, source_url=VIDEO_URL)
    row = next(item for item in report['items'] if item['source_id'] == 1)
    assert row['clip_start_ms'] == 0
    assert row['original_start_ms'] == 30000


@pytest.mark.parametrize('url', [
    '', 'https://example.org/watch?v=Mjq-2Fwb730',
    'javascript:alert(1)', 'data:text/html,<script>alert(1)</script>',
    'https://www.youtube.com.evil.invalid/watch?v=Mjq-2Fwb730',
    'https://www.youtube.com' + '@' + 'evil.invalid/watch?v=Mjq-2Fwb730',
    'https://www.youtube.com/watch?v=Mjq-2Fwb730#<script>alert(1)</script>',
])
def test_non_youtube_or_script_addresses_do_not_become_links(report_api, tmp_path, url):
    _, _, report, html = create_report(report_api, tmp_path, [
        (1, '00:00:30,000', '00:00:32,000', 'Len arrived.'),
    ], source_url=url)
    assert all(item['location_url'] is None for item in report['items'])
    assert 'href="javascript:' not in html.casefold()
    assert 'href="data:' not in html.casefold()
    assert 'href="https://example.org' not in html


def test_unknown_name_and_ordinary_expression_keep_separate_evidence(report_api, tmp_path):
    _, _, report, _ = create_report(report_api, tmp_path, [
        (1, '00:00:30,000', '00:00:32,000', 'Len arrived.'),
        (2, '00:00:33,000', '00:00:35,000', 'Colors everywhere!'),
        (3, '00:00:36,000', '00:00:38,000', 'We can see the sky.'),
    ], entity_policy='contextual-ordinary-v1')
    assert 'unknown_entity' in reasons(report, 1)
    assert 'unknown_entity' not in reasons(report, 2)
    excluded = [item for item in report['ordinary_exclusions'] if item['source_id'] == 2]
    assert excluded
    assert any(item['source_span'] == 'Colors everywhere' for item in excluded)
    assert all(item['rule'] and item['decision_origin'] == 'deterministic_source_preflight'
               for item in excluded)


def test_identity_context_does_not_turn_colors_into_an_ordinary_exclusion(report_api, tmp_path):
    _, _, report, _ = create_report(report_api, tmp_path, [
        (1, '00:00:30,000', '00:00:32,000', 'My name is Colors.'),
    ])
    assert 'unknown_entity' in reasons(report, 1)
    assert not any(item['source_id'] == 1 for item in report['ordinary_exclusions'])


def test_first_last_fragments_are_location_hints_not_error_verdicts(report_api, tmp_path):
    _, _, report, _ = create_report(report_api, tmp_path, [
        (1, '00:00:30,000', '00:00:31,000', 'and then'),
        (2, '00:00:32,000', '00:00:34,000', 'We can see the sky.'),
        (3, '00:00:35,000', '00:00:36,000', 'because'),
    ], clip_start_ms=30000)
    assert 'boundary_fragment_possible' in reasons(report, 1)
    assert 'boundary_fragment_possible' in reasons(report, 3)
    for item in report['items']:
        assert item['audio_verified'] is False
        assert item['needs_source_verification'] is True
        assert item.get('translation_error_confirmed', False) is False
    assert report.get('quality_pass') is not True


def test_source_html_is_escaped_and_snapshot_is_bound_without_authority(report_api, tmp_path):
    _, _, report, html = create_report(report_api, tmp_path, [
        (1, '00:00:30,000', '00:00:32,000', '<script>alert(1)</script> Len arrived.'),
    ], generation=3)
    assert '<script>alert(1)</script>' not in html
    assert '&lt;script&gt;' in html
    assert report['generation'] == 3
    assert report['source_language'] == 'en'
    assert report['entity_policy'] == 'contextual-ordinary-v1'
    assert report['decision_origin'] == 'deterministic_source_preflight'
    assert report['audio_verified'] is False
    forbidden_authority_fields(report)


def test_repeated_name_at_different_ids_is_not_merged_and_inputs_are_unchanged(report_api, tmp_path):
    source = source_file(tmp_path, [
        (1, '00:00:30,000', '00:00:32,000', 'Len arrived.'),
        (2, '00:00:40,000', '00:00:42,000', 'Len arrived.'),
    ])
    risk = tmp_path / 'risk.generated.json'
    review = tmp_path / 'review-state.json'
    risk.write_bytes(b'{"items":[{"key":"k1","review_required":true}]}\r\n')
    review.write_bytes(b'{"items":[{"key":"k1","state":"pending"}]}\r\n')
    protected = {path: path.read_bytes() for path in (source, risk, review)}
    report = report_api(source, tmp_path / 'concerns.json')
    entity_rows = [item for item in report['items'] if 'unknown_entity' in item['reason_codes']]
    assert {item['source_id'] for item in entity_rows} == {1, 2}
    assert {item['original_start_ms'] for item in entity_rows} == {30000, 40000}
    assert len({item['concern_id'] for item in entity_rows}) == len(entity_rows)
    assert {path: path.read_bytes() for path in protected} == protected


@pytest.mark.parametrize('option,value', [
    ('source_language', '../en'), ('source_language', '<script>'),
    ('source_language', ''), ('source_language', None), ('source_language', True),
    ('clip_start_ms', -1), ('clip_start_ms', True), ('clip_start_ms', 0.1),
    ('clip_start_ms', '30000'), ('clip_start_ms', float('nan')),
    ('clip_start_ms', 360000000), ('clip_start_ms', {'offset': 0}),
    ('generation', -1), ('generation', True), ('generation', '1'),
    ('entity_policy', 'unknown-policy'), ('entity_policy', '../contextual-ordinary-v1'),
    ('source_url', {'url': VIDEO_URL}),
])
def test_malformed_parameters_are_rejected_without_output(report_api, tmp_path, option, value):
    source = source_file(tmp_path, [(1, '00:00:30,000', '00:00:32,000', 'Len arrived.')])
    target = tmp_path / 'concerns.json'
    before = source.read_bytes()
    with pytest.raises((ValueError, TypeError)):
        report_api(source, target, **{option: value})
    assert source.read_bytes() == before
    assert not target.exists()
    assert not target.with_suffix('.html').exists()


def test_source_before_clip_offset_is_not_given_negative_or_guessed_clip_time(report_api, tmp_path):
    source = source_file(tmp_path, [(1, '00:00:10,000', '00:00:12,000', 'Len arrived.')])
    with pytest.raises(ValueError):
        report_api(source, tmp_path / 'concerns.json', clip_start_ms=30000)


def test_existing_reports_or_source_targets_cannot_be_overwritten(report_api, tmp_path):
    source = source_file(tmp_path, [(1, '00:00:30,000', '00:00:32,000', 'Len arrived.')])
    report_path = tmp_path / 'concerns.json'
    report_path.write_bytes(b'USER-REPORT')
    before = source.read_bytes()
    with pytest.raises((ValueError, FileExistsError)):
        report_api(source, report_path)
    assert report_path.read_bytes() == b'USER-REPORT'
    with pytest.raises((ValueError, FileExistsError)):
        report_api(source, source)
    assert source.read_bytes() == before


def test_workflow_emits_source_report_before_any_translation_request(tmp_path, monkeypatch):
    from pipeline import long_video, main
    primary, secondary = tmp_path/'primary.srt', tmp_path/'secondary.srt'
    primary.write_text('1\n00:00:30,000 --> 00:00:32,000\nLen arrived.\n', encoding='utf-8')
    secondary.write_text('', encoding='utf-8')
    output = tmp_path/'final.zh.srt'
    class Observed(Exception): pass
    def at_first_translation(*args, **kwargs):
        reports = list(tmp_path.glob('*.source-concerns.*.json'))
        assert len(reports) == 1
        doc = json.loads(reports[0].read_text(encoding='utf-8'))
        assert doc['generation'] == 2
        assert doc['items'][0]['location_url'] == VIDEO_URL+'&t=30s'
        raise Observed()
    monkeypatch.setattr(main, 'run_pipeline', at_first_translation)
    with pytest.raises(Observed):
        long_video.run_long_video(str(primary), str(secondary), str(output),
            model='synthetic', api_key='synthetic', batch_size=8, game='synthetic', resume=False,
            source_locator={'source_url': VIDEO_URL, 'generation': 2},
            video_context={'clip_start_ms': 30000})


def test_official_names_are_evidence_not_unknowns_and_are_bound(report_api, tmp_path):
    source = source_file(tmp_path, [(1, '00:00:30,000', '00:00:32,000', 'Changli arrived.')])
    report = report_api(source, tmp_path/'report.json', official_terms={'Changli':'长离'})
    assert 'unknown_entity' not in reasons(report, 1)
    assert report['official_terms_sha256']


def test_report_recovery_validates_json_and_restores_missing_html(report_api, tmp_path):
    source = source_file(tmp_path, [(1, '00:00:30,000', '00:00:32,000', 'Len arrived.')])
    target = tmp_path/'report.json'
    report = report_api(source, target)
    before = target.read_bytes()
    target.with_suffix('.html').unlink()
    assert report_api(source, target, reuse_existing=True) == report
    assert target.read_bytes() == before and target.with_suffix('.html').is_file()
    target.write_text('{}', encoding='utf-8')
    with pytest.raises(ValueError):
        report_api(source, target, reuse_existing=True)
    assert target.read_text(encoding='utf-8') == '{}'


def test_middle_unknown_classification_remains_locatable(report_api, tmp_path):
    source = source_file(tmp_path, [(1,'00:00:30,000','00:00:32,000','We are here.'),
        (2,'00:00:32,000','00:00:34,000','123.'),
        (3,'00:00:34,000','00:00:36,000','We can go.')])
    report=report_api(source,tmp_path/'report.json',cue_classes={1:'english_reaction',2:'unknown',3:'english_reaction'})
    assert 'source_classification_unverified' in reasons(report,2)
    assert report['cue_classes_sha256']
