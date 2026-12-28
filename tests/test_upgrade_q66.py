"""Regression tests for q66 practical polish upgrades:
- WuWa 3.0 empirical ASR tricky terms (hard vs non-hard advisory entries)
- yt-dlp --no-update log spam suppression
- OpenAICompatibleTranslator._retry_wait real monotonic deadline bound
"""
import io
import json
from pathlib import Path

from pipeline.long_video import _add_fuzzy_name_hints
from pipeline.translate import llm as llm_module
from pipeline.translate.llm import OpenAICompatibleTranslator
from pipeline.translate.prompt_builder import PromptBuilder
from web import downloads


DATA_DIR = Path(__file__).resolve().parent.parent / "data"


def test_tricky_terms_json_has_unique_q66_wuwa30_entries():
    rows = json.loads((DATA_DIR / "tricky_terms.json").read_text(encoding="utf-8"))
    by_pattern = {}
    for row in rows:
        key = row["pattern"].casefold()
        assert key not in by_pattern, f"duplicate tricky_terms pattern: {row['pattern']}"
        by_pattern[key] = row

    expected_hard = {
        "lenai": "琳奈",
        "lunate": "琳奈",
        "cartia": "卡提希娅",
        "wua": "鸣潮",
        "weathering wave": "鸣潮",
        "weathering waves": "鸣潮",
        "asterits": "星声",
        "asterites": "星声",
    }
    for pattern, chinese in expected_hard.items():
        assert pattern in by_pattern
        assert by_pattern[pattern]["correct"] == chinese
        assert by_pattern[pattern].get("hard", True) is True

    for pattern, chinese in (("luke", "陆·赫斯"), ("len", "琳奈")):
        assert pattern in by_pattern
        assert by_pattern[pattern]["correct"] == chinese
        assert by_pattern[pattern]["hard"] is False


def test_prompt_builder_and_merged_terms_inject_hard_wuwa30_and_skip_advisory():
    builder = PromptBuilder(
        str(DATA_DIR / "prompt_template.txt"),
        support_data_dir=str(DATA_DIR),
    )
    sample = (
        "We have a lenai com showcase in Wua! "
        "I am saving asterits for Lunate and Cartia in Weathering Wave 3.0. "
        "Also Luke and Len got mentioned."
    )
    formatted = builder._format_tricky_terms(sample)
    for expected in (
        "Lenai → 琳奈",
        "Lunate → 琳奈",
        "Cartia → 卡提希娅",
        "Wua → 鸣潮",
        "Weathering Wave → 鸣潮",
        "Asterits → 星声",
    ):
        assert expected in formatted
    assert "Luke →" not in formatted
    assert "Len →" not in formatted

    merged = _add_fuzzy_name_hints(
        {},
        sample,
        game="wuthering_waves",
        data_dir=str(DATA_DIR),
        source_language="en",
    )
    assert merged["Lenai"] == "琳奈"
    assert merged["Lunate"] == "琳奈"
    assert merged["Cartia"] == "卡提希娅"
    assert merged["Wua"] == "鸣潮"
    assert merged["Weathering Wave"] == "鸣潮"
    assert merged["Asterits"] == "星声"
    assert "Luke" not in merged
    assert "Len" not in merged


def test_downloads_passes_no_update_to_yt_dlp(tmp_path, monkeypatch):
    commands = []
    output = tmp_path / "dl"

    class _FakeProc:
        def __init__(self, cmd, **_kw):
            commands.append(list(cmd))
            self.stdout = io.StringIO("[info] Writing video thumbnail\n")
            self.returncode = 0
            output.mkdir(exist_ok=True)
            (output / "Y9jXmDNEnIU.jpg").write_bytes(b"jpg")

        def wait(self, timeout=None):
            return 0

        def poll(self):
            return 0

    monkeypatch.setattr(downloads.subprocess, "Popen", _FakeProc)

    downloads.run_download(
        "https://www.youtube.com/watch?v=Y9jXmDNEnIU",
        str(output),
        download_video=False,
        download_subtitles=False,
        download_thumbnail=True,
    )

    assert commands, "expected at least one yt-dlp invocation"
    assert "--ignore-config" in commands[0]
    assert "--no-plugin-dirs" in commands[0]
    assert "--no-update" in commands[0]


def test_retry_wait_bounds_wall_time_under_slow_checks_and_keeps_mocked_sleep_fast(monkeypatch):
    # Case 1: Slow cancel_check / OS overshoot stretches each iteration to 0.6s.
    # A 2.0s retry wait must stop once wall-clock monotonic time hits deadline
    # instead of executing 40 x 0.6s = 24s.
    fake_now = [100.0]
    sleep_calls = []

    def fake_monotonic():
        return fake_now[0]

    def slow_sleep(dt):
        sleep_calls.append(dt)
        fake_now[0] += dt

    def slow_cancel_check():
        fake_now[0] += 0.6
        return False

    monkeypatch.setattr(llm_module.time, "monotonic", fake_monotonic)
    monkeypatch.setattr(llm_module.time, "sleep", slow_sleep)

    translator = OpenAICompatibleTranslator(
        api_key="test-key",
        model="deepseek-v4.1-flash",
        base_url="https://example.invalid/v1",
        cancel_check=slow_cancel_check,
    )
    translator._begin_request_observation()
    translator._retry_wait(2.0)
    elapsed = translator._call_stats_tls.observation["retry_wait_seconds"]
    assert len(sleep_calls) <= 4, f"overshoot stretched loop to {len(sleep_calls)} iterations"
    assert elapsed < 3.0, f"2.0s retry wait stretched to {elapsed:.2f}s"

    # Case 2: Frozen monotonic clock + no-op time.sleep (common unit-test pattern)
    # must still terminate cleanly after budget/0.05 iterations without hanging.
    sleep_calls_2 = []
    monkeypatch.setattr(llm_module.time, "monotonic", lambda: 500.0)
    monkeypatch.setattr(llm_module.time, "sleep", lambda dt: sleep_calls_2.append(dt))

    translator_fast = OpenAICompatibleTranslator(
        api_key="test-key",
        model="deepseek-v4.1-flash",
        base_url="https://example.invalid/v1",
        cancel_check=lambda: False,
    )
    translator_fast._begin_request_observation()
    translator_fast._retry_wait(0.2)
    assert len(sleep_calls_2) == 4
