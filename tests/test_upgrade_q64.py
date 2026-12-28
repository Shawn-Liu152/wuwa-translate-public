"""Regression tests for q64: Direction B (stateful 8-way + LPT scheduling) & Direction C (JA/KO semantic review & guidance)."""
from __future__ import annotations

import json
import threading
import time

from pipeline import long_video, main
from pipeline.config import Config
from pipeline.parser.srt_parser import parse_srt
from pipeline.translate.llm import TranslateResult
from tests.test_cancellation import _minimal_pipeline


def test_stateful_pipeline_unlocks_6_concurrent_workers(tmp_path, monkeypatch):
    assert Config.STATEFUL_MAX_CONCURRENT == 8
    source = tmp_path / "input.srt"
    output = tmp_path / "out.srt"
    manifest = tmp_path / "manifest.json"
    source.write_text(
        "\n\n".join(
            f"{i}\n00:00:{i:02d},000 --> 00:00:{i:02d},800\nSubtitle line number {i}."
            for i in range(1, 13)
        ),
        encoding="utf-8",
    )
    _minimal_pipeline(monkeypatch)
    barrier = threading.Barrier(6, timeout=3.0)
    active = 0
    peak = 0
    lock = threading.Lock()
    tripped = False

    class Translator:
        def translate(self, batch, **kwargs):
            nonlocal active, peak, tripped
            with lock:
                active += 1
                peak = max(peak, active)
                wait_now = not tripped
            if wait_now:
                try:
                    barrier.wait()
                except threading.BrokenBarrierError:
                    pass
                with lock:
                    tripped = True
            else:
                time.sleep(0.01)
            with lock:
                active -= 1
            return [TranslateResult(id=s.id, original=s.text, translated=f"译文{s.id}") for s in batch]

    monkeypatch.setattr(main, "create_translator", lambda **kw: Translator())
    rc = main.run_pipeline(
        str(source), str(output), model="test", api_key="key",
        batch_size=1, manifest_path=str(manifest), dedupe=False,
        term_anchor=True, translation_parallelism=6,
    )
    assert rc == 0
    assert peak == 6
    saved = json.loads(manifest.read_text(encoding="utf-8"))
    assert saved["metrics"]["parallelism"] == 6
    assert saved["metrics"]["queue"]["peak_inflight"] == 6


def test_round1_lpt_dispatches_heaviest_batches_first_and_preserves_order(tmp_path, monkeypatch):
    source = tmp_path / "skewed.srt"
    output = tmp_path / "out.srt"
    manifest = tmp_path / "manifest.json"
    # Batches 1..4 are tiny; batches 5 & 6 at the tail are much heavier
    lines = [
        "Hi.",
        "Yes.",
        "No.",
        "Okay.",
        "This is a substantially longer reaction line describing everything happening on screen right now!" * 3,
        "Another very heavy dialogue line with lots of lore commentary and excited narration from the streamer!" * 4,
    ]
    source.write_text(
        "\n\n".join(
            f"{i}\n00:00:{i:02d},000 --> 00:00:{i:02d},900\n{txt}"
            for i, txt in enumerate(lines, 1)
        ),
        encoding="utf-8",
    )
    _minimal_pipeline(monkeypatch)
    dispatch_order = []
    lock = threading.Lock()

    class Translator:
        def translate(self, batch, **kwargs):
            with lock:
                dispatch_order.append(batch[0].id)
            time.sleep(0.02)
            return [TranslateResult(id=s.id, original=s.text, translated=f"译文{s.id}") for s in batch]

    monkeypatch.setattr(main, "create_translator", lambda **kw: Translator())
    rc = main.run_pipeline(
        str(source), str(output), model="test", api_key="key",
        batch_size=1, manifest_path=str(manifest), dedupe=False,
        translation_parallelism=2,
    )
    assert rc == 0
    # Heaviest batches (6 and 5) must be dispatched in the first wave!
    assert set(dispatch_order[:2]) == {5, 6}
    # Final SRT must stay strictly in original order 1..6
    rendered = parse_srt(str(output))
    assert [sub.id for sub in rendered] == [1, 2, 3, 4, 5, 6]
    assert [sub.text for sub in rendered] == [f"译文{i}" for i in range(1, 7)]

    # With batch_ready_callback (segmented mode), chronological order is preserved for early segment encoding
    dispatch_order.clear()
    manifest_seg = tmp_path / "manifest_seg.json"
    output_seg = tmp_path / "out_seg.srt"
    rc_seg = main.run_pipeline(
        str(source), str(output_seg), model="test", api_key="key",
        batch_size=1, manifest_path=str(manifest_seg), dedupe=False,
        translation_parallelism=2, batch_ready_callback=lambda payload: None,
    )
    assert rc_seg == 0
    assert set(dispatch_order[:2]) == {1, 2}


