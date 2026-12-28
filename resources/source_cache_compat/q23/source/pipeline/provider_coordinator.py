"""In-process endpoint/model admission control; never retries a request itself.

Only explicitly configured RPM/TPM quotas are enforced. Reservations are
conservative estimates, separate from actual upstream usage. A caller's existing
batch deadline/cancellation callback also bounds every coordinator wait.
"""
from __future__ import annotations

import hashlib
import math
import threading
import time
from collections import deque
from dataclasses import dataclass
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime


@dataclass(frozen=True)
class ProviderLimits:
    concurrency: int = 3
    rpm: int = 0
    tpm: int = 0
    failure_threshold: int = 3
    circuit_seconds: float = 30.0
    window_seconds: float = 60.0

    def __post_init__(self):
        if self.concurrency < 1 or self.rpm < 0 or self.tpm < 0 or self.failure_threshold < 1:
            raise ValueError("Provider limits require positive concurrency/threshold and nonnegative quotas")
        if any(not math.isfinite(value) or value <= 0
               for value in (self.circuit_seconds, self.window_seconds)):
            raise ValueError("Provider wait windows must be finite positive seconds")


class ReservationTooLarge(ValueError):
    pass


def retry_after_seconds(value, *, now=None):
    """Parse seconds or HTTP-date; malformed/missing values remain unknown."""
    if value is None:
        return None
    try:
        seconds = float(str(value).strip())
    except (ValueError, TypeError):
        try:
            deadline = parsedate_to_datetime(str(value))
            if deadline.tzinfo is None:
                deadline = deadline.replace(tzinfo=timezone.utc)
            seconds = (deadline - (now or datetime.now(timezone.utc))).total_seconds()
        except (ValueError, TypeError, OverflowError):
            return None
    return max(0.0, seconds) if math.isfinite(seconds) else None


@dataclass
class RequestLease:
    coordinator: "ProviderCoordinator"
    event: list | None
    waited_seconds: float
    probe: bool
    released: bool = False

    def finish(self, outcome="other", *, actual_tokens=None, retry_after=None):
        self.coordinator.finish(self, outcome, actual_tokens=actual_tokens, retry_after=retry_after)


class ProviderCoordinator:
    def __init__(self, limits=None, *, clock=time.monotonic):
        self.limits = limits or ProviderLimits()
        self.clock = clock
        self.condition = threading.Condition()
        self.inflight = 0
        self.events = deque()
        self.reserved_tokens = 0
        self.failures = 0
        self.circuit_until = 0.0
        self.rate_until = 0.0
        self.probe_inflight = False
        self.last_activity = self.clock()

    def _expire(self, now):
        while self.events and self.events[0][0] + self.limits.window_seconds <= now:
            event = self.events.popleft()
            self.reserved_tokens -= event[1]

    def acquire(self, estimated_tokens=0, *, check_cancelled=lambda: None):
        if self.limits.tpm and estimated_tokens > self.limits.tpm:
            raise ReservationTooLarge("One request reservation exceeds configured TPM")
        if estimated_tokens < 0:
            raise ValueError("Token reservations cannot be negative")
        started = self.clock()
        with self.condition:
            while True:
                check_cancelled()
                now = self.clock()
                self.last_activity = now
                self._expire(now)
                due = max(self.circuit_until, self.rate_until)
                if self.limits.rpm and len(self.events) >= self.limits.rpm:
                    due = max(due, self.events[0][0] + self.limits.window_seconds)
                if self.limits.tpm and self.reserved_tokens + estimated_tokens > self.limits.tpm:
                    remaining = self.reserved_tokens + estimated_tokens
                    for event in self.events:
                        remaining -= event[1]
                        due = max(due, event[0] + self.limits.window_seconds)
                        if remaining <= self.limits.tpm:
                            break
                probe = self.failures >= self.limits.failure_threshold
                busy = self.inflight >= self.limits.concurrency or (probe and self.probe_inflight)
                if due <= now and not busy:
                    event = None
                    if self.limits.rpm or self.limits.tpm:
                        event = [now, estimated_tokens if self.limits.tpm else 0]
                        self.events.append(event)
                        self.reserved_tokens += event[1]
                    self.inflight += 1
                    self.probe_inflight = self.probe_inflight or probe
                    return RequestLease(self, event, self.clock() - started, probe)
                # Condition releases its lock while waiting. No long sleep may
                # obscure a caller's cancellation/deadline or another release.
                self.condition.wait(timeout=min(.05, max(.001, due - now)) if due > now else .05)

    def finish(self, lease, outcome, *, actual_tokens=None, retry_after=None):
        with self.condition:
            if lease.released:
                return
            lease.released = True
            now = self.clock()
            self.last_activity = now
            self._expire(now)
            if (lease.event is not None and self.limits.tpm
                    and actual_tokens is not None and actual_tokens >= 0
                    and lease.event[0] + self.limits.window_seconds > now):
                self.reserved_tokens += int(actual_tokens) - lease.event[1]
                lease.event[1] = int(actual_tokens)
            self.inflight -= 1
            if lease.probe:
                self.probe_inflight = False
            if outcome == "success":
                self.failures = 0
                self.circuit_until = 0.0
            elif outcome == "transport_failure":
                self.failures += 1
                if self.failures >= self.limits.failure_threshold:
                    self.circuit_until = max(self.circuit_until, now + self.limits.circuit_seconds)
            elif outcome == "rate_limited":
                self.rate_until = max(self.rate_until, now + max(0.0, float(retry_after or 0)))
            elif lease.probe and self.failures >= self.limits.failure_threshold:
                # A cancelled/configuration/HTTP-error probe is not evidence of
                # network recovery and also does not increment failure count.
                self.circuit_until = max(self.circuit_until, now + self.limits.circuit_seconds)
            self.condition.notify_all()


_REGISTRY_LOCK = threading.Lock()
_REGISTRY = {}


def get_provider_coordinator(endpoint, model, limits=None):
    identity = hashlib.sha256(f"{endpoint.rstrip('/')}|{model}".encode("utf-8")).hexdigest()
    limits = limits or ProviderLimits()
    with _REGISTRY_LOCK:
        # Keep cooldown/failure/quota state across translator destruction and
        # automatic resume. Only hour-old idle, healthy entries may expire.
        now = time.monotonic()
        for old_identity, old in list(_REGISTRY.items()):
            with old.condition:
                if (old_identity != identity and not old.inflight and not old.failures
                        and old.rate_until <= now and old.circuit_until <= now
                        and now - old.last_activity > 3600):
                    _REGISTRY.pop(old_identity, None)
        coordinator = _REGISTRY.get(identity)
        if coordinator is None:
            coordinator = ProviderCoordinator(limits)
            _REGISTRY[identity] = coordinator
        elif coordinator.limits != limits:
            raise ValueError("The same endpoint/model must use one consistent provider limit profile")
        return coordinator
