"""Immutable expectations for the Dev task's current QA delivery attempt."""

from __future__ import annotations

import re
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field

_HEAD_PATTERN = r"^[0-9a-f]{40}$"
HeadSha = Annotated[str, Field(pattern=_HEAD_PATTERN)]
Digest = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
TriggerId = Annotated[str, Field(pattern=r"^evt_[0-7][0-9a-hjkmnp-tv-z]{25}$")]
QARunId = Annotated[str, Field(pattern=r"^[0-7][0-9A-HJKMNP-TV-Za-hjkmnp-tv-z]{25}$")]
QARecoveryReason = Literal[
    "qa_source_unavailable",
    "gitlab_mr_unavailable",
    "gitlab_mr_invalid",
    "gitlab_head_changed",
]
RETRYABLE_QA_RECOVERY = {"qa_source_unavailable", "gitlab_mr_unavailable"}


class QASourceEvidence(BaseModel):
    model_config = ConfigDict(strict=True, frozen=True)

    gitlab_project_id: int = Field(gt=0)
    mr_iid: int = Field(gt=0)
    head_sha: HeadSha
    qa_trigger_event_id: TriggerId
    runtime_target: str
    report_sha256: Digest
    manifest_sha256: Digest
    files_checked: int = Field(gt=0)
    scope: Literal["runtime-python-l0"]


class QADeliveryResult(BaseModel):
    model_config = ConfigDict(strict=True, frozen=True)

    run_id: QARunId
    gitlab_project_id: int = Field(gt=0)
    mr_iid: int = Field(gt=0)
    agent_name: str
    commit_sha: HeadSha | None = None
    source_evidence: QASourceEvidence

    def matches(self, handoff: DevQAHandoff) -> bool:
        evidence = self.source_evidence
        return (
            self.gitlab_project_id == evidence.gitlab_project_id == handoff.gitlab_project_id
            and self.mr_iid == evidence.mr_iid == handoff.mr_iid
            and self.agent_name == handoff.agent_name
            and (self.commit_sha is None or self.commit_sha == handoff.head_sha)
            and evidence.head_sha == handoff.head_sha
            and evidence.qa_trigger_event_id == handoff.qa_trigger_event_id
            and evidence.runtime_target == handoff.runtime_target
        )


class AcceptedQAResult(QADeliveryResult):
    verdict: Literal["PASS", "FAIL"]


class RetryableQASourceResult(BaseModel):
    model_config = ConfigDict(strict=True, frozen=True)

    run_id: QARunId
    qa_trigger_event_id: TriggerId
    agent_name: str
    source_retryable: Literal[True]
    source_evidence: None = None
    gitlab_project_id: None = None
    mr_iid: None = None
    commit_sha: None = None


class QAHandoffSupersession(BaseModel):
    model_config = ConfigDict(strict=True, frozen=True)

    superseded_qa_trigger_event_id: TriggerId
    reason: str = Field(min_length=1, max_length=240)


class DevQAHandoff(BaseModel):
    model_config = ConfigDict(strict=True, frozen=True)

    workflow_id: str
    wp_id: int
    gitlab_project_id: int
    mr_iid: int
    head_sha: HeadSha
    qa_trigger_event_id: TriggerId
    agent_name: str
    runtime_target: str
    forge_source_provenance: Literal["unverified"] = "unverified"
    accepted_result: AcceptedQAResult | None = None
    recovery_reason: QARecoveryReason | None = None
    supersession: QAHandoffSupersession | None = None

    def binds_task(
        self, *, workflow_id: str | None, wp_id: int,
        gitlab_project_id: int | None, mr_iid: int | None,
    ) -> bool:
        return (self.workflow_id, self.wp_id, self.gitlab_project_id, self.mr_iid) == (
            workflow_id, wp_id, gitlab_project_id, mr_iid,
        )


def read_mr_head(
    mr: dict, *, project_id: int, mr_iid: int, source_branch: str
) -> tuple[str | None, QARecoveryReason | None]:
    """Return the head or the reason that the MR cannot bind a QA run."""
    identity = {
        "iid": mr_iid,
        "source_project_id": project_id,
        "target_project_id": project_id,
    }
    if "project_id" in mr:
        identity["project_id"] = project_id
    if any(type(mr.get(key)) is not int or mr[key] != value for key, value in identity.items()):
        return None, "gitlab_mr_invalid"
    if (
        mr.get("state") != "opened"
        or mr.get("source_branch") != source_branch
        or mr.get("target_branch") != "main"
    ):
        return None, "gitlab_mr_invalid"

    diff_refs = mr.get("diff_refs")
    if diff_refs is not None and not isinstance(diff_refs, dict):
        return None, "gitlab_mr_invalid"
    heads = [
        sha for sha in (mr.get("sha"), (diff_refs or {}).get("head_sha"))
        if sha is not None and sha != ""
    ]
    if not heads:
        return None, "gitlab_mr_unavailable"
    if any(
        not isinstance(sha, str) or not re.fullmatch(_HEAD_PATTERN, sha) for sha in heads
    ) or len(set(heads)) != 1:
        return None, "gitlab_mr_invalid"
    return heads[0], None
