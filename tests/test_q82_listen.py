from pathlib import Path

import pytest

from pipeline.parser.srt_parser import Subtitle, ms_to_timestamp
from pipeline.preprocess.english_asr import english_alerts
from pipeline.local_transcribe import listening_windows, listening_comparisons


def cue(i, text):
    return Subtitle(i, ms_to_timestamp(i*3000), ms_to_timestamp(i*3000+2000), text)


@pytest.mark.parametrize("text", ["They shouldn’thappen.", "a c�rrupt word", "she’sgoing home",
                                  "we were to the of the people", "they are take the relic"])
def test_unseen_generic(text):
    assert english_alerts([cue(1,text)], profile="generic")


@pytest.mark.parametrize("text", ["I've been to the park.", "It's raining, isn't it?", "They’re all here.",
                                  "in terms of law", "we got Shona a present", "The title is Play the Game.",
                                  "All we do is play the game.", "The name is O’Connell."])
def test_controls(text):
    assert not english_alerts([cue(1,text)], profile="generic")


def test_name_variant_is_task_local():
    src = [cue(i, "I saw Zeloria.") for i in range(3)] + [cue(3,"I saw Zeloriah.")]
    assert [a["source_span"] for a in english_alerts(src,profile="generic")] == ["Zeloriah"]
    assert not english_alerts(src[-1:],profile="generic")


def test_domain_ablation():
    source = [cue(1,"first got Shona"),cue(2,"Rovo"),cue(3,"they aren'athed")]
    assert len(english_alerts(source)) == 3
    assert len(english_alerts(source,profile="generic")) == 1
    with pytest.raises(ValueError):
        english_alerts(source,profile="unknown")


def item(i, start, end, text="raw source"):
    return {"key":str(i), "start":ms_to_timestamp(start),"end":ms_to_timestamp(end),
            "source_text":"normalized", "needs_audio_evidence":True, "review_required":True,
            "semantic_evidence":[{"reason":"asr_context_unverified","youtube_text":text,
                                  "source_span":"source","start_ms":start,"end_ms":end}]}


def test_hard_cap_and_merge():
    risks = [item(i,i*12000,i*12000+5000) for i in range(60)]
    windows = listening_windows(risks)
    assert 0 < len(windows) <= 15
    assert sum(w.end_ms-w.start_ms for w in windows)<=90000
    assert len(listening_windows([item(i,i*8000,i*8000+10) for i in range(50)]))==15
    assert not listening_windows([item(1,0,120000)])
    assert not listening_windows([item(1,100,200)],media_offset_ms=4000)
    merged, = listening_windows([item(1,2000,3500),item(2,4800,5900)],media_offset_ms=1500,media_end_ms=6300)
    assert (merged.start_ms,merged.end_ms,merged.keys)==(1500,6300,("1","2"))


def test_word_remap_and_no_neighbour_leak():
    selected = [item(1,2000,3500),item(2,4800,5900)]
    window, = listening_windows(selected,media_offset_ms=1500)
    records = listening_comparisons(window, {x["key"]:x for x in selected},
              [[10,100,"padding"],[600,1350,"first"],[3400,4000,"second"]])
    assert records["1"]["whisper_text"]=="first"
    assert records["1"]["words"][0]["start_ms"]==2100
    assert records["2"]["whisper_text"]=="second"
    assert records["1"]["youtube_text"]=="raw source"
    assert records["1"]["diff"] and "accepted" not in records["1"]
    assert listening_comparisons(window,{x["key"]:x for x in selected},[])["1"]["status"]=="empty"



