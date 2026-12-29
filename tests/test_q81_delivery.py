from pathlib import Path
import threading
import pytest

from pipeline.display_cues import _balanced_break
from pipeline.parser.srt_parser import Subtitle
from pipeline.translate.prompt_builder import PromptBuilder
from web import downloads
from web.jobs import JobManager
from tests.test_web_api import api_client


@pytest.mark.parametrize("term", ["‘荒野之中的文明’", '"荒野之中的文明"', "“荒野之中的文明”",
                                  "哀莫西什", "v4.1.2", "『蓝白立绘』"])
def test_no_split(term):
    source = "接下来请大家注意，看看" + term + "这次发布的新角色预告"
    result = _balanced_break(source, ("哀莫西什",))
    assert term in result and result.replace("\n", "") == source
    assert len(result.splitlines()) == 2 and min(map(len,result.splitlines())) >= 6


def test_job_hints_reach_prompt_only_when_matched():
    builder = PromptBuilder(str(Path(__file__).parents[1]/"data/prompt_template.txt"))
    ctx = {"video_context":"鸣潮新版本", "job_glossary_overrides":{"Amethyst":"哀莫西什", "Rose":"不应命中"}}
    cues = [Subtitle(1,"00:00:00,000","00:00:01,000","Amethyst has roses")]
    base = builder.build(cues)
    text = builder.build(cues, global_context=ctx)
    assert "鸣潮新版本" in text and "哀莫西什" in text and "不应命中" not in text
    assert builder.build(cues) == base and "任务参考" not in base


def test_options_isolation_and_cover_generation(api_client, monkeypatch):
    client, manager, root = api_client
    form = {"url":"https://youtu.be/abcdefghijk", "reference_strategy":"youtube"}
    hints = {"video_context":"新版本", "job_glossary_overrides":'{"Amethyst":"哀莫西什"}'}
    assert client.post("/api/jobs/from-url", data={**form,"job_glossary_overrides":"[]"}).status_code == 422
    ident = client.post("/api/jobs/from-url", data={**form, **hints}).json()["id"]
    job = manager._load(ident)
    assert job["options"]["video_context"] == "新版本"
    assert job["options"]["job_glossary_overrides"] == {"Amethyst":"哀莫西什"}
    other = client.post("/api/jobs/from-url", data=form).json()["id"]
    assert "video_context" not in manager._load(other)["options"]
    def deliver(url, where, proxy, publish):
        publish("abcdefghijk", b"image")
    monkeypatch.setattr(downloads, "request_cover", deliver)
    manager._queue_cover(job, job["generation"] + 1)
    assert not manager._load(ident)["artifacts"]
    manager._queue_cover(job, job["generation"])
    saved = manager._load(ident)["artifacts"]
    assert Path(saved["youtube_thumbnail"]).read_bytes() == b"image"
    assert saved["thumbnail"] == saved["youtube_thumbnail"]
    monkeypatch.setattr(downloads, "request_cover", lambda *a: 1/0)
    manager._queue_cover(manager._load(other), 0)
    assert not manager._load(other)["artifacts"]


def test_thumbnail_does_not_block_or_replace(tmp_path, monkeypatch):
    started, release, done = (threading.Event() for _ in range(3))
    def fetch(*args):
        started.set()
        assert release.wait(3)
        return b"offline"
    monkeypatch.setattr(downloads, "_cover_bytes", fetch)
    downloads.request_cover("https://youtu.be/abcdefghijk", tmp_path,
                            publish=lambda i, data: done.set())
    assert started.wait(1) and not done.is_set()
    release.set()
    assert done.wait(1)
    first = downloads._publish_cover(tmp_path, "abcdefghijk", b"first")
    with pytest.raises(FileExistsError):
        downloads._publish_cover(tmp_path, "abcdefghijk", b"second")
    assert first.read_bytes() == b"first" and len(list(tmp_path.iterdir())) == 1


def test_manual_source_does_not_inherit_word_binding():
    job = {"inputs":{"capcut_en":"a", "whisper_en":"b"},
           "artifacts":{"youtube_source":"a","empty_secondary_source":"b"},
           "source_preflight":{"segmentation":"word-v1"}}
    assert JobManager._youtube_source_flags(job) == {"youtube_single_source":True,"word_segmentation":"word-v1"}
    job["inputs"]["capcut_en"] = "manual"
    assert JobManager._youtube_source_flags(job) == {}

