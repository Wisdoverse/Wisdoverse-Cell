"""Write OpenProject work packages through the platform port."""

import json
from hashlib import sha256
from typing import Protocol

from shared.core.identifiers import OpenProjectProjectId, WorkPackageId, is_valid_work_package_id
from shared.core.integration_ports import (
    OpenProjectWorkPackageCollectionPort,
    OpenProjectWorkPackagePort,
)
from shared.core.openproject_records import (
    DEFAULT_OPENPROJECT_TASK_TYPE_ID,
    DEFAULT_OPENPROJECT_USER_STORY_TYPE_ID,
)
from shared.utils.logger import get_logger

from .domain.openproject_write import OpenProjectWriteTarget

logger = get_logger("pjm_agent.op_writer")

_MISSING = object()


def openproject_write_target(base_url: str, user_story_type_id: int, task_type_id: int) -> str:
    """Bind approval to the configured endpoint and child types."""
    target = [base_url.rstrip("/"), user_story_type_id, task_type_id]
    return sha256(json.dumps(target, separators=(",", ":")).encode()).hexdigest()


class OpenProjectWriterClientPort(
    OpenProjectWorkPackagePort, OpenProjectWorkPackageCollectionPort, Protocol
):
    """Single work-package operations and validated paginated reads."""

    @property
    def base_url(self) -> str: ...

    async def get_project_type_ids(self, project_id: OpenProjectProjectId) -> frozenset[int]: ...


class OPWriterService:
    def __init__(
        self,
        op_client: OpenProjectWriterClientPort,
        *,
        user_story_type_id: int = DEFAULT_OPENPROJECT_USER_STORY_TYPE_ID,
        task_type_id: int = DEFAULT_OPENPROJECT_TASK_TYPE_ID,
    ):
        self._op = op_client
        self._user_story_type_id = user_story_type_id
        self._task_type_id = task_type_id

    @property
    def write_target(self) -> str:
        return openproject_write_target(
            self._op.base_url, self._user_story_type_id, self._task_type_id,
        )

    @property
    def uses_default_types(self) -> bool:
        return (
            self._user_story_type_id == DEFAULT_OPENPROJECT_USER_STORY_TYPE_ID
            and self._task_type_id == DEFAULT_OPENPROJECT_TASK_TYPE_ID
        )

    async def verify_parent(
        self, wp_id: WorkPackageId, project_id: OpenProjectProjectId, *, needs_story: bool = True
    ) -> None:
        if not is_valid_work_package_id(wp_id):
            raise ValueError("openproject_work_package_id_invalid")
        parent = await self._op.get_work_package(wp_id)
        if (
            _provider_id(parent) != wp_id
            or _value(parent, "_links", "project", "href") != f"/api/v3/projects/{project_id}"
        ):
            raise ValueError("openproject_parent_project_mismatch")
        type_ids = await self._op.get_project_type_ids(project_id)
        if self._task_type_id not in type_ids or (
            needs_story and self._user_story_type_id not in type_ids
        ):
            raise ValueError("openproject_work_package_type_unavailable")

    async def verify_receipt(self, target: OpenProjectWriteTarget, wp_id: WorkPackageId) -> None:
        await self._verify_receipt(target.project_id, self._operation_data(target), wp_id)

    async def create_once(
        self, target: OpenProjectWriteTarget, assignee_id: int | None
    ) -> WorkPackageId:
        data = self._operation_data(target, assignee_id)
        return await self._create_verified(target.project_id, data)

    def _operation_data(
        self, target: OpenProjectWriteTarget, assignee_id: int | None = None
    ) -> dict:
        operation = target.operation
        data = _package_data(
            operation.subject,
            operation.estimated_hours,
            target.parent_wp_id,
            self._user_story_type_id if operation.is_story else self._task_type_id,
            assignee_id if operation.parent_position is None else None,
        )
        data["description"] = {"raw": target.marker}
        return data

    async def _create_verified(self, project_id: OpenProjectProjectId, data: dict) -> WorkPackageId:
        package = await self._op.create_work_package_once(project_id, data)
        wp_id = _provider_id(package)
        if not _verify_package(package, project_id, data, allow_missing=True):
            await self._verify_receipt(project_id, data, wp_id)
        return wp_id

    async def _verify_receipt(
        self, project_id: OpenProjectProjectId, data: dict, wp_id: WorkPackageId
    ) -> None:
        package = await self._op.get_work_package(wp_id)
        if _provider_id(package) != wp_id:
            raise ValueError("openproject_work_package_id_mismatch")
        _verify_package(package, project_id, data)

    async def reconcile(self, target: OpenProjectWriteTarget) -> WorkPackageId:
        # OpenProject's default filter shows only open work packages.
        packages = await self._op.get_all_work_packages(project_id=target.project_id, filters="[]")
        matches = []
        for package in packages:
            wp_id = _provider_id(package)
            marker = _value(package, "description", "raw")
            if marker is _MISSING:
                package = await self._op.get_work_package(wp_id)
                if _provider_id(package) != wp_id:
                    raise ValueError("openproject_work_package_id_mismatch")
                marker = _value(package, "description", "raw")
            if marker is not None and not isinstance(marker, str):
                raise ValueError("openproject_description_unreadable")
            if marker == target.marker:
                matches.append(wp_id)
        if len(matches) != 1:
            raise ValueError("openproject_marker_not_unique")
        wp_id = matches[0]
        await self.verify_receipt(target, wp_id)
        return wp_id

    async def write_wbs(
        self,
        parent_wp_id: WorkPackageId,
        project_id: OpenProjectProjectId,
        wbs_result: dict,
        assignee_id: int | None = None,
    ) -> dict:
        """Write native delivery children once and collect provider IDs."""
        if not wbs_result.get("delivery_context", {}).get("native_intake"):
            raise ValueError("openproject_legacy_write_requires_journal")

        created_ids = {parent_wp_id}
        story_ids = []
        written_tasks = []
        errors = []
        await self.verify_parent(parent_wp_id, project_id)

        for story in wbs_result.get("subtasks", []):
            try:
                story_data = _package_data(
                    story["subject"],
                    story.get("estimated_days", 1) * 8,
                    parent_wp_id,
                    self._user_story_type_id,
                    assignee_id,
                )
                story_id = await self._create_verified(project_id, story_data)
                _record_provider_id(story_id, created_ids)
                story_ids.append(story_id)
            except Exception as exc:
                logger.warning("native_story_create_uncertain", error_type=type(exc).__name__)
                errors.append("native_story_create_uncertain")
                break

            for child in story.get("children", []):
                try:
                    hours = child.get("estimated_hours", 4)
                    task_data = _package_data(child["subject"], hours, story_id, self._task_type_id)
                    task_id = await self._create_verified(project_id, task_data)
                    _record_provider_id(task_id, created_ids)
                    written_tasks.append(
                        {
                            "id": task_id,
                            "title": child["subject"],
                            "description": "",
                            "estimated_hours": hours,
                            "parent_story": story["subject"],
                            "related_files": [],
                        }
                    )
                except Exception as exc:
                    logger.warning("native_child_create_uncertain", error_type=type(exc).__name__)
                    errors.append("native_child_create_uncertain")
                    break
            if errors:
                break

        return {
            "stories_created": len(story_ids),
            "tasks_created": len(written_tasks),
            "errors": errors,
            "story_ids": story_ids,
            "written_tasks": written_tasks,
        }


