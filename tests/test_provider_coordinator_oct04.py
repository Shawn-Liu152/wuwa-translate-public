"""Admission control and safe observation regressions; no provider is contacted."""
import json
import gc
import threading
import time
from datetime import datetime, timezone
from types import SimpleNamespace

import httpx
import pytest

from pipeline.provider_coordinator import (
    ProviderCoordinator, ProviderLimits, ReservationTooLarge,
    get_provider_coordinator, retry_after_seconds,
)
from pipeline.translate.llm import OpenAICompatibleTranslator, LLMTransientError, LLMAuthenticationError


def test_registry_shares_exact_endpoint_and_model_but_separates_others():
    first = get_provider_coordinator("https://provider-test.invalid/v1", "m1")
    assert first is get_provider_coordinator("https://provider-test.invalid/v1/", "m1")
    assert first is not get_provider_coordinator("https://provider-test.invalid/v1", "m2")
    assert first is not get_provider_coordinator("https://other-test.invalid/v1", "m1")
    assert first.limits.rpm == first.limits.tpm == 0
    lease = first.acquire(1000000)
    lease.finish("success")
    assert not first.events, "Unconfigured rate quotas must not infer token limits"


def test_registry_keeps_rate_and_failure_state_between_translators():
    endpoint, model = "https://retention-test.invalid/v1", "retention"
    first = get_provider_coordinator(endpoint, model)
    first.acquire().finish("transport_failure")
    first.acquire().finish("rate_limited", retry_after=.05)
    del first
    gc.collect()
    restored = get_provider_coordinator(endpoint, model)
    assert restored.failures == 1
    assert restored.rate_until > 0


def test_shared_concurrency_admission_and_release():
    coordinator = ProviderCoordinator(ProviderLimits(concurrency=2))
    first, second = coordinator.acquire(), coordinator.acquire()
    entered = threading.Event()
    done = []
    def worker():
        lease = coordinator.acquire()
        entered.set()
        done.append(lease)
    thread = threading.Thread(target=worker, daemon=True)
    thread.start()
    assert not entered.wait(.06)
    first.finish("success")
    assert entered.wait(1)
    assert coordinator.inflight == 2
    done[0].finish("success")
    second.finish("success")
    thread.join(1)
    assert coordinator.inflight == 0


def test_rpm_and_tpm_reservations_expire_and_actual_usage_reconciles():
    coordinator = ProviderCoordinator(ProviderLimits(rpm=2, tpm=100, window_seconds=.06))
    first = coordinator.acquire(80)
    first.finish("success", actual_tokens=10)
    second = coordinator.acquire(90)
    second.finish("success", actual_tokens=15)
    assert coordinator.reserved_tokens == 25
    started = time.monotonic()
    third = coordinator.acquire(80)
    assert time.monotonic() - started >= .035
    third.finish("success")
    assert coordinator.reserved_tokens == 80, "Missing usage cannot be refunded as zero"
    with pytest.raises(ReservationTooLarge):
        coordinator.acquire(101)


def test_429_cooldown_blocks_peers_and_cancel_wakes_wait():
    coordinator = ProviderCoordinator(ProviderLimits())
    coordinator.acquire().finish("rate_limited", retry_after=.06)
    started = time.monotonic()
    lease = coordinator.acquire()
    assert time.monotonic() - started >= .035
    lease.finish("success")
    coordinator.acquire().finish("rate_limited", retry_after=30)
    def stop():
        if time.monotonic() - started > .12:
            raise RuntimeError("local cancel")
    with pytest.raises(RuntimeError, match="local cancel"):
        coordinator.acquire(check_cancelled=stop)
    assert time.monotonic() - started < .5


def test_circuit_requires_real_failures_and_only_one_half_open_probe():
    coordinator = ProviderCoordinator(ProviderLimits(failure_threshold=2, circuit_seconds=.05))
    coordinator.acquire().finish("other")
    assert coordinator.failures == 0
    coordinator.acquire().finish("transport_failure")
    coordinator.acquire().finish("transport_failure")
    started = time.monotonic()
    probe = coordinator.acquire()
    assert probe.probe and time.monotonic() - started >= .025
    entered = threading.Event()
    leases = []
    def peer():
        lease = coordinator.acquire()
        leases.append(lease)
        entered.set()
    thread = threading.Thread(target=peer, daemon=True)
    thread.start()
    assert not entered.wait(.05)
    probe.finish("success")
    assert entered.wait(1)
    leases[0].finish("success")
    thread.join(1)
    assert coordinator.failures == 0 and coordinator.inflight == 0


def test_retry_after_seconds_and_http_date():
    now = datetime(2026, 10, 4, 0, 0, 0, tzinfo=timezone.utc)
    assert retry_after_seconds("1.5", now=now) == 1.5
    assert retry_after_seconds("Sun, 04 Oct 2026 00:00:10 GMT", now=now) == 10
    assert retry_after_seconds("-1", now=now) == 0
    for missing in (None, "bad", "nan", "inf"):
        assert retry_after_seconds(missing, now=now) is None


class Stream:
    def __init__(self, response):
        self.response = response
    def __enter__(self):
        return self.response
    def __exit__(self, *args):
        pass


def response(status=200, usage=None, headers=None):
    lines = [
        'data: {"choices":[{"delta":{"reasoning_content":"private reasoning"}}]}',
        'data: {"choices":[{"delta":{"content":"private answer"},"finish_reason":"stop"}]}',
    ]
    if usage is not None:
        lines.append("data: " + json.dumps({"usage": usage, "choices": []}))
    lines.append("data: [DONE]")
    return SimpleNamespace(status_code=status, headers=headers or {}, text="", iter_lines=lambda: iter(lines))