def test_once_per_task_and_clip_coordinates(tmp_path,monkeypatch):
    import json
    from pipeline import long_video as lv
    from pipeline.risk_queue_store import (save_generated_risks, save_round2_results,
        load_round2_results, merge_risk_views)
    video = tmp_path/"input.mp4"
    video.write_bytes(b"test")
    risks,results = tmp_path/"risks.json",tmp_path/"results.json"
    generated = [dict(item(1,11500,13000),reasons=["asr_context_unverified"])]
    save_generated_risks(risks,generated)
    snapshot = risks.read_bytes()
    save_round2_results(results,[])
    calls=[]
    def child(cmd, cancel):
        req=Path(cmd[-1])
        assert json.loads(req.read_text())==[[0,4000]]
        calls.append(req)
        req.with_name("observations.json").write_text(json.dumps({"windows":[
            {"start":0,"end":4000,"words":[[10,20,"pad"],[1540,2450,"word"]]}]}))
        return 0
    monkeypatch.setattr(lv,"_run_cancellable",child)
    def listen():
        lv._collect_local_evidence(str(video),str(risks),str(results),str(tmp_path/"audio"),
                                   "medium",include_keys=set(),media_offset_ms=10000,
                                   media_end_ms=14000,youtube_single_source=True)
        auto = load_round2_results(str(results))["items"]
        card, = merge_risk_views(generated,auto,whitelist={"entities":set(),"false_positive_words":set()})
        assert card["review_required"] and card["state"]=="review" and not card["auto_resolved"]
        return card
    first=listen()
    assert first["listening_evidence"]["words"][0]["start_ms"]==11540
    assert first["local_evidence_text"]=="word"
    assert listen()==first and len(calls)==1
    video.write_bytes(b"changed")
    assert listen()["local_evidence_text"]=="" and len(calls)==1
    assert risks.read_bytes()==snapshot


@pytest.mark.parametrize("error", ["native","bad_output","truncated","launch"])
def test_failed_worker_preserves_review(tmp_path,error):
    from pipeline.listening import collect
    video=tmp_path/"input"
    video.write_bytes(b"v")
    results={}
    def fail(cmd,cancel):
        if error=="native":
            return 0xC0000005
        if error=="launch":
            raise OSError("unavailable")
        file=Path(cmd[-1]).with_name("observations.json")
        file.write_text('{"windows":[]}' if error=="truncated" else "!")
        return 0
    collect(video,tmp_path/"evidence",[item(1,1500,2100)],results,set(),fail,None)
    assert results["1"]["state"]=="review"
    assert results["1"]["local_error"] and not results["1"]["local_evidence_text"]


def test_cancel_before_dispatch(tmp_path):
    from pipeline.listening import collect
    from pipeline.pipeline_manifest import PipelineCancelled
    with pytest.raises(PipelineCancelled):
        collect(tmp_path/"video",tmp_path,[item(1,0,800)],{},set(),None,lambda:True)
    assert not list(tmp_path.iterdir())


def test_unsafe_vad_is_not_loaded(monkeypatch):
    from pipeline.tools import listen_windows as worker
    from types import SimpleNamespace
    monkeypatch.setattr(worker.sys,"platform","win32")
    stub=SimpleNamespace(_portable_vad_installed=lambda:True, _select_vad_runtime=lambda:True,
                         _vad_import_safe=lambda:False)
    assert not worker.vad_available(stub)
    stub._vad_import_safe=lambda:True
    assert worker.vad_available(stub)
    stub._select_vad_runtime=lambda:False
    assert not worker.vad_available(stub)


def test_worker_rejects_unbounded_plan(tmp_path):
    from pipeline.tools.listen_windows import execute
    video=tmp_path/"input"
    video.write_bytes(b"test")
    for windows in ([], [[0,60000],[61000,120000]], [[0,3000],[2000,5000]], [[0,1.5]]):
        with pytest.raises(ValueError):
            execute(video,windows,tmp_path/"out")


def test_cancellation_after_worker_never_publishes(tmp_path):
    from pipeline.listening import collect
    from pipeline.pipeline_manifest import PipelineCancelled
    video = tmp_path/"input"
    video.write_bytes(b"test")
    done = []
    def cancel(cmd, check):
        done.append(True)
        return 0
    results={}
    with pytest.raises(PipelineCancelled):
        collect(video,tmp_path/"obs",[item(1,1500,2100)],results,set(),cancel,lambda:bool(done))
    assert not results and not (tmp_path/"obs"/"listening-v1.json").exists()
    collect(video,tmp_path/"obs",[item(1,1500,2100)],results,set(),cancel,None)
    assert len(done)==1 and results["1"]["listening_evidence"]["status"]=="prior_attempt_unverified"


def test_no_window_no_model(tmp_path):
    from pipeline.listening import collect
    collect(tmp_path/"input", tmp_path, [dict(item(1,0,500),needs_audio_evidence=False)],
            {},set(),lambda *args:pytest.fail("unexpected worker"),None)
    assert not list(tmp_path.iterdir())