def _package_data(
    subject: str,
    hours: int,
    parent_wp_id: WorkPackageId,
    type_id: int,
    assignee_id: int | None = None,
) -> dict:
    links = {
        "parent": {"href": f"/api/v3/work_packages/{parent_wp_id}"},
        "type": {"href": f"/api/v3/types/{type_id}"},
    }
    if assignee_id:
        links["assignee"] = {"href": f"/api/v3/users/{assignee_id}"}
    return {"subject": subject, "estimatedTime": f"PT{hours}H", "_links": links}


def _value(package: object, *path: str) -> object:
    result = package
    for field in path:
        if result is _MISSING:
            break
        if not isinstance(result, dict):
            raise ValueError("openproject_work_package_invalid")
        result = result.get(field, _MISSING)
    return result


def _provider_id(package: object) -> WorkPackageId:
    wp_id = _value(package, "id")
    if not is_valid_work_package_id(wp_id):
        raise ValueError("openproject_work_package_id_invalid")
    return WorkPackageId(wp_id)


def _record_provider_id(wp_id: WorkPackageId, created_ids: set[WorkPackageId]) -> None:
    if wp_id in created_ids:
        raise ValueError("openproject_work_package_id_invalid")
    created_ids.add(wp_id)


def _verify_package(
    package: object, project_id: OpenProjectProjectId, data: dict, *, allow_missing: bool = False
) -> bool:
    fields = {
        ("_links", "project", "href"): f"/api/v3/projects/{project_id}",
        ("_links", "parent", "href"): data["_links"]["parent"]["href"],
        ("_links", "type", "href"): data["_links"]["type"]["href"],
        ("subject",): data["subject"],
    }
    if "description" in data:
        fields[("description", "raw")] = data["description"]["raw"]
    complete = True
    for path, expected in fields.items():
        value = _value(package, *path)
        if value is _MISSING and allow_missing:
            complete = False
        elif value != expected:
            raise ValueError("openproject_work_package_mismatch")
    return complete
