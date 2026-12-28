"""Avoid repeating a full glossary filter per candidate term/cue."""
import copy
import pytest
from pipeline.parser.srt_parser import Subtitle
from pipeline.translate import prompt_builder as module


@pytest.mark.parametrize('language', ['en','ja','ko'])
@pytest.mark.parametrize('layout', ['source-local-v1','source-local-v2','source-local-v3','legacy-global-v1'])
def test_batch_glossary_filter_has_constant_work_and_preserves_inputs(tmp_path, monkeypatch, language, layout):
    template=tmp_path/'template.txt'
    template.write_text('{glossary}\n{format_example}\n【字幕】\n{subtitles}',encoding='utf-8')
    builder=module.PromptBuilder(str(template),source_language=language)
    builder.term_scope_layout=layout
    terms={'Blade':'长刃','Sword':'迅刀','Augusta':'奥古斯塔',
           **{f'Item{i}':f'物品{i}' for i in range(24)}}
    original=copy.deepcopy(terms);calls=[];real=module.unscoped_game_terms
    def counted(*args,**kwargs):
        calls.append(1);return real(*args,**kwargs)
    monkeypatch.setattr(module,'unscoped_game_terms',counted)
    texts={'en':'Weapon class: Blade. I have Item3.', 'ja':'武器の長刃とItem3。','ko':'무기와 Item3.'}
    rows=[Subtitle(i,'00:00:00,000','00:00:02,000',texts[language]) for i in range(1,9)]
    prompt=builder.build(rows,glossary=terms,full_glossary=terms,established_terms=terms,
        all_subs=rows,global_context={'known_terms':terms,'entities':list(terms.values())})
    assert len(calls)<=5 if layout.startswith('source-local') else len(calls)==0
    assert terms==original
    assert all(f'[{i}]' in prompt for i in range(1,9))