def test_round2_lpt_dispatches_heaviest_risk_batch_first(tmp_path, monkeypatch):
    # Create 22 items -> with ROUND_TWO_BATCH_SIZE=8, 3 batches: batch 0 (short), batch 1 (short), batch 2 (very long)
    items = []
    for i in range(1, 23):
        is_heavy = i > 16
        en = ("Very detailed long source sentence for Round 2 LPT verification " * 12) if is_heavy else "Short line."
        items.append({
            "key": f"k-{i}",
            "subtitle_id": i,
            "english": en,
            "source_text": en,
            "translated": "很长的中文草稿译文测试" * 8 if is_heavy else "短译文",
            "reasons": ["semantic_check"],
            "review_required": True,
        })

    dispatched = []
    lock = threading.Lock()

    def fake_serial(batch, *args, **kwargs):
        with lock:
            dispatched.append(batch[0]["subtitle_id"])
        time.sleep(0.02)
        return {
            int(row["subtitle_id"]): {
                "id": int(row["subtitle_id"]),
                "decision": "keep",
                "text": row["translated"],
                "confidence": 0.9,
                "reason": "ok",
            }
            for row in batch
        }

    class DummyTranslator:
        def preflight(self):
            pass
        def close(self):
            pass

    monkeypatch.setattr(long_video, "create_translator", lambda **kw: DummyTranslator())
    monkeypatch.setattr(long_video, "_round_two_serial", fake_serial)
    decisions = long_video._round_two(items, "test-model", "key", "wuwa")
    assert len(decisions) == 22
    # Batch 2 (starting at subtitle_id 17) is heaviest -> dispatched in the first wave of 2 workers!
    assert 17 in dispatched[:2]


