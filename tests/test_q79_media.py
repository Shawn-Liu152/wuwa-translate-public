import json
from types import SimpleNamespace

import pytest

from pipeline import subtitle_burner as b


def test_filters_reuse_positive_only_and_invalidate_after_replacement(tmp_path, monkeypatch):
    ff = tmp_path / "ffmpeg.exe"
    ff.write_bytes(b"first")
    results = iter(["", " ... ass V->V", ""])
    calls = []

    def run(*args, **kwargs):
        calls.append(True)
        return SimpleNamespace(stdout=next(results), stderr="", returncode=0)

    monkeypatch.setattr(b.subprocess, "run", run)
    monkeypatch.setattr(b, "find_chinese_font", lambda: object())
    check = lambda: b.check_burn_capability(str(ff), "ffprobe")
    assert not check().available
    assert check().available
    assert check().available
    assert len(calls) == 2
    monkeypatch.setattr(b, "find_chinese_font", lambda: None)
    assert check().error_code == "font_missing"
    ff.write_bytes(b"new executable")
    assert check().error_code == "libass_missing"


@pytest.mark.parametrize("defect", ["audio_gap", "nan", "wrong_size", "missing_video", "missing_audio", "early_end", "zero_height"])
def test_combined_probe_rejects_bad_streams(monkeypatch, defect):
    streams = [dict(codec_type="video", width=640, height=360, start_time=0, duration=8),
               dict(codec_type="audio", start_time=0, duration=8)]
    if defect == "audio_gap":
        streams[1]["start_time"] = 2
    elif defect == "nan":
        streams[1]["duration"] = "nan"
    elif defect == "early_end":
        streams[0]["duration"] = 6
    elif defect == "wrong_size":
        streams[0]["width"] = 320
    elif defect == "zero_height":
        streams[0]["height"] = 0
    else:
        streams.pop(int(defect == "missing_audio"))
    monkeypatch.setattr(b.subprocess, "run", lambda *a, **kw: SimpleNamespace(
        stdout=json.dumps(dict(streams=streams)), returncode=0))
    with pytest.raises(b.BurnError):
        b._validate_trim_media("probe", "file", b.MediaTrim(0, 8), 640, 360, output=True)
    if defect != "wrong_size":
        with pytest.raises(b.BurnError):
            b._validate_trim_media("probe", "file", b.MediaTrim(0, 8), None, None, output=False)


def test_combined_probe_supplies_dimensions(monkeypatch):
    streams = [dict(codec_type="video", width=640, height=360, start_time=0, duration=12),
               dict(codec_type="audio", start_time=0, duration=12)]
    monkeypatch.setattr(b.subprocess, "run", lambda *a, **kw: SimpleNamespace(
        stdout=json.dumps(dict(streams=streams)), returncode=0))
    assert b._validate_trim_media("probe", "file", b.MediaTrim(3, 8), None, None, output=False) == (640, 360)
