import asyncio

from shared.core.openproject_records import openproject_assignee_user_id
from shared.infra.event_bus import event_bus
from shared.integrations.openproject.client import get_op_client
from shared.schemas.event import Event, EventTypes


async def main() -> None:
    client = get_op_client()
    wps = await client.get_all_work_packages(project_id=72)

    # Build parent_ids set to find leaf tasks
    parent_ids = set()
    for wp in wps:
        parent_href = wp.get("_links", {}).get("parent", {}).get("href", "")
        if parent_href:
            try:
                parent_ids.add(int(parent_href.split("/")[-1]))
            except (ValueError, IndexError):
                pass

    await event_bus.connect()

    count = 0
    for wp in wps:
        links = wp.get("_links", {})
        wp_type = links.get("type", {}).get("title", "")
        if wp_type == "Task" and wp["id"] not in parent_ids:
            wp_id = wp["id"]
            assignee_link = links.get("assignee", {})
            try:
                assignee_id = openproject_assignee_user_id(assignee_link)
            except ValueError:
                if type(wp_id) is int and 0 < wp_id < 2**63:
                    print(f"Skipped WP#{wp_id} due to an invalid assignee link.")
                else:
                    print("Skipped a work package with an invalid assignee link.")
                continue
            assignee_title = assignee_link.get("title") or ""
            desc_raw = wp.get("description", {})
            description = desc_raw.get("raw", "") if isinstance(desc_raw, dict) else ""
            project_name = links.get("project", {}).get("title", "")

            evt = Event.create(
                event_type=EventTypes.SYNC_TASK_NEEDS_DECOMPOSE,
                source_agent="batch-task-check",
                payload={
                    "wp_id": wp_id,
                    "subject": wp["subject"],
                    "description": description,
                    "wp_type": "Task",
                    "project_id": 72,
                    "project_name": project_name,
                    "assignee": assignee_title,
                    "assignee_id": assignee_id,
                },
            )
            if await event_bus.publish(evt):
                count += 1

    await event_bus.disconnect()
    print("\nTotal: " + str(count) + " task check events published")

if __name__ == "__main__":
    asyncio.run(main())