def test_q64_ja_and_ko_epistemic_hedge_ungrounded_character_and_guidance(monkeypatch):
    from pipeline.candidates import SourceCandidate
    from pipeline.parser.srt_parser import Subtitle
    from pipeline.risk_queue import build_risk_queue, triage_risk_item
    from pipeline.translate.semantic_guidance import source_semantic_guidance

    monkeypatch.setattr(Config, "RISK_TRUST_KEEP_SCOPE", "all")
    wl = {"entities": frozenset(), "false_positive_words": frozenset()}

    # 1. Japanese speaker uncertainty dropped vs preserved + counterexample (知らない人)
    ja_u = SourceCandidate(
        "ja-u1", "00:00:10,000", "00:00:14,000",
        primary_evidence="なんだろう、よくわからないけどすごい演出だね！",
        canonical_source_text="なんだろう、よくわからないけどすごい演出だね！",
    )
    r_ja_bad = build_risk_queue([ja_u], [Subtitle(1, ja_u.start, ja_u.end, "这是什么，好厉害的演出啊！")], source_language="ja")
    assert len(r_ja_bad) == 1 and "epistemic_hedge_dropped" in r_ja_bad[0].reasons
    assert r_ja_bad[0].review_required is True
    assert triage_risk_item({**r_ja_bad[0].to_dict(), "round2_decision": "keep", "round2_confidence": 1.0}, wl)[0] is False
    r_ja_ok = build_risk_queue([ja_u], [Subtitle(1, ja_u.start, ja_u.end, "这是啥，我也不太懂，但演出好厉害！")], source_language="ja")
    assert all("epistemic_hedge_dropped" not in r.reasons for r in r_ja_ok)

    # Counterexample: 知らない人 ("stranger") must NOT trigger epistemic_hedge_dropped
    ja_stranger = SourceCandidate(
        "ja-s1", "00:00:15,000", "00:00:18,000",
        primary_evidence="知らない人が急に話しかけてきた。",
        canonical_source_text="知らない人が急に話しかけてきた。",
    )
    r_ja_stranger = build_risk_queue([ja_stranger], [Subtitle(1, ja_stranger.start, ja_stranger.end, "有个陌生人突然上来搭话。")], source_language="ja")
    assert all("epistemic_hedge_dropped" not in r.reasons for r in r_ja_stranger)

    # 2. Korean speaker uncertainty dropped vs preserved + counterexample (모르는 사람)
    ko_u = SourceCandidate(
        "ko-u1", "00:00:20,000", "00:00:24,000",
        primary_evidence="잘 모르겠는데 그냥 애니메이션 효과인가?",
        canonical_source_text="잘 모르겠는데 그냥 애니메이션 효과인가?",
    )
    r_ko_bad = build_risk_queue([ko_u], [Subtitle(1, ko_u.start, ko_u.end, "只是动画特效吗？")], source_language="ko")
    assert len(r_ko_bad) == 1 and "epistemic_hedge_dropped" in r_ko_bad[0].reasons
    assert r_ko_bad[0].review_required is True
    assert triage_risk_item({**r_ko_bad[0].to_dict(), "round2_decision": "keep", "round2_confidence": 1.0}, wl)[0] is False
    r_ko_ok = build_risk_queue([ko_u], [Subtitle(1, ko_u.start, ko_u.end, "我也说不准，可能只是动画特效吧？")], source_language="ko")
    assert all("epistemic_hedge_dropped" not in r.reasons for r in r_ko_ok)

    ko_stranger = SourceCandidate(
        "ko-s1", "00:00:25,000", "00:00:28,000",
        primary_evidence="모르는 사람이 갑자기 말을 걸었어요.",
        canonical_source_text="모르는 사람이 갑자기 말을 걸었어요.",
    )
    r_ko_stranger = build_risk_queue([ko_stranger], [Subtitle(1, ko_stranger.start, ko_stranger.end, "有个陌生人突然跟我搭话了。")], source_language="ko")
    assert all("epistemic_hedge_dropped" not in r.reasons for r in r_ko_stranger)

    # 3. JA & KO ungrounded character addition vs context-grounded mention in preceding cue
    ja_persons = {"リンネー": "琳奈"}
    ja_ungrounded = SourceCandidate(
        "ja-c1", "00:01:00,000", "00:01:03,000",
        primary_evidence="うわ、動きめっちゃ速い！",
        canonical_source_text="うわ、動きめっちゃ速い！",
    )
    r_ja_char_bad = build_risk_queue(
        [ja_ungrounded],
        [Subtitle(1, ja_ungrounded.start, ja_ungrounded.end, "哇，琳奈动作好快！")],
        person_glossary=ja_persons,
        source_language="ja",
    )
    assert len(r_ja_char_bad) == 1 and "ungrounded_character_added" in r_ja_char_bad[0].reasons
    assert triage_risk_item({**r_ja_char_bad[0].to_dict(), "round2_decision": "keep", "round2_confidence": 1.0}, wl)[0] is False

    ja_prev = SourceCandidate(
        "ja-c0", "00:00:57,000", "00:01:00,000",
        primary_evidence="見て、リンネーが来たよ！",
        canonical_source_text="見て、リンネーが来たよ！",
    )
    r_ja_char_ctx = build_risk_queue(
        [ja_prev, ja_ungrounded],
        [
            Subtitle(1, ja_prev.start, ja_prev.end, "快看，琳奈来了！"),
            Subtitle(2, ja_ungrounded.start, ja_ungrounded.end, "哇，琳奈动作好快！"),
        ],
        person_glossary=ja_persons,
        source_language="ja",
    )
    c1_risk = next((r for r in r_ja_char_ctx if r.key == "ja-c1"), None)
    assert c1_risk is not None and "ungrounded_character_added" not in c1_risk.reasons

    ko_persons = {"린네": "琳奈"}
    ko_ungrounded = SourceCandidate(
        "ko-c1", "00:01:10,000", "00:01:13,000",
        primary_evidence="와, 움직임 진짜 빠르다!",
        canonical_source_text="와, 움직임 진짜 빠르다!",
    )
    r_ko_char_bad = build_risk_queue(
        [ko_ungrounded],
        [Subtitle(1, ko_ungrounded.start, ko_ungrounded.end, "哇，琳奈动作真快！")],
        person_glossary=ko_persons,
        source_language="ko",
    )
    assert len(r_ko_char_bad) == 1 and "ungrounded_character_added" in r_ko_char_bad[0].reasons
    assert triage_risk_item({**r_ko_char_bad[0].to_dict(), "round2_decision": "keep", "round2_confidence": 1.0}, wl)[0] is False

    # 4. JA & KO source_semantic_guidance emits uncertainty note on matching cues and stays silent on neutral/counterexample cues
    assert any("不确定" in n["explanation"] for n in source_semantic_guidance("よくわからないけどすごい。", "ja"))
    assert source_semantic_guidance("知らない人が来た。", "ja") == []
    assert any("不确定" in n["explanation"] for n in source_semantic_guidance("확실하지 않아요.", "ko"))
    assert source_semantic_guidance("모르는 사람이 왔어요.", "ko") == []
