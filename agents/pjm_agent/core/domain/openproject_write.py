"""Approved plan ordering and durable OpenProject receipt invariants."""

from dataclasses import dataclass
from typing import TypeGuard

from shared.core.identifiers import OpenProjectProjectId, WorkPackageId

_MAX_STORIES = 8
_MAX_TASKS_PER_PARENT = 10
_MAX_DEV_TASK_TITLE_LENGTH = 200


@dataclass(frozen=True)
class OpenProjectWriteOperation:
    subject: str
    estimated_hours: int
    is_story: bool
    parent_position: int | None = None


@dataclass(frozen=True)
class OpenProjectWritePlan:
    operations: tuple[OpenProjectWriteOperation, ...]

    @classmethod
    def from_result(cls, result: dict) -> "OpenProjectWritePlan":
        operations = []
        shape = result.get("type")
        if shape == "task_refinement":
            for task in _items(result.get("subtasks"), limit=_MAX_TASKS_PER_PARENT):
                operations.append(_task_operation(task))
        elif shape in (None, "wbs"):
            for story in _items(result.get("subtasks"), limit=_MAX_STORIES):
                subject, days = _planned_item(story, "estimated_days", limit=5)
                position = len(operations)
                operations.append(OpenProjectWriteOperation(subject, days * 8, is_story=True))
                for task in _items(story.get("children"), limit=_MAX_TASKS_PER_PARENT):
                    operations.append(_task_operation(task, position))
        else:
            raise ValueError("openproject_plan_invalid")
        return cls(tuple(operations))

    def counts(self, confirmed: int) -> tuple[int, int]:
        stories = sum(operation.is_story for operation in self.operations[:confirmed])
        return stories, confirmed - stories

    def dev_tasks(self, confirmed_ids: tuple[int, ...]) -> list[dict]:
        return [
            {
                "id": wp_id,
                "title": operation.subject,
                "estimated_hours": operation.estimated_hours,
                "parent_story": (
                    self.operations[operation.parent_position].subject
                    if operation.parent_position is not None
                    else ""
                ),
            }
            for operation, wp_id in zip(self.operations, confirmed_ids, strict=True)
            if not operation.is_story
        ]


@dataclass(frozen=True)
class OpenProjectWriteTarget:
    project_id: OpenProjectProjectId
    parent_wp_id: WorkPackageId
    operation: OpenProjectWriteOperation
    marker: str
    assignee_id: int | None


@dataclass(frozen=True)
class OpenProjectWriteProgress:
    confirmed_ids: tuple[int, ...] = ()
    confirmed_markers: tuple[str, ...] = ()
    pending_marker: str | None = None
    dev_event_id: str | None = None
    reconciliation_reason: str | None = None

    @classmethod
    def from_dict(cls, data: object, wp_id: WorkPackageId) -> "OpenProjectWriteProgress":
        if not isinstance(data, dict):
            raise ValueError("openproject_journal_invalid")
        confirmed = data.get("confirmed_ids")
        markers = data.get("confirmed_markers", [])
        pending = data.get("pending_marker")
        release = data.get("dev_event_id")
        reason = data.get("reconciliation_reason")
        if (
            not isinstance(confirmed, list)
            or len(confirmed) > _MAX_STORIES * (1 + _MAX_TASKS_PER_PARENT)
            or any(type(item) is not int or item <= 0 or item == wp_id for item in confirmed)
            or len(set(confirmed)) != len(confirmed)
            or not isinstance(markers, list)
            or len(markers) != len(confirmed)
            or any(not _nonblank(marker) for marker in markers)
            or len(set(markers)) != len(markers)
            or "pending_marker" not in data
            or (pending is not None and (not _nonblank(pending) or pending in markers))
            or (release is not None and (not _nonblank(release) or pending is not None))
            or (reason is not None and not _nonblank(reason))
        ):
            raise ValueError("openproject_journal_invalid")
        return cls(tuple(confirmed), tuple(markers), pending, release, reason)

    def as_dict(self) -> dict:
        return {
            "confirmed_ids": list(self.confirmed_ids),
            "confirmed_markers": list(self.confirmed_markers),
            "pending_marker": self.pending_marker,
            "dev_event_id": self.dev_event_id,
            "reconciliation_reason": self.reconciliation_reason,
        }


def _task_operation(task: dict, parent_position: int | None = None) -> OpenProjectWriteOperation:
    subject, hours = _planned_item(task, "estimated_hours", limit=16)
    if len(subject) > _MAX_DEV_TASK_TITLE_LENGTH:
        raise ValueError("openproject_plan_invalid")
    return OpenProjectWriteOperation(
        subject, hours, is_story=False, parent_position=parent_position
    )


def _items(data: object, *, limit: int) -> list:
    if not isinstance(data, list) or not 1 <= len(data) <= limit:
        raise ValueError("openproject_plan_invalid")
    return data


def _planned_item(data: object, estimate: str, *, limit: int) -> tuple[str, int]:
    if not isinstance(data, dict):
        raise ValueError("openproject_plan_invalid")
    subject, value = data.get("subject"), data.get(estimate)
    if not _nonblank(subject) or type(value) is not int or not 1 <= value <= limit:
        raise ValueError("openproject_plan_invalid")
    return subject, value


def _nonblank(value: object) -> TypeGuard[str]:
    return isinstance(value, str) and bool(value.strip())
