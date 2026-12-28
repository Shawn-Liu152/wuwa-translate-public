"""New output isolation must not silently change old paid task prompts."""
import json
import pytest
from pipeline.main import _round_one_prompt_layout


def test_new_and_fresh_tasks_select_target_context_split(tmp_path):
    path = tmp_path / 'manifest.json'
    assert _round_one_prompt_layout(str(path), False, False) == 'target-context-split-v1'
    path.write_text(json.dumps({'schema_version':1, 'options': {}}), encoding='utf-8')
    assert _round_one_prompt_layout(str(path), True, True) == 'target-context-split-v1'


def test_resume_old_task_preserves_legacy_layout(tmp_path):
    path = tmp_path / 'manifest.json'
    path.write_text(json.dumps({'schema_version':1, 'options': {'context_strategy':'local-6-history-12-global-v2'}}), encoding='utf-8')
    assert _round_one_prompt_layout(str(path), True, False) == 'legacy-inline-v1'


def test_resume_new_layout_is_repeatable_and_unknown_layout_rejected(tmp_path):
    path = tmp_path / 'manifest.json'
    path.write_text(json.dumps({'schema_version':1, 'options': {'prompt_output_scope':'target-context-split-v1'}}), encoding='utf-8')
    assert _round_one_prompt_layout(str(path), True, False) == 'target-context-split-v1'
    path.write_text(json.dumps({'schema_version':1, 'options': {'prompt_output_scope':'future-unknown'}}), encoding='utf-8')
    with pytest.raises(ValueError):
        _round_one_prompt_layout(str(path), True, False)


def test_real_pipeline_resume_reuses_paid_batch_and_keeps_old_prompt_layout(tmp_path, monkeypatch):
    from pipeline import main
    from pipeline.translate.prompt_builder import load_prompt_builder
    from pipeline.translate.llm import TranslateResult
    from tests.test_cancellation import _minimal_pipeline
    _minimal_pipeline(monkeypatch)
    monkeypatch.setattr(main, 'load_prompt_builder', load_prompt_builder)
    source=tmp_path/'source.srt'
    output=tmp_path/'output.srt'
    path=tmp_path/'manifest.json'
    source.write_text('1\n00:00:00,000 --> 00:00:01,000\nHello there.\n\n'
        '2\n00:00:01,000 --> 00:00:02,000\nGoodbye now.\n', encoding='utf-8')
    calls=[]
    class Translator:
        def translate(self, batch, **kwargs):
            calls.append(([row.id for row in batch], kwargs['prompt_builder'].output_scope_layout))
            return [TranslateResult(id=row.id, original=row.text, translated='你好') for row in batch]
    monkeypatch.setattr(main, 'create_translator', lambda **_:Translator())
    args=dict(model='test', api_key='synthetic', batch_size=1, dedupe=False, manifest_path=str(path))
    assert main.run_pipeline(str(source), str(output), **args)==0
    document=json.loads(path.read_text(encoding='utf-8'))
    assert document['options']['prompt_output_scope']=='target-context-split-v1'
    assert len(document['batches'])==2
    document['options'].pop('prompt_output_scope')
    document['batches']['1']['state']='failed'
    document['batches']['1']['results']=[]
    path.write_text(json.dumps(document), encoding='utf-8')
    calls.clear()
    assert main.run_pipeline(str(source), str(output), resume=True, **args)==0
    assert calls==[([2], 'legacy-inline-v1')]
    assert 'prompt_output_scope' not in json.loads(path.read_text(encoding='utf-8'))['options']
