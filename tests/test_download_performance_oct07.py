import json
from pathlib import Path

import pytest

from web.downloads import (_build_resilience_args, _dedupe_subtitle_variants,
                           _try_range_with_fallback, validate_fragment_concurrency)
from web.range_media import RangeMediaError


@pytest.mark.parametrize("value", [True, False, 0, 9, 1.5, "3", None])
def test_fragment_option_rejects_unbounded_or_noninteger(value):
    with pytest.raises(ValueError):
        validate_fragment_concurrency(value)


@pytest.mark.parametrize("value", range(1, 9))
def test_fragment_concurrency_supported_native_fragment_option(value):
    args = _build_resilience_args(value)
    if value > 1:
        assert args[args.index("--concurrent-fragments") + 1] == str(value)
    else:
        assert "--concurrent-fragments" not in args


def test_only_byte_identical_source_variant_removed(tmp_path):
    keep = tmp_path / "abcdefghijk.en.srt"
    duplicate = tmp_path / "abcdefghijk.en-auto.srt"
    original = tmp_path / "abcdefghijk.en-orig.srt"
    keep.write_bytes(b"Oh")
    duplicate.write_bytes(b"Oh")
    original.write_bytes(b"Oh\nShe's here")
    _dedupe_subtitle_variants(tmp_path, "abcdefghijk", "en", keep)
    assert keep.exists() and original.exists()
    assert not duplicate.exists()


def test_unsupported_range_falls_back_once_with_safe_reason(tmp_path, monkeypatch):
    def fail(*a, **kw):
        raise RangeMediaError("range_not_supported")
    monkeypatch.setattr("web.range_media.try_download_range_clip", fail)
    receipt = tmp_path / "fallback.json"
    assert _try_range_with_fallback({}, fallback_receipt=receipt) is None
    saved = json.loads(receipt.read_text())
    assert saved["permanent_range_unsupported"] is True
    assert saved["capability_cached"] is False
    assert "http" not in receipt.read_text() and "Cookie" not in receipt.read_text()


def test_transient_range_failure_is_not_cached(tmp_path, monkeypatch):
    def fail(*a, **kw):
        raise RangeMediaError("range_network_failed")
    monkeypatch.setattr("web.range_media.try_download_range_clip", fail)
    receipt = tmp_path / "fallback.json"
    with pytest.raises(RangeMediaError):
        _try_range_with_fallback({}, fallback_receipt=receipt)
    assert not receipt.exists()
