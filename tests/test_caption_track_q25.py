"""Synthetic selected-track provenance. Copy into the independent candidate."""
import io
import json
from pathlib import Path
import pytest
from pipeline.parser.srt_parser import Subtitle,parse_srt,save_srt
from web.downloads import run_download


@pytest.mark.parametrize('kind',['manual','auto','missing_matching_json','same_track_conflict','same_track_recovers_negation'])
def test_word_evidence_uses_only_the_selected_subtitle_track(tmp_path,monkeypatch,kind):
    commands=[];video_id='abcdefghijk'
    selected='en-orig' if kind=='auto' else 'en'
    text='Open the door.'
    class Process:
        returncode=0
        def __init__(self,command,**kwargs):
            commands.append(command);self.stdout=io.StringIO('')
            if '--sub-format' in command and command[command.index('--sub-format')+1]=='json3':
                for language in ('en','en-orig'):
                    if kind=='missing_matching_json' and language==selected:continue
                    phrase=text if language==selected else 'Do not open the door.'
                    if kind=='same_track_conflict' and language==selected:phrase='Keep the window closed.'
                    if kind=='same_track_recovers_negation' and language==selected:phrase='Never open the door.'
                    (tmp_path/f'{video_id}.{language}.json3').write_text(json.dumps({'events':[
                        {'tStartMs':1000,'dDurationMs':2000,'segs':[{'utf8':phrase}]}]}),encoding='utf-8')
            elif '--write-auto-subs' in command:
                save_srt(str(tmp_path/f'{video_id}.{selected}.srt'),[
                    Subtitle(1,'00:00:01,000','00:00:03,000',text)])
                if kind!='auto':
                    save_srt(str(tmp_path/f'{video_id}.en-orig.srt'),[
                        Subtitle(1,'00:00:01,000','00:00:03,000','Do not open the door.')])
        def poll(self):return 0
        def wait(self,timeout=None):return 0
    monkeypatch.setattr('web.downloads.subprocess.Popen',Process)
    artifacts=run_download('https://www.youtube.com/watch?v='+video_id,str(tmp_path),
        download_video=False,download_thumbnail=False)
    report=json.loads(Path(artifacts['source_preflight_report']).read_text(encoding='utf-8'))
    json_command=next(command for command in commands if '--sub-format' in command
        and command[command.index('--sub-format')+1]=='json3')
    assert json_command[json_command.index('--sub-lang')+1]==selected
    assert report['selected_track']==selected
    if kind=='missing_matching_json':
        assert report['status']=='ready_without_word_timing'
        assert 'youtube_en_json3' not in artifacts
        assert report['coverage_verification']=='unavailable'
    else:
        assert Path(artifacts['youtube_en_json3']).name==f'{video_id}.{selected}.json3'
        if kind=='same_track_conflict':assert report['status']=='review_required'
        else:
            assert report['status']=='ready'
            assert report['conflicts']==[]
            expected='Never open the door.' if kind=='same_track_recovers_negation' else text
            assert [s.text for s in parse_srt(artifacts['youtube_source'])]==[expected]
    assert (tmp_path/f'{video_id}.en-orig.json3').is_file()