def translator(monkeypatch, responses):
    model = f"local-observation-{id(responses)}"
    client = OpenAICompatibleTranslator(api_key="private key", model=model,
        base_url="https://no-network.invalid/v1", disable_thinking="off")
    queue = iter(responses)
    monkeypatch.setattr(client, "_post", lambda *a, **kw: Stream(next(queue)))
    monkeypatch.setattr(client, "_retry_wait", lambda seconds: None)
    return client


def test_actual_usage_and_timings_are_safe_and_missing_usage_is_none(monkeypatch):
    usage = {"prompt_tokens": 100, "completion_tokens": 20,
             "completion_tokens_details": {"reasoning_tokens": 12},
             "prompt_tokens_details": {"cached_tokens": 0}}
    client = translator(monkeypatch, [response(usage=usage), response()])
    try:
        client._call_api("private prompt")
        stats = client.last_call_stats()
        assert stats["transport_attempts"] == stats["response_count"] == 1
        assert (stats["tokens_in"], stats["tokens_out"], stats["reasoning_tokens"], stats["cached_tokens"]) == (100, 20, 12, 0)
        assert stats["first_token_seconds"] is not None and stats["max_idle_seconds"] is not None
        assert stats["elapsed_seconds"] >= stats["first_token_seconds"] >= 0
        assert stats["first_visible_token_seconds"] >= stats["first_token_seconds"]
        assert not stats["usage_incomplete"]
        stats["usage_by_attempt"][0]["tokens_in"] = -999
        assert client.last_call_stats()["usage_by_attempt"][0]["tokens_in"] == 100
        assert all(secret not in json.dumps(stats) for secret in ("private prompt", "private key", "private answer", "private reasoning"))
        client._call_api("private prompt")
        missing = client.last_call_stats()
        assert all(missing[key] is None for key in ("tokens_in", "tokens_out", "reasoning_tokens", "cached_tokens"))
        assert missing["usage_incomplete"]
    finally:
        client.close()


def test_429_retry_after_is_shared_and_unknown_failed_usage_not_zero(monkeypatch):
    client = translator(monkeypatch, [response(429, headers={"Retry-After": ".06"}),
                                     response(usage={"prompt_tokens": 10, "completion_tokens": 2})])
    try:
        client._call_api("private prompt")
        stats = client.last_call_stats()
        assert stats["response_count"] == stats["transport_attempts"] == 2
        assert stats["coordinator_wait_seconds"] >= .03
        assert stats["tokens_in"] is None and stats["reported_tokens_in"] == 10
        assert stats["tokens_out"] is None and stats["reported_tokens_out"] == 2
        assert stats["usage_by_attempt"][0]["tokens_in"] is None
        assert client._provider_coordinator.failures == 0
    finally:
        client.close()


def test_only_actual_transport_failures_trip_circuit_and_no_hidden_retries(monkeypatch):
    client = translator(monkeypatch, [])
    client._provider_coordinator = ProviderCoordinator(ProviderLimits(failure_threshold=2, circuit_seconds=.04))
    calls = []
    def failure(*a, **kw):
        calls.append(1)
        raise httpx.ConnectError("private network text")
    monkeypatch.setattr(client, "_post", failure)
    try:
        with pytest.raises(LLMTransientError):
            client._request_api("private prompt", attempts=3)
        stats = client.last_call_stats()
        assert len(calls) == stats["transport_attempts"] == 3
        assert stats["response_count"] == 0 and stats["tokens_in"] is None
        assert stats["coordinator_wait_seconds"] >= .025
        assert client._provider_coordinator.failures == 3
        assert "private network text" not in json.dumps(stats)
    finally:
        client.close()


def test_authentication_failure_does_not_count_as_transport_failure(monkeypatch):
    client = translator(monkeypatch, [response(401)])
    try:
        with pytest.raises(LLMAuthenticationError):
            client._call_api("private prompt")
        assert client._provider_coordinator.failures == 0
        assert client.last_call_stats()["outcome"] == "authentication_error"
    finally:
        client.close()


def test_deadline_cancels_coordinator_wait_without_spending_an_attempt(monkeypatch):
    client = translator(monkeypatch, [])
    client.request_deadline_seconds = .12
    client._provider_coordinator = ProviderCoordinator(ProviderLimits(concurrency=1))
    holder = client._provider_coordinator.acquire()
    budget = client.new_batch_budget()
    try:
        with pytest.raises(LLMTransientError):
            client.call_with_batch_budget("never sent", budget)
        stats = client.last_call_stats()
        assert stats["cancel_classification"] == "deadline"
        assert stats["transport_attempts"] == stats["response_count"] == 0
        assert stats["coordinator_wait_seconds"] >= .09
        assert budget["remaining_attempts"] == 6
        assert client._provider_coordinator.failures == 0
        assert getattr(client._budget_tls, "batch", None) is None
    finally:
        holder.finish("success")
        client.close()


def test_deepseek_cache_usage_alias_is_actual_not_inferred(monkeypatch):
    client = translator(monkeypatch, [response(usage={"prompt_tokens": 10, "completion_tokens": 2,
                                                    "prompt_cache_hit_tokens": 7})])
    try:
        client._call_api("private prompt")
        assert client.last_call_stats()["cached_tokens"] == 7
        assert client.last_call_stats()["reasoning_tokens"] is None
    finally:
        client.close()
