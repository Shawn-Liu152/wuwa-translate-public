"""Regression tests for q65: live entity/hallucination/Wua noise reduction and domestic LLM proxy bypass."""
from __future__ import annotations

import contextlib
from types import SimpleNamespace

import pytest

import pipeline.config as config_module
from pipeline.entity_resolution import resolve_entity_candidates
from pipeline.preprocess.source_arbitration import (
    ArbitratedUnit,
    ArbitrationKnowledge,
    detect_hallucinated_entities,
)
from pipeline.translate.llm import OpenAICompatibleTranslator
from pipeline.translate.provider_protocol import is_domestic_direct_llm_host
from pipeline.translate.semantic_review import semantic_review_signals


@pytest.mark.parametrize("text", [
    "Cuz I think I am.",
    "It comes out on Christmas.",
    "Merry Christmas if you guys aren't going to be there.",
    "Speaking of rollerblades, I love her rollerblades.",
    "Eyes. My eyes, dude.",
    ">> Airbrushing thing.",
    "Whatever that is, I'm gonna have to figure out how to trigger it.",
    "Unless this is like a whole separate thing.",
    "Skin care. That's nice.",
])
def test_q65_live_ordinary_words_not_flagged_as_unknown_entities(text):
    unknowns = [
        item["surface"]
        for item in resolve_entity_candidates(text, {}, source_language="en")
        if item.get("classification") == "possible_entity"
    ]
    assert unknowns == [], f"Unexpected unknown_entity on {text!r}: {unknowns}"


@pytest.mark.parametrize("text,expected", [
    ("Cartia, you know, the short queens.", "Cartia"),
    ("I don't know if Len is going to be one of them.", "Len"),
    ("Also, Luke got announced properly.", "Luke"),
    ("I need to work on saving up my asterits for Lunate.", "Lunate"),
    ("Cobalt Veil arrived.", "Cobalt Veil"),
])
def test_q65_real_unknown_names_and_asr_variants_still_flagged(text, expected):
    unknowns = [
        item["surface"]
        for item in resolve_entity_candidates(text, {}, source_language="en")
        if item.get("classification") == "possible_entity"
    ]
    assert expected in unknowns


def test_q65_hallucinated_entity_skips_colloquial_interrogatives_but_catches_real_inventions():
    knowledge = ArbitrationKnowledge(source_to_target={}, known_target_terms=set())

    def unit(en: str) -> ArbitratedUnit:
        return ArbitratedUnit(
            key="k", start_ms=0, end_ms=1000, source_language="en",
            primary_evidence=en, secondary_evidence="", canonical_source_text=en,
            source_decision="canonical_english", source_confidence=1.0,
            source_conflict=False, unknown_entities=[],
        )

    # Real live false positives from f178fabadb75 must be clean
    assert detect_hallucinated_entities("它们叫什么来着？", unit(">> What are they called again?"), knowledge) == []
    assert detect_hallucinated_entities("使用这个技能吧。", unit("Use this skill."), knowledge) == []
    assert detect_hallucinated_entities("你来自哪里？", unit("Where are you from?"), knowledge) == []
    # Real transliterations & invented proper names must STILL be caught
    assert "卡提亚" in detect_hallucinated_entities("卡提亚太强了。", unit("Cartia is strong."), knowledge)
    assert "阿瓦隆" in detect_hallucinated_entities("他们前往阿瓦隆。", unit("They head out."), knowledge)
    assert "泽尔卡恩" in detect_hallucinated_entities("泽尔卡恩的力量太强了。", unit("Power is huge."), knowledge)


def test_q65_wua_and_weathering_wave_ground_mingchao_title_without_loosening_unrelated_titles():
    assert semantic_review_signals(
        "I started to like the girls in Wua that are taller.",
        "我开始喜欢《鸣潮》里那些比较高的女孩了。",
        "en",
    ) == []
    assert semantic_review_signals(
        "Weathering Wave 3.0 comes out on Christmas.",
        "《鸣潮》3.0在圣诞节上线。",
        "en",
    ) == []
    unrelated = semantic_review_signals(
        "This art style looks really good.",
        "《赛博朋克》的画风真好看。",
        "en",
    )
    assert any(sig["reason"] == "ungrounded_title_added" for sig in unrelated)


