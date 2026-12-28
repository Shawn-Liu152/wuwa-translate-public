"""Normalize dashboard costs without treating reference prices as a bill."""
from __future__ import annotations

from copy import deepcopy
import math
from typing import Any

from pipeline.pricing import estimate_model_cost


def _valid_tokens(value: Any) -> bool:
    # Do not let the pricing helper's coercion turn missing/invalid usage into 0.
    if type(value) is int:
        return value >= 0
    return (type(value) is float and math.isfinite(value)
            and value >= 0 and value.is_integer())


def normalize_stage_cost(stage: dict, model: str) -> dict:
    """Copy a stage and attach a reference estimate for complete known usage.

    Legacy ``cost`` has no reliable currency or billing provenance. It cannot
    establish an actual charge, even when an official model price is available.
    Request observations, when present, take precedence over legacy totals.
    """
    result = deepcopy(stage)
    result.update(model=str(model or ""), cost=None, cost_status="unknown",
                  currency=None, cost_basis="unknown", actual_bill_known=False)

    reason = None
    if "request_stats" in result:
        stats = result["request_stats"]
        if not isinstance(stats, dict) or stats.get("usage_incomplete") is not False:
            reason = "usage_incomplete"
            stats = stats if isinstance(stats, dict) else {}
        tokens_in, tokens_out = stats.get("tokens_in"), stats.get("tokens_out")
        usage_basis = "request_stats"
    else:
        tokens_in, tokens_out = result.get("tokens_in"), result.get("tokens_out")
        usage_basis = "legacy_stage_totals"

    if not (_valid_tokens(tokens_in) and _valid_tokens(tokens_out)):
        reason = reason or "usage_incomplete"

    if reason:
        pricing = {"estimable": False, "model": str(model or "").strip().lower(),
                   "reason": reason, "amount": None, "currency": None,
                   "basis": "unknown"}
    else:
        pricing = estimate_model_cost(model, tokens_in, tokens_out)
        if pricing.get("estimable"):
            result["cost_status"] = "reference_estimate"
            result["cost_basis"] = "official_model_reference"
        else:
            pricing.update(amount=None, currency=None, basis="unknown")

    pricing.update(actual_bill_known=False, usage_basis=usage_basis,
                   cost_status=result["cost_status"])
    result["pricing"] = pricing
    return result


def normalize_job_costs(metrics: dict, options: dict) -> dict:
    """Normalize a public copy, including costs saved by earlier releases."""
    result=deepcopy(metrics)
    for stage,model in (('round1',options.get('model','')),
                        ('round2',options.get('round2_model') or options.get('model',''))):
        if isinstance(result.get(stage),dict):
            result[stage]=normalize_stage_cost(result[stage],str(model or ''))
    return result
