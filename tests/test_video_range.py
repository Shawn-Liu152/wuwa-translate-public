import pytest
from pipeline.parser.srt_parser import Subtitle,parse_srt,save_srt
from pipeline.video_range import parse_time,normalize_range,resolve_range,crop_cues,section_args,write_range_srt,shift_srt_to_original

@pytest.mark.parametrize('text,expected',[('',0),('01:08:00',4080000),('68:00.125',4080125),('00:00:00.1',100)])
def test_parse_range_time(text,expected):
    assert parse_time(text)==expected

@pytest.mark.parametrize('text',['-01:00','01:60:00','00:60','1;exit','1:2','NaN','100:00:00'])
def test_reject_range_expression(text):
    with pytest.raises(ValueError):parse_time(text)

def test_blank_end_resolved_and_bounds():
    scope=normalize_range({'clip_start':'01:08:00','clip_end':''})
    assert scope['clip_end_ms'] is None
    assert resolve_range(scope,31804)['clip_end_ms']==31804000
    for values in ({'clip_start':'00:03','clip_end':'00:02'},{'clip_start':'00:10'}):
        with pytest.raises(ValueError):resolve_range(values,9)
    with pytest.raises(ValueError):resolve_range(scope,None)

@pytest.mark.parametrize('text',['Hello','日本語','한국어'])
def test_boundary_crop_preserves_source_and_export_timeline(tmp_path,text):
    cues=[Subtitle(7,'00:00:01,000','00:00:03,000',text),Subtitle(8,'00:00:05,000','00:00:07,000',text)]
    source=tmp_path/'full.srt';save_srt(str(source),cues);before=source.read_bytes()
    options={'clip_enabled':True,'clip_start_ms':2000,'clip_end_ms':6000}
    original=write_range_srt(source,tmp_path/'range.srt',options)
    zero=write_range_srt(source,tmp_path/'clip.srt',options,zero_based=True)
    assert [(c.start,c.end) for c in parse_srt(str(original))]==[('00:00:02,000','00:00:03,000'),('00:00:05,000','00:00:06,000')]
    assert [(c.start,c.end) for c in parse_srt(str(zero))]==[('00:00:00,000','00:00:01,000'),('00:00:03,000','00:00:04,000')]
    assert source.read_bytes()==before
    assert [c.id for c in parse_srt(str(zero))]==[1,2]
    shift_srt_to_original(zero,2000)
    assert zero.read_bytes()==original.read_bytes()

def test_no_captions_and_numeric_section(tmp_path):
    source=tmp_path/'source.srt';source.write_text('1\n00:00:00,000 --> 00:00:01,000\nHello\n',encoding='utf-8')
    with pytest.raises(ValueError,match='没有可用字幕'):
        write_range_srt(source,tmp_path/'range.srt',{'clip_start':'00:05'})
    assert section_args({'clip_start':'01:08:00'})==['--download-sections','*4080.000-inf','--force-keyframes-at-cuts']
    assert section_args({})==[]
