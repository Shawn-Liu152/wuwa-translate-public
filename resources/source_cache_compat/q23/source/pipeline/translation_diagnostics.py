"""Allowlisted translation diagnostics safe for job JSON and public UI."""
from __future__ import annotations

import re
from typing import Any

from pipeline.safe_errors import normalize_error_code, normalize_upstream_status, public_error_fields

_STAGES = {"round1", "round2"}
_ACTIONS = {"check_source_then_resume", "resume_missing_batches", "check_provider_then_resume"}
_DECIMAL = re.compile(r"^(?:0|[1-9][0-9]{0,7})$")
_MAX_IDS = 128


def sanitize_translation_diagnostic(value: Any, *, fallback_stage: str = "round1") -> dict | None:
    """Discard all free text, unknown keys, arbitrary IDs and response details."""
    if not isinstance(value, dict):
        return None
    stage = value.get("stage", fallback_stage)
    if not isinstance(stage, str) or stage not in _STAGES:
        return None
    raw_batch = value.get("batch_id")
    if isinstance(raw_batch, bool) or not isinstance(raw_batch, (str, int)):
        return None
    batch_id = str(raw_batch)
    if not _DECIMAL.fullmatch(batch_id):
        return None
    raw_ids = value.get("missing_ids")
    if not isinstance(raw_ids, (list, tuple, set)):
        return None
    missing_ids = sorted({
        item for item in raw_ids
        if isinstance(item, int) and not isinstance(item, bool)
        and 0 < item <= 2_147_483_647
    })[:_MAX_IDS]
    action = value.get("retry_action")
    if not isinstance(action, str) or action not in _ACTIONS:
        action = "check_source_then_resume"
    return {
        "stage": stage,
        "batch_id": batch_id,
        "missing_ids": missing_ids,
        "retry_action": action,
        "error_code": normalize_error_code(value.get("error_code"), fallback="translation_incomplete"),
        "upstream_status": normalize_upstream_status(value.get("upstream_status")),
    }


class TranslationIncompleteError(RuntimeError):
    """Strict ID gate failure with a public payload containing no provider text."""
    def __init__(self, stage: str, batch_id: str, missing_ids: list[int], *, retry_action: str = "check_source_then_resume"):
        self.diagnostic = sanitize_translation_diagnostic({
            "stage": stage, "batch_id": batch_id, "missing_ids": missing_ids,
            "retry_action": retry_action,
            "error_code": "round2_invalid_response" if stage == "round2" else "translation_incomplete",
        })
        super().__init__(self.public_fields()["message"])

    def public_fields(self) -> dict:
        diagnostic = sanitize_translation_diagnostic(self.diagnostic)
        fields = public_error_fields(
            (diagnostic or {}).get("error_code"), fallback_code="translation_incomplete",
        )
        if diagnostic is not None:
            fields["diagnostic"] = diagnostic
        return fields


def translation_diagnostics_from_manifest(manifest: Any) -> list[dict]:
    """Return only failed batch diagnostics; never export validation_events."""
    if not isinstance(manifest, dict) or not isinstance(manifest.get("batches"), dict):
        return []
    diagnostics = []
    for batch in manifest["batches"].values():
        if not isinstance(batch, dict) or batch.get("state") != "failed":
            continue
        diagnostic = sanitize_translation_diagnostic(batch.get("diagnostic"))
        if diagnostic is not None:
            diagnostics.append(diagnostic)
    return diagnostics
