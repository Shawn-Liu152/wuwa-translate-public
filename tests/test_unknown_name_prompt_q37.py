"""Actual loader and old per-task prompt snapshot boundaries, no model calls."""
from pathlib import Path
from pipeline.parser.srt_parser import Subtitle
from pipeline.translate.prompt_builder import load_prompt_builder

ROOT=Path(__file__).resolve().parents[1]


def test_current_en_loader_passes_unknown_name_policy_to_final_prompt():
    builder=load_prompt_builder(str(ROOT/'data'),'en','zh-CN')
    row=Subtitle(1,'00:00:00,000','00:00:02,000','My name is Veltrix.')
    neighbor=Subtitle(2,'00:00:02,000','00:00:04,000','The door is open.')
    prompt=builder.build([row],all_subs=[row,neighbor])
    assert '只保留该名字在当前原文中的表面形式' in prompt
    assert '这不保证所有听写和名字身份都已确认' in prompt
    assert '必要时用泛称提示其未确认含义' not in prompt
    assert '【本批输出清单】' in prompt and '>>> [1] My name is Veltrix. <<<' in prompt
    assert '参考 ID=2：The door is open.' in prompt and '>>> [2]' not in prompt


def test_old_en_snapshot_does_not_inherit_current_default(tmp_path):
    old=(ROOT/'tests/fixtures/en_prompt_before_q37.txt').read_bytes()
    snapshot=tmp_path/'saved-task-data';(snapshot/'prompts').mkdir(parents=True)
    template=snapshot/'prompts/en-zh-CN.txt';template.write_bytes(old)
    row=Subtitle(1,'00:00:00,000','00:00:02,000',"Name's Veltrix.")
    before=load_prompt_builder(str(snapshot),'en','zh-CN').build([row])
    load_prompt_builder(str(ROOT/'data'),'en','zh-CN').build([row])
    after=load_prompt_builder(str(snapshot),'en','zh-CN').build([row])
    assert before==after and template.read_bytes()==old
    assert '必要时用泛称提示其未确认含义' in after
    assert '只保留该名字在当前原文中的表面形式' not in after
