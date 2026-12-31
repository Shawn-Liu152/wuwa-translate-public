import json
import pytest

from pipeline.preprocess.source_reconstruction import reconstruct_sources
from pipeline.preprocess.source_arbitration import ArbitratedUnit
from pipeline.translate.llm import OpenAICompatibleTranslator, LLMTransientError


def run(tmp_path, translator):
    key = "probe"
    unit = ArbitratedUnit(key, 0, 2010, "ko", "다음 이야기는?", "다른 이야기",
                          source_conflict=True, source_confidence=0.2)
    dest = tmp_path / "trace.json"
    reconstruct_sources({key: unit}, [], source_language="ko", translator=translator,
                        trace_path=str(dest), data_dir=str(tmp_path))
    return json.loads(dest.read_text(encoding="utf8"))["entries"][0]


def test_real_probe_method_and_no_retry_on_refusal(tmp_path):
    class Fake:
        ready = False

        def preflight(self):
            self.ready = True

        def _request_api(self, *args, **kwargs):
            assert self.ready
            raise LLMTransientError("never-record-me", status_code=429)
    fake = Fake()
    row = run(tmp_path, fake)
    assert fake.ready and row["error_category"] == "rate_limited"
    assert row["http_status"] == 429 and row["acceptance"] == "unresolved"
    assert "never-record-me" not in str(row)


class Reply:
    status_code = 200

    def __init__(self, reason, visible, refusal):
        self.choice = dict(finish_reason=reason, delta=dict(content=visible, refusal=refusal,
                                                           reasoning_content="private"))
        self.choice["message"] = self.choice["delta"]

    def iter_lines(self):
        yield "data: " + json.dumps({"choices": [self.choice]})
        yield "data: [DONE]"

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


@pytest.mark.parametrize("stream", [True, False])
@pytest.mark.parametrize("finish,body,refusal,category", [
    ("length", "", "", "reasoning_limit"),
    ("length", "partial", "", "truncated"),
    ("content_filter", "", "", "content_filter"),
    ("stop", "", "refused", "refusal"),
    ("opaque-secret", "", "", "empty_response"),
])
def test_error_boundary(tmp_path, monkeypatch, stream, finish, body, refusal, category):
    t = OpenAICompatibleTranslator(api_key="test", model="stub", base_url="https://example.invalid/v1")
    monkeypatch.setattr(t, "preflight", lambda: None)
    monkeypatch.setattr(t, "_retry_wait", lambda delay: None)
    called = []
    def post(*args, **kw):
        called.append(1)
        return Reply(finish, body, refusal)
    monkeypatch.setattr(t, "_post", post)
    if not stream:
        monkeypatch.setattr(t, "_consume_sse", t._consume_json)
        monkeypatch.setattr(t, "_read_body", lambda r: json.dumps({"choices":[r.choice]}))
    try:
        row = run(tmp_path, t)
    finally:
        t.close()
    assert row["error_category"] == category
    assert row["finish_reason"] == (None if finish == "opaque-secret" else finish)
    assert row["http_status"] == 200
    assert row["transport_attempts"] == len(called) == (3 if category == "empty_response" else 1)
    assert not row["applied"] and not row["reconstructed_text"]
    assert "private" not in str(row) and "opaque-secret" not in str(row)
