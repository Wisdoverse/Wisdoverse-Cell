"""Write WBS decomposition results to OpenProject as child work packages."""

from shared.core import OpenProjectWorkPackagePort
from shared.core.identifiers import OpenProjectProjectId, WorkPackageId
from shared.utils.logger import get_logger

logger = get_logger("pjm_agent.op_writer")

# OpenProject work package type IDs configured for this deployment.
TYPE_USER_STORY = 272
TYPE_TASK = 267


class OPWriterService:
    def __init__(self, op_client: OpenProjectWorkPackagePort):
        self._op = op_client

    async def write_wbs(
        self,
        parent_wp_id: WorkPackageId,
        project_id: OpenProjectProjectId,
        wbs_result: dict,
        assignee_id: int | None = None,
    ) -> dict:
        stories_created = 0
        tasks_created = 0
        errors = []
        native = bool(wbs_result.get("delivery_context", {}).get("native_intake"))
        create_work_package = (
            self._op.create_work_package_once if native else self._op.create_work_package
        )
        created_ids = {parent_wp_id}
        story_ids = []
        written_tasks = []

        if native:
            parent = await self._op.get_work_package(parent_wp_id)
            project = parent.get("_links", {}).get("project", {}).get("href")
            if parent.get("id") != parent_wp_id or project != f"/api/v3/projects/{project_id}":
                raise ValueError("openproject_parent_project_mismatch")
        for subtask in wbs_result.get("subtasks", []):
            try:
                us_data = {
                    "subject": subtask["subject"],
                    "_links": {
                        "parent": {"href": f"/api/v3/work_packages/{parent_wp_id}"},
                        "type": {"href": f"/api/v3/types/{TYPE_USER_STORY}"},
                    },
                }
                days = subtask.get("estimated_days", 1)
                us_data["estimatedTime"] = f"PT{days * 8}H"

                if assignee_id:
                    us_data["_links"]["assignee"] = {"href": f"/api/v3/users/{assignee_id}"}

                us_wp = await create_work_package(project_id, us_data)
                us_wp_id = us_wp["id"]
                if native:
                    _record_provider_id(us_wp_id, created_ids)
                    story_ids.append(us_wp_id)
                stories_created += 1
                logger.info("us_created", wp_id=us_wp_id, subject=subtask["subject"])

                for child in subtask.get("children", []):
                    try:
                        task_data = {
                            "subject": child["subject"],
                            "_links": {
                                "parent": {"href": f"/api/v3/work_packages/{us_wp_id}"},
                                "type": {"href": f"/api/v3/types/{TYPE_TASK}"},
                            },
                        }
                        hours = child.get("estimated_hours", 4)
                        task_data["estimatedTime"] = f"PT{hours}H"

                        task_wp = await create_work_package(project_id, task_data)
                        task_wp_id = task_wp["id"]
                        if native:
                            _record_provider_id(task_wp_id, created_ids)
                            written_tasks.append(
                                {
                                    "id": task_wp_id,
                                    "title": child["subject"],
                                    "description": "",
                                    "estimated_hours": hours,
                                    "parent_story": subtask["subject"],
                                    "related_files": [],
                                }
                            )
                        tasks_created += 1
                        logger.info("task_created", wp_id=task_wp_id, subject=child["subject"])
                    except Exception as exc:
                        if native:
                            logger.warning(
                                "native_child_create_uncertain", error_type=type(exc).__name__
                            )
                            errors.append("native_child_create_uncertain")
                            break
                        logger.error("task_create_failed", error=str(exc), subject=child["subject"])
                        errors.append(f"Task '{child['subject']}': {exc}")

            except Exception as exc:
                if native:
                    logger.warning("native_story_create_uncertain", error_type=type(exc).__name__)
                    errors.append("native_story_create_uncertain")
                else:
                    logger.error("us_create_failed", error=str(exc), subject=subtask["subject"])
                    errors.append(f"US '{subtask['subject']}': {exc}")
            if native and errors:
                break

        return {
            "stories_created": stories_created,
            "tasks_created": tasks_created,
            "errors": errors,
            **({"story_ids": story_ids, "written_tasks": written_tasks} if native else {}),
        }

    async def write_task_subtasks(
        self,
        parent_wp_id: WorkPackageId,
        project_id: OpenProjectProjectId,
        subtasks: list[dict],
        assignee_id: int | None = None,
    ) -> dict:
        tasks_created = 0
        errors = []

        for task in subtasks:
            try:
                task_data = {
                    "subject": task["subject"],
                    "_links": {
                        "parent": {"href": f"/api/v3/work_packages/{parent_wp_id}"},
                        "type": {"href": f"/api/v3/types/{TYPE_TASK}"},
                    },
                }
                hours = task.get("estimated_hours", 4)
                task_data["estimatedTime"] = f"PT{hours}H"

                if assignee_id:
                    task_data["_links"]["assignee"] = {"href": f"/api/v3/users/{assignee_id}"}

                wp = await self._op.create_work_package(project_id, task_data)
                tasks_created += 1
                logger.info("subtask_created", wp_id=wp["id"], subject=task["subject"])
            except Exception as e:
                logger.error("subtask_create_failed", error=str(e), subject=task["subject"])
                errors.append(f"Task '{task['subject']}': {e}")

        return {"tasks_created": tasks_created, "errors": errors}


def _record_provider_id(wp_id: object, created_ids: set[int]) -> None:
    if type(wp_id) is not int or wp_id <= 0 or wp_id in created_ids:
        raise ValueError("openproject_work_package_id_invalid")
    created_ids.add(wp_id)
