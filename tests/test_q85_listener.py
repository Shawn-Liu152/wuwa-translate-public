import json
from pathlib import Path
import threading
import time
import pytest

from pipeline import listening
from pipeline.pipeline_manifest import PipelineCancelled


@pytest.mark.parametrize("exit_code", [0, 3])
def test_preload_waits_for_claimed_plan_and_never_duplicates(tmp_path, exit_code):
    launched = threading.Event()
    attempts = []

    def run(command, cancelled):
        assert command[-1] == "--warm"
        path = Path(command[-2])
        attempts.append(path)
        assert not path.exists()
        launched.set()
        while not path.exists() and not cancelled():
            time.sleep(.005)
        if not exit_code:
            assert json.loads(path.read_text()) == [[100, 450]]
            path.with_name("observations.json").write_text(
                '{"windows":[{"start":100,"end":450}]}', encoding="utf8")
        return exit_code

    with listening.prepare_listener("movie", tmp_path, run, True) as warm:
        assert launched.wait(3)
        result = listening._observe("movie", [[100, 450]], tmp_path, run, None, warm)
    assert result["status"] == ("worker_failed" if exit_code else "complete")
    assert len(attempts) == 1 and not attempts[0].parent.exists()


def test_cancel_before_dispatch_and_existing_claim(tmp_path):
    closed = threading.Event()

    def run(command, cancelled):
        while not cancelled():
            time.sleep(.005)
        closed.set()
        return 1

    with pytest.raises(PipelineCancelled):
        with listening.prepare_listener("movie", tmp_path, run, True) as warm:
            listening._observe("movie", [[5, 9]], tmp_path, run, lambda: True, warm)
    assert closed.is_set()
    (tmp_path/"listening-v1.started").touch()
    with listening.prepare_listener("movie", tmp_path, run, True) as warm:
        assert warm is None


def test_failed_preload_before_dispatch_uses_cold_path_once(tmp_path):
    calls = []

    def run(command, cancelled):
        calls.append(command)
        return 1

    with listening.prepare_listener("movie", tmp_path, run, True) as warm:
        assert warm[1].result(timeout=3) == 1
        result = listening._observe("movie", [[5, 9]], tmp_path, run, None, warm)
    assert result["status"] == "worker_failed"
    assert len(calls) == 2 and calls[0][-1] == "--warm" and calls[1][-1] != "--warm"
