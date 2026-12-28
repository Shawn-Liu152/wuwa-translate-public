"""A valid explicit subset must not force another paid whole-batch request."""
import pytest
from pipeline import main
from pipeline.translate.llm import BaseTranslator, LLMAPIError
from tests.test_batch_retry import _run, _load, _StubTranslator


class ProvenShape(_StubTranslator):
    def translate(self, batch, **kwargs):
        result = super().translate(batch, **kwargs)
        for item in result:
            item.response_shape_valid = True
        return result


def test_real_explicit_response_parser_retries_only_omitted_tail(tmp_path, monkeypatch):
    class RawResponses(_StubTranslator):
        def translate(self, batch, **kwargs):
            self.calls.append([item.id for item in batch])
            # Same production shape as the captured Qwen omission: valid
            # ordered explicit IDs followed by a missing tail, then its repair.
            raw = '[1] 你好' if len(self.calls) == 1 else '[2] 再见'
            return BaseTranslator._parse_response(None, raw, batch)
    translator = RawResponses([])
    assert _run(tmp_path, monkeypatch, translator) == 0
    assert translator.calls == [[1, 2], [2]]
    assert [item['id'] for item in _load(tmp_path)['batches']['0']['results']] == [1, 2]


def test_explicit_empty_tail_keeps_paid_nonempty_translation(tmp_path, monkeypatch):
    class RawResponses(_StubTranslator):
        def translate(self, batch, **kwargs):
            self.calls.append([item.id for item in batch])
            raw = '[1] 你好\n[2] ' if len(self.calls) == 1 else '[2] 再见'
            return BaseTranslator._parse_response(None, raw, batch)
    translator = RawResponses([])
    assert _run(tmp_path, monkeypatch, translator) == 0
    assert translator.calls == [[1, 2], [2]]


def _persistent_omission_run(tmp_path, monkeypatch, **options):
    from tests.test_cancellation import _minimal_pipeline
    source = tmp_path / 'input.srt'
    source.write_text(''.join(f'{i}\n00:00:0{i},000 --> 00:00:0{i+1},000\nSource {i}\n\n'
                              for i in range(1, 5)), encoding='utf-8')
    _minimal_pipeline(monkeypatch)
    class RawResponses(_StubTranslator):
        def translate(self, batch, **kwargs):
            self.calls.append([item.id for item in batch])
            if len(self.calls) == 1:
                raw = '[1] 已译一条\n[2]\n[3]\n[4]'
            elif len(self.calls) == 2:
                raw = '[2]\n[3]\n[4]'
            else:
                raw = '\n'.join(f'[{item.id}] 补译完成' for item in batch)
            return BaseTranslator._parse_response(None, raw, batch)
    translator = RawResponses([])
    monkeypatch.setattr(main, 'create_translator', lambda **_: translator)
    result = main.run_pipeline(str(source), str(tmp_path / 'output.srt'),
                               model='test', api_key='key', batch_size=4, dedupe=False,
                               **options)
    return result, translator.calls


def test_persistent_proven_omissions_get_bounded_single_id_final_repair(tmp_path, monkeypatch):
    result, calls = _persistent_omission_run(tmp_path, monkeypatch)
    assert result == 0
    assert calls == [[1, 2, 3, 4], [2, 3, 4], [2], [3], [4]]
    assert _load(tmp_path)['batches']['0']['state'] == 'success'


def test_single_id_final_repairs_do_not_exceed_existing_request_budget(tmp_path, monkeypatch):
    monkeypatch.setattr(main.Config, 'BATCH_API_ATTEMPT_BUDGET', 4)
    result, calls = _persistent_omission_run(tmp_path, monkeypatch)
    assert result == 2
    assert calls == [[1, 2, 3, 4], [2, 3, 4], [2], [3]]
    batch = _load(tmp_path)['batches']['0']
    assert [row['id'] for row in batch['results']] == [1, 2, 3]
    assert batch['diagnostic']['missing_ids'] == [4]


def test_only_missing_explicit_id_is_requested_again(tmp_path, monkeypatch):
    translator = ProvenShape([{1: '你好'}, {2: '再见'}])
    assert _run(tmp_path, monkeypatch, translator) == 0
    assert translator.calls == [[1, 2], [2]]
    assert [item['id'] for item in _load(tmp_path)['batches']['0']['results']] == [1, 2]


def test_paid_subset_survives_provider_error_and_resume(tmp_path, monkeypatch):
    translator = ProvenShape([{1: '你好'}, LLMAPIError('provider failure', status_code=500)])
    with pytest.raises(LLMAPIError):
        _run(tmp_path, monkeypatch, translator)
    first = _load(tmp_path)['batches']['0']
    assert [item['id'] for item in first['results']] == [1]
    recovery = ProvenShape([{2: '再见'}])
    assert _run(tmp_path, monkeypatch, recovery, resume=True) == 0
    assert recovery.calls == [[2]]


@pytest.mark.parametrize('corrupt', ['duplicate', 'wrong_original', 'unknown_id'])
def test_shape_claim_cannot_override_identity_ambiguity(tmp_path, monkeypatch, corrupt):
    class ClaimedShape(ProvenShape):
        def translate(self, batch, **kwargs):
            result = super().translate(batch, **kwargs)
            if len(self.calls) == 1:
                if corrupt == 'duplicate': result.append(result[0])
                elif corrupt == 'wrong_original': result[0].original = 'Different source'
                elif corrupt == 'unknown_id': result[0].id = 999
            return result
    translator = ClaimedShape([{1: '你好'}, {1: '你好', 2: '再见'}])
    assert _run(tmp_path, monkeypatch, translator) == 0
    assert translator.calls == [[1, 2], [1, 2]]
