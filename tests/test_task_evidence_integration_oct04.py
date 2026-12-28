import json
from pathlib import Path

from pipeline import long_video, main
from pipeline.parser.srt_parser import Subtitle, parse_srt, save_srt
from pipeline.task_evidence import terms_for_cues


def test_source_patch_rebind_reaches_round1_without_touching_raw(tmp_path, monkeypatch):
    raw, secondary, output = [tmp_path / name for name in ('raw.srt', 'empty.srt', 'final.zh.srt')]
    save_srt(str(raw), [Subtitle(19, '00:00:01,000', '00:00:03,000',
        'We found the prison of fate here.')])
    secondary.write_text('', encoding='utf-8')
    original = raw.read_bytes()
    pack = {'schema_version': 1, 'language': 'en', 'terms': [{
        'source': 'Prism', 'target': '宿镜', 'source_quote': 'Prism of fate',
        'evidence_quote': 'Prism of Fate / 宿镜', 'evidence_uri': 'task-local:proof.txt',
        'confirmed': True}], 'source_patches': [{
        'subtitle_id': 19, 'expected_source': 'We found the prison of fate here.',
        'source_span': 'prison', 'replacement': 'Prism', 'evidence_quote': 'Prism of Fate',
        'evidence_uri': 'task-local:proof.txt', 'confirmed': True}]}
    captured = {}
    def fake_round1(input_path, output_path, **kwargs):
        cues = parse_srt(input_path)
        captured['terms'] = terms_for_cues(kwargs['video_context']['task_evidence'], cues, 'en')
        captured['cues'] = cues
        return 9  # Stop before any R2 transport; only the preparation→R1 seam is exercised.
    monkeypatch.setattr(main, 'run_pipeline', fake_round1)
    assert long_video.run_long_video(str(raw), str(secondary), str(output),
        model='test', api_key='test-only', batch_size=8, game='wuwa', resume=False,
        dry_run=True, video_context={'task_evidence': pack}) == 9
    assert raw.read_bytes() == original
    assert captured['terms'] == {'Prism': '宿镜'}
    assert captured['cues'][0].id != 19  # Actual union canonical reindex, not a hand-made cue.
    assert 'Prism of fate' in captured['cues'][0].text
    receipt = json.loads(Path(str(output) + '.task-evidence.json').read_text(encoding='utf-8'))
    assert receipt['human_gold'] is False
    assert receipt['terms'][0]['evidence_bound_cues'][0]['subtitle_id'] == 19
    assert output.with_suffix('.task-source.srt').exists()
