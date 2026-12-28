"""Offline q31 display regressions; copy into the isolated candidate's tests."""
import pytest

from pipeline.display_cues import _split_text, redistribute_translation
from pipeline.parser.srt_parser import Subtitle, timestamp_to_ms
from pipeline.preprocess.music import MusicDetector, strip_music_annotations


ADVENTURE = "据说只要抵达星球核心就能实现愿望，于是这对意想不到的搭档开启了一场奇妙的地下冒险！"


def test_q31_chinese_boundary_keeps_connective_and_modifier():
    pieces = _split_text(ADVENTURE, 6)
    assert "".join(pieces).encode("utf-8") == ADVENTURE.encode("utf-8")
    assert len(pieces) > 1
    assert any("于是" in piece for piece in pieces), pieces
    assert any("意想不到" in piece for piece in pieces), pieces
    assert not any(piece.startswith("的") for piece in pieces), pieces
    assert not any(piece.endswith("于") for piece in pieces), pieces


def test_q31_display_split_preserves_input_bytes_and_time_window():
    cue = Subtitle(17, "00:00:10,000", "00:00:34,000", ADVENTURE)
    original = (cue.id, cue.start, cue.end, cue.text.encode("utf-8"))
    spans = [
        {"start": f"00:00:{start:02d},000", "end": f"00:00:{start + 4:02d},000"}
        for start in range(10, 34, 4)
    ]
    result = redistribute_translation(cue, spans, target_chars=8)
    assert "".join(item.text for item in result).encode("utf-8") == original[3]
    assert (cue.id, cue.start, cue.end, cue.text.encode("utf-8")) == original
    assert result[0].start == cue.start
    assert result[-1].end == cue.end
    assert all(timestamp_to_ms(item.start) < timestamp_to_ms(item.end) for item in result)
    assert all(left.end == right.start for left, right in zip(result, result[1:]))
    assert any("于是" in item.text for item in result)


@pytest.mark.parametrize("text,desired,protected", [
    ("这是把斯特赖德之门剪开", 2, "斯特赖德"),
    ("现在介绍3.1版本以及2.4.1版本的新内容给大家", 3, "2.4.1"),
    ("请访问https://example.com/a.b?q=3.1查看完整说明以及后续内容", 4,
     "https://example.com/a.b?q=3.1"),
])
def test_q31_existing_protected_display_units(text, desired, protected):
    pieces = _split_text(text, desired)
    assert "".join(pieces) == text
    assert any(protected in piece for piece in pieces)


@pytest.mark.parametrize("label", [
    "music intensifies", "music ends", "spirited drum music",
    "音乐结束", "激昂的鼓点音乐",
])
@pytest.mark.parametrize("wrapper", [("[", "]"), ("（", "）"), ("【", "】")])
def test_q31_new_sound_labels_removed_only_as_annotations(label, wrapper):
    annotation = wrapper[0] + label + wrapper[1]
    assert strip_music_annotations(annotation) == ""
    assert strip_music_annotations("继续走 " + annotation + " 别停下！") == "继续走 别停下！"
    assert strip_music_annotations("继续走 " + annotation + " 别停下！").encode() == "继续走 别停下！".encode()


@pytest.mark.parametrize("text", [
    "The music intensifies when the hero arrives.",
    "I think the music ends too soon.",
    "I love spirited drum music.",
    "音乐结束以后我们继续聊天。",
    "我喜欢激昂的鼓点音乐。",
    "他说[music ends too soon]让我听完。",
    "请保留[未知声音描述]和[任务目标]。",
    "我觉得[这段音乐很好听]。",
])
def test_q31_music_discussion_and_unknown_brackets_are_preserved(text):
    assert strip_music_annotations(text).encode("utf-8") == text.encode("utf-8")


@pytest.mark.parametrize("label", ["[音楽]", "[拍手]", "[음악]", "[박수]", "[웃음]", "♪"])
def test_q31_existing_japanese_korean_and_symbol_labels(label):
    assert strip_music_annotations(label) == ""
    assert strip_music_annotations("继续 " + label + " 说话") == "继续 说话"


def test_q31_detector_uses_same_rules_without_production_data(tmp_path):
    markers = tmp_path / "music.txt"
    markers.write_text("[Music]\n[音楽]\n[음악]\n", encoding="utf-8")
    detector = MusicDetector(str(markers))
    assert detector.is_pure_music("[music intensifies]")
    assert detector.strip_markers("走吧 [music ends]") == "走吧"
    assert not detector.is_pure_music("我喜欢激昂的鼓点音乐。")
