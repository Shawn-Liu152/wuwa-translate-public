import pytest
from pipeline import main
from pipeline.entity_resolution import resolve_entity_candidates
from pipeline.postprocess.validate import check_english_residual
from pipeline.translate.llm import BaseTranslator
from tests.test_cancellation import _minimal_pipeline


@pytest.mark.parametrize('brand', ['Discord', 'YouTube'])
def test_literal_known_platform_name_is_safe_only_in_current_source(brand):
    assert check_english_residual(f'加入我们的 {brand} 服务器', source_text=f'Join our {brand} server') == (False, [])
    assert check_english_residual(f'加入我们的 {brand} 服务器', source_text='Hello') == (True, [brand])
    assert check_english_residual(f'加入我们的 {brand} 服务器') == (True, [brand])
    assert check_english_residual(f'加入我们的 {brand} 服务器', source_text=f'{brand}ia') == (True, [brand])


def test_unknown_game_name_cannot_use_platform_exception():
    assert check_english_residual('Froolova 太帅了', source_text='Froolova looks cool') == (True, ['Froolova'])


def test_faithful_discord_invitation_is_not_forced_to_retranslate(tmp_path, monkeypatch):
    source = tmp_path / 'source.srt'
    source.write_text('1\n00:00:00,000 --> 00:00:05,000\nJoin the Discord server if you want to come chat\n', encoding='utf-8')
    _minimal_pipeline(monkeypatch)
    class RawReply:
        calls = 0
        def translate(self, batch, **kwargs):
            self.calls += 1
            # The first real captured answer was faithful; the old residual
            # gate demanded a new answer that replaced it with neighbor speech.
            raw = '[1] 如果想来聊天，也欢迎加入我们的 Discord 服务器'
            return BaseTranslator._parse_response(None, raw, batch)
    translator = RawReply()
    monkeypatch.setattr(main, 'create_translator', lambda **_: translator)
    assert main.run_pipeline(str(source), str(tmp_path / 'out.srt'), model='test', api_key='key', dedupe=False) == 0
    assert translator.calls == 1


@pytest.mark.parametrize('source', ['Her determination has never wavered.', 'Guys, look at this shot.'])
def test_ordinary_pronoun_and_vocative_are_not_unknown_names(source):
    assert not any(row.get('classification') == 'possible_entity'
                   for row in resolve_entity_candidates(source, {}, source_language='en'))
