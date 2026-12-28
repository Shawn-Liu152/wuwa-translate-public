"""Regression & verification tests for q55.1 speed + quality + review-fix optimizations."""
from __future__ import annotations

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import shutil
import subprocess
import tempfile
import threading
import time
import unittest

from pipeline.batch_scheduler import run_dynamic_batches
from pipeline.candidates import EnglishCandidate
from pipeline.media_segments import concat_segments, split_by_size
from pipeline.parser.srt_parser import Subtitle, parse_srt, save_srt
from pipeline.risk_queue import (
    AUTOMATIC_REVIEW_REASONS,
    MANUAL_REVIEW_REASONS,
    TRIAGE_REQUIRED_HUMAN_REASONS,
    build_risk_queue,
)
from pipeline.translate.llm import OpenAICompatibleTranslator, _clear_preflight_cache
from pipeline.translate.semantic_review import semantic_review_signals
from pipeline.video_range import crop_cues, write_range_srt
from web import range_media
from web.performance_options import PERFORMANCE_DEFAULTS, normalize_performance_options
from web.range_media import ClosedRangeCache, HttpMediaSource, _Control


class TestOptimizationQ55(unittest.TestCase):
    def test_performance_options_defaults_comparable_and_ui_bounds_aligned(self):
        self.assertEqual(PERFORMANCE_DEFAULTS["translation_parallelism"], 3)
        self.assertEqual(PERFORMANCE_DEFAULTS["fragment_concurrency"], 3)
        opts = normalize_performance_options({"translation_parallelism": 6}, strict=True)
        self.assertEqual(opts["translation_parallelism"], 6)
        opts_max = normalize_performance_options({"translation_parallelism": 8}, strict=True)
        self.assertEqual(opts_max["translation_parallelism"], 8)
        with self.assertRaises(ValueError):
            normalize_performance_options({"translation_parallelism": 9}, strict=True)
        with self.assertRaises(ValueError):
            normalize_performance_options({"translation_parallelism": True}, strict=True)

        root = Path(__file__).resolve().parents[1]
        html = (root / "web" / "index.html").read_text(encoding="utf-8")
        app_js = (root / "web" / "static" / "app.js").read_text(encoding="utf-8")
        self.assertEqual(
            html.count('<label>翻译并发<input name="translation_parallelism" type="number" min="1" max="8" value="3"></label>'),
            2,
        )
        self.assertIn(
            '<label>翻译并发<input name="translation_parallelism" type="number" min="1" max="8" value="${escapeHtml(values.translation_parallelism)}"></label>',
            app_js,
        )

        metrics = {}
        completed = []
        run_dynamic_batches(
            range(12), lambda index, _: (time.sleep(0.03), index)[1], completed.append,
            max_workers=6, check_cancel=lambda: None, metrics=metrics,
        )
        self.assertEqual(sorted(completed), list(range(12)))
        self.assertEqual(metrics["peak_inflight"], 6)

    def test_llm_preflight_cache_skips_duplicate_probe(self):
        _clear_preflight_cache()
        calls = []

        class StubTranslator(OpenAICompatibleTranslator):
            def _request_api(self, prompt, **kwargs):
                calls.append((self.api_key, self.model, kwargs.get("_force_thinking_disabled")))
                return ("OK", 5, 2)

        t1 = StubTranslator(api_key="key-alpha", model="deepseek-flash", base_url="https://api.example.com/v1")
        t1.preflight()
        self.assertEqual(len(calls), 1)
        self.assertTrue(t1._thinking_disabled_effective)

        t2 = StubTranslator(api_key="key-alpha", model="deepseek-flash", base_url="https://api.example.com/v1")
        t2.preflight()
        self.assertEqual(len(calls), 1)
        self.assertTrue(t2._thinking_disabled_effective)

        t3 = StubTranslator(api_key="key-beta", model="deepseek-flash", base_url="https://api.example.com/v1")
        t3.preflight()
        self.assertEqual(len(calls), 2)
        _clear_preflight_cache()

    def test_video_range_real_q54_mino_timestamps_preserves_text_and_audits(self):
        """Real q54 Mino event 335: 'you?' ends at 431520 (next onset), cut at 431400.

        Must NOT amputate 'Who are' into a broken half-sentence 'you? Dude, ...';
        must preserve canonical text and emit review_required boundary audit receipt.
        """
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "full.srt"
            target = root / "range.srt"
            bindings = root / "full.words.json"
            cues = [
                Subtitle(1, "00:07:09,680", "00:07:13,500", "Who are you? Dude, you get to see more"),
                Subtitle(2, "00:07:14,000", "00:07:16,500", "That looks insane"),
            ]
            save_srt(str(source), cues)
            bindings.write_text(json.dumps({
                "schema_version": 1,
                "events": [
                    {
                        "event_index": 335,
                        "start_ms": 429680,
                        "end_ms": 433500,
                        "text": "Who are you? Dude, you get to see more",
                        "words": [
                            {"text": "Who", "start_ms": 429680, "end_ms": 429840},
                            {"text": " are", "start_ms": 429840, "end_ms": 430080},
                            {"text": " you?", "start_ms": 430080, "end_ms": 431520},
                            {"text": " Dude,", "start_ms": 431520, "end_ms": 432000},
                            {"text": " you get to see more", "start_ms": 432000, "end_ms": 433500},
                        ],
                    }
                ],
            }), encoding="utf-8")

            write_range_srt(
                source, target,
                {"clip_enabled": True, "clip_start_ms": 431400, "clip_end_ms": 436600},
                word_bindings_path=bindings,
            )
            out = parse_srt(str(target))
            self.assertEqual(len(out), 2)
            self.assertEqual(out[0].text, "Who are you? Dude, you get to see more")
            self.assertEqual(out[1].text, "That looks insane")

            audit_path = target.with_name(target.name + ".boundary-audit.json")
            self.assertTrue(audit_path.is_file())
            audit = json.loads(audit_path.read_text(encoding="utf-8"))
            self.assertEqual(audit["status"], "review_required")
            self.assertEqual(len(audit["boundary_cues"]), 1)
            bc = audit["boundary_cues"][0]
            self.assertEqual(bc["event_index"], 335)
            self.assertEqual([w["text"].strip() for w in bc["before_start_words"]], ["Who", "are"])
            self.assertEqual([w["text"].strip() for w in bc["straddling_start_words"]], ["you?"])

    def test_video_range_fallback_without_word_bindings(self):
        cues = [Subtitle(1, "00:00:01,000", "00:00:03,000", "Hello world")]
        cropped = crop_cues(cues, 2000, 3000)
        self.assertEqual(len(cropped), 1)
        self.assertEqual(cropped[0].text, "Hello world")

    def test_new_semantic_signals_require_human_review_and_respect_counterexamples(self):
        for reason in ("exclusive_scope_added", "ungrounded_title_added", "question_mood_dropped"):
            self.assertIn(reason, MANUAL_REVIEW_REASONS)
            self.assertIn(reason, TRIAGE_REQUIRED_HUMAN_REASONS)
            self.assertNotIn(reason, AUTOMATIC_REVIEW_REASONS)

        # Verify full build_risk_queue sets review_required=True and severity='required'
        cases = [
            ("It is honed for more.", "它被磨砺，只为成就更多。", "exclusive_scope_added"),
            ("Look at that guillosh effect", "看看那个《杀戮都市》特效", "ungrounded_title_added"),
            ("Are you sure about this?", "你很确定这件事。", "question_mood_dropped"),
        ]
        for source_text, zh_text, expected_reason in cases:
            cand = EnglishCandidate(
                key="k1", start="00:00:00,000", end="00:00:02,000",
                capcut_en=source_text, whisper_en=source_text, source="capcut", flags=[],
            )
            risks = build_risk_queue([cand], [Subtitle(1, cand.start, cand.end, zh_text)])
            self.assertEqual(len(risks), 1)
            self.assertIn(expected_reason, risks[0].reasons)
            self.assertTrue(risks[0].review_required)
            self.assertEqual(risks[0].severity, "medium")
            self.assertNotEqual(risks[0].severity, "advisory")

        # Valid counterexamples must NOT false-positive
        self.assertEqual(semantic_review_signals("It is honed only for more.", "它被磨砺，只为成就更多。", "en"), [])
        self.assertEqual(semantic_review_signals("It is honed for more.", "它被磨砺以求更多。", "en"), [])
        self.assertEqual(semantic_review_signals("I love Wuthering Waves!", "我超爱《鸣潮》！", "en"), [])
        self.assertEqual(semantic_review_signals("Are you sure about this?", "你确定吗", "en"), [])

        # Bracketed noise command regression (test_risk_queue.py::test_noise_command_is_advisory_and_does_not_force_review)
        noise_cand = EnglishCandidate(
            key="noise", start="00:00:00,000", end="00:00:03,000",
            capcut_en="[beep] Did you hear that?", whisper_en="[beep] Did you hear that?",
            source="capcut", flags=[],
        )
        noise_risks = build_risk_queue([noise_cand], [Subtitle(1, noise_cand.start, noise_cand.end, "我们现在应该离开")])
        self.assertEqual(len(noise_risks), 1)
        self.assertEqual(noise_risks[0].reasons, ["noise_command"])
        self.assertFalse(noise_risks[0].review_required)

    def test_closed_range_cache_concurrent_set_cookie_never_leaks(self):
        """Concurrent requests on shared pooled httpx.Client must never persist or replay Set-Cookie."""
        block_size = range_media.BLOCK_BYTES
        total_size = block_size * 3
        received_cookies = []
        cookie_sent_event = threading.Event()

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                received_cookies.append(self.headers.get("Cookie"))
                rng = self.headers.get("Range", "")
                start_s, end_s = rng.removeprefix("bytes=").split("-")
                a, b = int(start_s), int(end_s)
                if a == 0:
                    self.send_response(206)
                    self.send_header("Set-Cookie", "leaked_session=secret123; Path=/")
                    self.send_header("Content-Range", f"bytes {a}-{b}/{total_size}")
                    self.send_header("Content-Length", str(b - a + 1))
                    self.end_headers()
                    self.wfile.write(b"A" * (b - a + 1))
                    cookie_sent_event.set()
                else:
                    cookie_sent_event.wait(timeout=2.0)
                    self.send_response(206)
                    self.send_header("Content-Range", f"bytes {a}-{b}/{total_size}")
                    self.send_header("Content-Length", str(b - a + 1))
                    self.end_headers()
                    self.wfile.write(b"B" * (b - a + 1))

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        t = threading.Thread(target=server.serve_forever, daemon=True)
        t.start()
        try:
            url = f"http://127.0.0.1:{server.server_port}/media.mp4"
            source = HttpMediaSource(name="video", format_id="137", url=url, filesize=total_size, headers={})
            control = _Control(None, None, total_size * 2)
            cache = ClosedRangeCache(source, control, workers=3, max_blocks=4, prefetch=0)
            try:
                results = {}
                threads = [
                    threading.Thread(target=lambda idx=i: results.__setitem__(idx, cache.get(idx)))
                    for i in (0, 1, 2)
                ]
                for th in threads:
                    th.start()
                for th in threads:
                    th.join(timeout=5.0)
                self.assertEqual(len(results), 3)
                self.assertEqual(len(cache._client.cookies), 0)
            finally:
                cache.close()
            self.assertTrue(cache._client.is_closed)
            self.assertEqual(received_cookies, [None, None, None])
        finally:
            server.shutdown()
            server.server_close()

    def test_closed_range_cache_stream_signature_compatible_with_legacy_doubles(self):
        """Legacy test doubles implement stream(self, method, url, headers) without timeout kwarg."""
        class LegacyResponse:
            status_code = 206
            def __init__(self, headers):
                a, b = map(int, headers["Range"].removeprefix("bytes=").split("-"))
                self.length = b - a + 1
                self.headers = {"content-range": f"bytes {a}-{b}/{range_media.BLOCK_BYTES}", "content-length": str(self.length)}
            def __enter__(self): return self
            def __exit__(self, *args): pass
            def iter_bytes(self, chunk_size=65536):
                yield b"z" * self.length

        class LegacyClient:
            def __init__(self, **kwargs):
                self.cookies = range_media.httpx.Cookies()
            def stream(self, method, url, headers):
                return LegacyResponse(headers)
            def close(self):
                pass

        orig_client = range_media.httpx.Client
        range_media.httpx.Client = LegacyClient
        try:
            source = HttpMediaSource(name="video", format_id="137", url="https://r1.test/v", filesize=range_media.BLOCK_BYTES, headers={})
            control = _Control(None, None, range_media.BLOCK_BYTES * 2)
            cache = ClosedRangeCache(source, control, workers=1, max_blocks=2, prefetch=0)
            try:
                data = cache.get(0)
                self.assertEqual(len(data), range_media.BLOCK_BYTES)
            finally:
                cache.close()
        finally:
            range_media.httpx.Client = orig_client

    def test_ffmpeg_single_segment_concat_and_single_part_split_passthrough(self):
        ffmpeg = shutil.which("ffmpeg")
        ffprobe = shutil.which("ffprobe")
        if not (ffmpeg and ffprobe):
            self.skipTest("ffmpeg/ffprobe unavailable")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            seg = root / "seg01.mp4"
            subprocess.run([
                ffmpeg, "-hide_banner", "-loglevel", "error", "-y",
                "-f", "lavfi", "-i", "testsrc=size=320x180:rate=30:duration=2",
                "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000:duration=2",
                "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
                "-g", "60", "-bf", "2", "-c:a", "aac", "-b:a", "128k", "-ar", "48000", "-ac", "2",
                "-movflags", "+faststart", str(seg),
            ], check=True)

            out_concat = root / "final.mp4"
            concat_receipt = concat_segments([seg], out_concat, ffmpeg_path=ffmpeg, ffprobe_path=ffprobe)
            self.assertTrue(out_concat.is_file())
            self.assertEqual(concat_receipt["method"], "single_segment_passthrough")
            self.assertLess(concat_receipt["elapsed_seconds"], 1.0)
            self.assertEqual(out_concat.read_bytes(), seg.read_bytes())

            parts_dir = root / "parts"
            split_receipt = split_by_size(
                out_concat, parts_dir, max_bytes=16_000_000_000,
                ffmpeg_path=ffmpeg, ffprobe_path=ffprobe,
            )
            self.assertTrue(split_receipt["completed"])
            self.assertEqual(len(split_receipt["parts"]), 1)
            part_file = parts_dir / split_receipt["parts"][0]["file"]
            self.assertEqual(part_file.read_bytes(), out_concat.read_bytes())


if __name__ == "__main__":
    unittest.main()
