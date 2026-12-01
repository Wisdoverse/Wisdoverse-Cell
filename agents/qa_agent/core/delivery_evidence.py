"""Build and validate receipts for completed static delivery checks."""

from __future__ import annotations

import hashlib
import json
from typing import Any

from pydantic import ValidationError

from shared.schemas.event_payloads import QASourceEvidencePayload

from .source_ports import SourceVerificationError, VerifiedDeliverySource

_STATIC_CHECKS = {
    "hardcoded_secrets",
    "sql_injection",
    "pii_in_logs",
    "deprecated_imports",
    "event_format",
    "base_agent_required",
    "hallucinated_imports",
    "ruff_check",
    "test_exists",
}


def _sha256(value: Any) -> str:
    encoded = json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()
    return hashlib.sha256(encoded).hexdigest()


def seal_delivery_report(
    report: dict[str, Any],
    source: VerifiedDeliverySource,
    trigger_event_id: str | None,
) -> QASourceEvidencePayload:
    """Require the static runner to account for every verified Python file."""
    paths = sorted(source.files)
    summary = report.get("summary", {})
    findings = report.get("results", [])
    gate = summary.get("l0_gate")
    if (
        report.get("target") != source.target
        or report.get("checked_files") != paths
        or report.get("error")
        or gate not in ("PASS", "FAIL")
        or report.get("exit_code") != (0 if gate == "PASS" else 1)
        or {r.get("check") for r in findings} != _STATIC_CHECKS
        or any(
            r.get("level") != "L0" or r.get("status") not in ("PASS", "FAIL", "SKIP")
            for r in findings
        )
        or not any(
            r.get("check") == "ruff_check" and r.get("status") in ("PASS", "FAIL") for r in findings
        )
        or summary.get("l0_failures") != sum(r["status"] == "FAIL" for r in findings)
        or (gate == "FAIL") != any(r["status"] == "FAIL" for r in findings)
        or not isinstance(report.get("markdown"), str)
    ):
        raise SourceVerificationError(
            "The static runner did not account for the complete delivery scope."
        )

    report.pop("stdout", None)
    report.pop("stderr", None)
    report["markdown"] = (
        f"Verified GitLab head `{source.head_sha}`. Static L0 checked {len(paths)} Python files.\n\n"
        f"{report['markdown']}"
    )
    report["source_manifest"] = [
        {
            "path": path,
            "git_blob_sha": source.blob_ids[path],
            "sha256": hashlib.sha256(source.files[path]).hexdigest(),
        }
        for path in paths
    ]
    report["source_base_sha"] = source.base_sha
    report["source_changed_paths"] = list(source.changed_paths)
    binding = {
        "scope": "runtime-python-l0",
        "gitlab_project_id": source.project_id,
        "mr_iid": source.mr_iid,
        "head_sha": source.head_sha,
        "qa_trigger_event_id": trigger_event_id,
        "runtime_target": source.target,
        "manifest_sha256": _sha256(report["source_manifest"]),
        "files_checked": len(paths),
    }
    evidence = QASourceEvidencePayload(
        **binding, report_sha256=_sha256({"report": report, "binding": binding})
    )
    report["source_evidence"] = evidence.model_dump()
    return evidence


def read_delivery_evidence(report: dict[str, Any]) -> QASourceEvidencePayload | None:
    """Read and verify the binding against its original stored report."""
    try:
        evidence = QASourceEvidencePayload.model_validate(report.get("source_evidence"))
        manifest = report.get("source_manifest")
        if (
            not isinstance(manifest, list)
            or len(manifest) != evidence.files_checked
            or _sha256(manifest) != evidence.manifest_sha256
            or report.get("target") != evidence.runtime_target
            or _sha256(
                {
                    "report": {
                        key: value for key, value in report.items() if key != "source_evidence"
                    },
                    "binding": evidence.model_dump(exclude={"report_sha256"}),
                }
            )
            != evidence.report_sha256
        ):
            return None
        return evidence
    except (TypeError, ValueError, ValidationError):
        return None