@pytest.mark.parametrize("url,expected", [
    ("https://ws-5j0c6ih2nifqde0y.cn-beijing.maas.aliyuncs.com/compatible-mode/v1", True),
    ("https://dashscope.aliyuncs.com/compatible-mode/v1", True),
    ("https://api.deepseek.com/v1", True),
    ("https://open.bigmodel.cn/api/paas/v4", True),
    ("https://ark.cn-beijing.volces.com/api/v3", True),
    ("https://api.moonshot.cn/v1", True),
    ("https://api.siliconflow.cn/v1", True),
    # Overseas, international, loopback, or spoofed hostnames must NEVER bypass proxy
    ("https://dashscope-intl.aliyuncs.com/compatible-mode/v1", False),
    ("https://opencode.ai/zen/go/v1", False),
    ("https://api.openai.com/v1", False),
    ("https://api.example.com/v1", False),
    ("https://maas.aliyuncs.com.attacker.example/v1", False),
    ("http://127.0.0.1:8000/v1", False),
])
def test_q65_domestic_direct_host_classification(url, expected):
    assert is_domestic_direct_llm_host(url) is expected


def test_q65_translator_bypasses_proxy_for_domestic_host_and_honors_override(monkeypatch):
    seen_kwargs = []

    class FakeClient:
        def __init__(self, **kwargs):
            seen_kwargs.append(kwargs)

        def stream(self, *args, **kwargs):
            return contextlib.nullcontext(SimpleNamespace(
                status_code=200,
                iter_lines=lambda: iter(['data: {"choices":[{"delta":{"content":"OK"}}]}', "data: [DONE]"]),
                close=lambda: None,
            ))

        def close(self):
            pass

    fake_httpx = SimpleNamespace(
        Client=FakeClient,
        Timeout=lambda *a, **kw: None,
        ConnectError=OSError,
        TimeoutException=TimeoutError,
    )

    # 1. Domestic Aliyun MaaS endpoint bypasses proxy by default
    t_cn = OpenAICompatibleTranslator(
        api_key="k", model="deepseek-v4.1-flash",
        base_url="https://ws-5j0c6ih2nifqde0y.cn-beijing.maas.aliyuncs.com/compatible-mode/v1",
        proxy="http://127.0.0.1:7890",
        disable_thinking="off",
    )
    try:
        assert t_cn.proxy == "http://127.0.0.1:7890"
        with t_cn._post(fake_httpx, t_cn.base_url + "/chat/completions", {}, {}, stream=True):
            pass
        assert "proxy" not in seen_kwargs[-1]
    finally:
        t_cn.close()

    # 2. Overseas endpoint preserves configured proxy
    t_intl = OpenAICompatibleTranslator(
        api_key="k", model="deepseek-v4-flash",
        base_url="https://opencode.ai/zen/go/v1",
        proxy="http://127.0.0.1:7890",
        disable_thinking="off",
    )
    try:
        with t_intl._post(fake_httpx, t_intl.base_url + "/chat/completions", {}, {}, stream=True):
            pass
        assert seen_kwargs[-1].get("proxy") == "http://127.0.0.1:7890"
    finally:
        t_intl.close()

    # 3. Setting pipeline.config.Config.LLM_PROXY_BYPASS_DOMESTIC = False forces proxy even on domestic endpoint
    monkeypatch.setattr(config_module.Config, "LLM_PROXY_BYPASS_DOMESTIC", False)
    t_cn_forced = OpenAICompatibleTranslator(
        api_key="k", model="deepseek-v4.1-flash",
        base_url="https://api.deepseek.com/v1",
        proxy="http://127.0.0.1:7890",
        disable_thinking="off",
    )
    try:
        with t_cn_forced._post(fake_httpx, t_cn_forced.base_url + "/chat/completions", {}, {}, stream=True):
            pass
        assert seen_kwargs[-1].get("proxy") == "http://127.0.0.1:7890"
    finally:
        t_cn_forced.close()
