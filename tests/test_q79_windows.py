from pathlib import Path
import sys
from types import SimpleNamespace as NS
from threading import Event
import wave

import pytest

from pipeline.tools import whisper_transcribe as wt


def piece(text, a, b, prob=.97):
    return NS(text=text, words=[NS(start=a, end=b, word=text, probability=prob)],
              avg_logprob=-.13, no_speech_prob=.01, start=a, end=b)


def checked(segments, language="ja", enabled=True):
    return list(wt._checked_segments(segments, object(), "sample.wav", language, 3, enabled))


def test_gap_has_to_follow_stall_and_share_anchor(monkeypatch):
    def decode(model, path, language, beam, start, end):
        calls.append((start, end))
        if start == 10:
            return [piece("今日は朝から",0,2),piece("港に行って",2,5),
                    piece("船に乗りました",5,8)]
        return [piece("次へ進みます",0,2),piece("街を歩いて",2,5),
                piece("お茶を飲みます",5,7),piece("また会いましょう",7,10)]

    a = piece("今日は朝から",10,18)
    b = piece("次へ進みます",18,20)
    c = piece("また明日",28,30)
    calls = []
    monkeypatch.setattr(wt, "_window_decode", decode)
    assert checked([b,c]) == [(b,None),(c,None)]
    assert checked([a,b,c], enabled=False) == [(a,None),(b,None),(c,None)]
    assert not calls
    last = piece("最後の確認",31,41)
    results = checked([a,b,c,last])
    assert calls == [(10,18),(18,28)]
    assert [row for row, _ in results] == [a,b,c,last]
    assert results[0][1]["window_review"] == "stalled"
    assert "[12.00–15.00s] 港に行って" in results[0][1]["alternative"]
    assert results[1][1] is None
    assert results[2][1]["window_review"] == "preceding_gap"
    assert "[20.00–23.00s] 街を歩いて" in results[2][1]["alternative"]
    assert "次へ進みます" not in results[2][1]["alternative"]
    assert results[-1][1]["window_review"] == "uncertain"
    b.text = "別の発話です"
    assert not wt._gap_evidence(b,28,object(),"sample.wav","ja",3)


def test_failed_window_keeps_original_and_marks_review(monkeypatch):
    def failure(*args):
        raise RuntimeError("unavailable")

    monkeypatch.setattr(wt, "_window_decode", failure)
    a = piece("長い時間の記録",10,21)
    assert checked([a]) == [(a, {"window_review": "uncertain"})]


@pytest.mark.parametrize("other, suspect", [
    ("Please close the door!", True), ("Freeze close the door.", False),
    ("Now open the door", False), ("close the door", False),
])
def test_onset_never_overwrites(monkeypatch, other, suspect):
    row = piece("Freeze close the door.", 3,5)
    row.words = [piece(t,3+i*.5,3.5+i*.5,.23 if not i else .99).words[0]
                 for i,t in enumerate(row.text.split())]
    monkeypatch.setattr(wt, "_window_decode", lambda *a: [piece(other,1,3)])
    (first,info),(second,note) = checked([row,row],language="en")
    assert first is row and second is row and note is None
    assert bool(info) == suspect
    if suspect:
        assert info["alternative"] == other and info["window_review"] == "disputed"


def test_bad_pcm_never_decodes(tmp_path):
    pytest.importorskip("numpy")
    f = tmp_path / "bad.wav"
    with wave.open(str(f),"wb") as out:
        out.setparams((2,2,16000,0,"NONE","not compressed"))
        out.writeframes(bytes(3200))
    assert not wt._window_decode(object(),f,"en",3,0,1)


@pytest.mark.parametrize("phase", ["normal","load","asr"])
def test_pcm_is_owned_until_load_and_inference_finish(tmp_path, monkeypatch, phase):
    started, load = Event(), Event()
    path = tmp_path / "owned" / "audio.wav"
    path.parent.mkdir()
    path.write_bytes(b"PCM")
    monkeypatch.setattr(wt, "_preflight_cuda_runtime", lambda: None)
    monkeypatch.setitem(sys.modules, "faster_whisper", NS(WhisperModel=object))
    def extract(*a):
        started.set()
        assert load.wait(3)
        return str(path)
    def build(*a):
        assert started.wait(3)
        load.set()
        if phase == "load":
            raise MemoryError
        return "loaded"
    def recognize(args, filename, windows, model=None):
        assert model == "loaded" and Path(filename).exists()
        if phase == "asr":
            raise MemoryError
    monkeypatch.setattr(wt,"extract_audio",extract)
    monkeypatch.setattr(wt,"_load_whisper_model",build)
    monkeypatch.setattr(wt,"_recognize",recognize)
    args = NS(input="original.mp4",model="large-v3",compute_type="float16")
    if phase == "normal":
        wt._overlapped_track(args)
    else:
        with pytest.raises(MemoryError):
            wt._overlapped_track(args)
    assert not path.exists()


@pytest.mark.parametrize("args", [["--no-vad"],["--no-vad","--confidence-json","meta","--start","1","--end","2"]])
def test_review_requires_sidecar_whole_track(monkeypatch, args):
    monkeypatch.setattr(sys, "argv", ["transcribe","file","--verify-windows",*args])
    with pytest.raises(SystemExit):
        wt.main()
