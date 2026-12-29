import json
import subprocess
from pathlib import Path

import pytest
from pipeline import subtitle_burner as b


@pytest.mark.parametrize("name", ["av1", "hevc", "h264", "vp9"])
def test_probe_cache_cancel(name,monkeypatch):
    calls=[]
    def probe(*args):
        calls.append(args)
        return True
    with b._DECODER_LOCK:
        b._DECODER_PROBES.clear()
    monkeypatch.setattr(b,"_try_decoder",probe)
    assert b.probe_decoder("mock",name)
    assert b.probe_decoder("mock",name)
    assert len(calls)==1
    with pytest.raises(b.BurnError):
        b.probe_decoder("mock",name,cancel_check=lambda:True)
    assert not b.probe_decoder("mock","bad")


@pytest.mark.parametrize("reason",["av1_cuvid init failure","cannot load nvcuvid.dll",
                                     "Error initializing decoder", "Failed to initialize decoder", "CUDA device setup failed"])
def test_decode_guard(reason):
    assert b.decoder_startup_failure(reason,0.99)
    assert not b.decoder_startup_failure(reason,1.0)
    assert not b.decoder_startup_failure("Invalid data found when processing input",0)


@pytest.mark.parametrize("late,available",[(False,True),(True,True),(False,False)])
def test_real_fallback_order(tmp_path,monkeypatch,late,available):
    source,sub,font,out=[tmp_path/x for x in ["v.mp4","z.srt","f.ttf","o.mp4"]]
    source.write_bytes(b"video")
    sub.write_text("1\n00:00:00,000 --> 00:00:00,900\n测试\n",encoding="utf8")
    font.write_bytes(b"font")
    monkeypatch.setattr(b,"check_burn_capability",lambda:b.BurnCapability(
        True,None,None,"ffmpeg","ffprobe",b.FontChoice("test",font)))
    monkeypatch.setattr(b,"_probe_video",lambda *a:(1280,720,2.0))
    monkeypatch.setattr(b,"_decode_profile",lambda *a:dict(codec_name="av1",pix_fmt="yuv420p",
                                                           avg_frame_rate="60/1",r_frame_rate="60/1"))
    monkeypatch.setattr(b,"probe_decoder",lambda *a,**kw:available)
    monkeypatch.setattr(b,"select_encoder",lambda *a,**kw:b.EncoderChoice("h264_nvenc",True))
    cmds=[]
    def render(cmd,**kwargs):
        cmds.append(cmd)
        if "av1_cuvid" in cmd:
            assert cmd.index("av1_cuvid")<cmd.index("-i")
            assert not any("hwdownload" in v for v in cmd)
            kwargs["diagnostics"].append(dict(stderr="nvcuvid init failed",completed_seconds=2 if late else 0))
            return 1
        (kwargs["cwd"]/"output.tmp.mp4").write_bytes(b"valid")
        return 0
    monkeypatch.setattr(b,"_run_ffmpeg",render)
    def burn():
        return b.burn_subtitles(b.BurnRequest(source,sub,out,hardware_decode=True),storage_check=lambda _:None)
    if late:
        with pytest.raises(b.BurnError): burn()
        assert len(cmds)==1 and not out.exists()
    else:
        assert burn().encoder=="h264_nvenc"
        assert len(cmds)==1+int(available)
        assert "av1_cuvid" not in cmds[-1] and "-hwaccel" not in cmds[-1]

