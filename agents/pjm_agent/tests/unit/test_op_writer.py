"""
Unit Tests - OPWriterService

Tests for writing WBS results to OpenProject as work packages.
"""

from unittest.mock import AsyncMock

import pytest

from agents.pjm_agent.core.op_writer import OPWriterService

# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def op_client():
    client = AsyncMock()
    client.base_url = "https://provider-a.example"
    client.get_project_type_ids.return_value = frozenset({267, 272})
    # Default: create_work_package returns an id
    _counter = {"n": 100}

    async def _create_wp(project_id, data):
        _counter["n"] += 1
        return _receipt(_counter["n"], project_id, data)

    client.create_work_package_once = AsyncMock(side_effect=_create_wp)
    client.get_work_package.return_value = {
        "id": 1,
        "_links": {"project": {"href": "/api/v3/projects/10"}},
    }
    return client


def _receipt(wp_id, project_id, data):
    return {
        "id": wp_id,
        "subject": data["subject"],
        "_links": {**data["_links"], "project": {"href": f"/api/v3/projects/{project_id}"}},
    }


@pytest.fixture
def writer(op_client):
    return OPWriterService(op_client=op_client)


# ---------------------------------------------------------------------------
# write_wbs tests
# ---------------------------------------------------------------------------


class TestWriteWbs:
    @pytest.mark.asyncio
    async def test_nested_structure(self, writer, op_client):
        """write_wbs creates user stories and their child tasks."""
        wbs = {
            "delivery_context": {"native_intake": {"verified": True}},
            "subtasks": [
                {
                    "subject": "US-1 Authentication",
                    "estimated_days": 3,
                    "children": [
                        {"subject": "Task-1 Login form", "estimated_hours": 4},
                        {"subject": "Task-2 OAuth integration", "estimated_hours": 8},
                    ],
                },
                {
                    "subject": "US-2 Dashboard",
                    "estimated_days": 2,
                    "children": [
                        {"subject": "Task-3 Layout", "estimated_hours": 6},
                    ],
                },
            ],
        }

        result = await writer.write_wbs(parent_wp_id=1, project_id=10, wbs_result=wbs)

        assert result["stories_created"] == 2
        assert result["tasks_created"] == 3
        assert result["errors"] == []
        # 2 user stories + 3 tasks = 5 calls
        assert op_client.create_work_package_once.await_count == 5

    @pytest.mark.asyncio
    async def test_assignee_passed(self, writer, op_client):
        """When assignee_id is provided, user story gets assignee link."""
        wbs = {
            "delivery_context": {"native_intake": {"verified": True}},
            "subtasks": [
                {
                    "subject": "US with assignee",
                    "estimated_days": 1,
                    "children": [
                        {"subject": "Task under US", "estimated_hours": 2},
                    ],
                }
            ],
        }

        result = await writer.write_wbs(parent_wp_id=1, project_id=10, wbs_result=wbs, assignee_id=42)

        # First call creates the user story
        first_call_data = op_client.create_work_package_once.call_args_list[0][0][1]
        assert first_call_data["_links"]["assignee"]["href"] == "/api/v3/users/42"
        assert "assignee" not in op_client.create_work_package_once.await_args_list[1].args[1]["_links"]
        assert result["story_ids"] == [101]
        assert result["tasks_created"] == 1
        assert result["errors"] == []

    @pytest.mark.asyncio
    async def test_assignee_not_passed(self, writer, op_client):
        """When assignee_id is None, user story has no assignee link."""
        wbs = {
            "delivery_context": {"native_intake": {"verified": True}},
            "subtasks": [
                {
                    "subject": "US without assignee",
                    "estimated_days": 1,
                    "children": [
                        {"subject": "Task", "estimated_hours": 2},
                    ],
                }
            ],
        }

        await writer.write_wbs(parent_wp_id=1, project_id=10, wbs_result=wbs, assignee_id=None)

        first_call_data = op_client.create_work_package_once.call_args_list[0][0][1]
        assert "assignee" not in first_call_data["_links"]

    @pytest.mark.asyncio
    async def test_child_task_failure_stops_native_write(self, writer, op_client):
        """Stop native writes after an uncertain child."""
        call_count = {"n": 0}

        async def _create_wp_with_failure(project_id, data):
            call_count["n"] += 1
            # Fail on the second child task (3rd call overall: 1 US + 1st task ok + 2nd task fails)
            if call_count["n"] == 3:
                raise RuntimeError("API error")
            return _receipt(100 + call_count["n"], project_id, data)

        op_client.create_work_package_once = AsyncMock(side_effect=_create_wp_with_failure)

        wbs = {
            "delivery_context": {"native_intake": {"verified": True}},
            "subtasks": [
                {
                    "subject": "US-1",
                    "estimated_days": 1,
                    "children": [
                        {"subject": "Task-OK", "estimated_hours": 2},
                        {"subject": "Task-FAIL", "estimated_hours": 2},
                        {"subject": "Task-OK-2", "estimated_hours": 2},
                    ],
                }
            ],
        }

        result = await writer.write_wbs(parent_wp_id=1, project_id=10, wbs_result=wbs)

        assert result["stories_created"] == 1
        assert result["tasks_created"] == 1
        assert result["errors"] == ["native_child_create_uncertain"]
        assert call_count["n"] == 3

    @pytest.mark.asyncio
    async def test_user_story_failure_skips_children(self, writer, op_client):
        """If user story creation fails, its children are not attempted."""
        call_count = {"n": 0}

        async def _fail_first_us(project_id, data):
            call_count["n"] += 1
            if call_count["n"] == 1:
                raise RuntimeError("US creation failed")
            return _receipt(100 + call_count["n"], project_id, data)

        op_client.create_work_package_once = AsyncMock(side_effect=_fail_first_us)

        wbs = {
            "delivery_context": {"native_intake": {"verified": True}},
            "subtasks": [
                {
                    "subject": "US-FAIL",
                    "estimated_days": 1,
                    "children": [
                        {"subject": "Task-never-created", "estimated_hours": 2},
                    ],
                },
                {
                    "subject": "US-OK",
                    "estimated_days": 1,
                    "children": [
                        {"subject": "Task-created", "estimated_hours": 2},
                    ],
                },
            ],
        }

        result = await writer.write_wbs(parent_wp_id=1, project_id=10, wbs_result=wbs)

        assert result["stories_created"] == 0
        assert result["tasks_created"] == 0
        assert result["errors"] == ["native_story_create_uncertain"]
        assert call_count["n"] == 1

    @pytest.mark.asyncio
    async def test_estimated_time_format(self, writer, op_client):
        """Estimated time is formatted as ISO 8601 duration."""
        wbs = {
            "delivery_context": {"native_intake": {"verified": True}},
            "subtasks": [
                {
                    "subject": "Story",
                    "estimated_days": 3,
                    "children": [
                        {"subject": "Task", "estimated_hours": 6},
                    ],
                }
            ],
        }

        await writer.write_wbs(parent_wp_id=1, project_id=10, wbs_result=wbs)

        # User story: 3 days * 8 hours = PT24H
        us_data = op_client.create_work_package_once.call_args_list[0][0][1]
        assert us_data["estimatedTime"] == "PT24H"

        # Task: 6 hours = PT6H
        task_data = op_client.create_work_package_once.call_args_list[1][0][1]
        assert task_data["estimatedTime"] == "PT6H"

    @pytest.mark.asyncio
    async def test_unjournaled_legacy_write_is_refused(self, writer, op_client):
        wbs = {"subtasks": [{"subject": "Story", "children": [{"subject": "Task"}]}]}

        with pytest.raises(ValueError):
            await writer.write_wbs(parent_wp_id=1, project_id=10, wbs_result=wbs)

        op_client.create_work_package.assert_not_awaited()
        op_client.create_work_package_once.assert_not_awaited()


def test_write_target_binds_provider_destination(op_client):
    op_client.base_url = "https://provider-a.example"
    original = OPWriterService(op_client).write_target

    op_client.base_url = "https://provider-a.example/"
    assert OPWriterService(op_client).write_target == original
    op_client.base_url = "https://provider-b.example"
    assert OPWriterService(op_client).write_target != original
    op_client.base_url = "https://provider-a.example"
    assert OPWriterService(op_client, user_story_type_id=6).write_target != original
    assert OPWriterService(op_client, task_type_id=1).write_target != original
    assert len(original) == 64


async def test_missing_project_type_prevents_native_writes(writer, op_client):
    op_client.get_project_type_ids.return_value = frozenset({267})
    wbs = {
        "delivery_context": {"native_intake": {"verified": True}},
        "subtasks": [{"subject": "Story", "children": [{"subject": "Task"}]}],
    }

    with pytest.raises(ValueError, match="openproject_work_package_type_unavailable"):
        await writer.write_wbs(parent_wp_id=1, project_id=10, wbs_result=wbs)

    op_client.create_work_package_once.assert_not_awaited()


@pytest.mark.parametrize(
    ("substituted_type", "story_assignee"),
    [
        pytest.param(False, "/api/v3/users/42", id="False"),
        pytest.param(True, "/api/v3/users/42", id="True"),
        pytest.param(False, "/api/v3/users/43", id="wrong-assignee"),
        pytest.param(False, None, id="missing-assignee"),
    ],
)
async def test_native_configured_types_verify_abbreviated_receipts(
    op_client, substituted_type, story_assignee
):
    writer = OPWriterService(op_client, user_story_type_id=6, task_type_id=1)
    op_client.get_project_type_ids.return_value = frozenset({6, 1})
    parent = op_client.get_work_package.return_value
    receipts = {1: parent}

    async def create(project_id, data):
        wp_id = 100 + len(receipts)
        receipt = _receipt(wp_id, project_id, data)
        if wp_id == 101:
            if story_assignee is None:
                del receipt["_links"]["assignee"]
            else:
                receipt["_links"]["assignee"] = {"href": story_assignee}
        if substituted_type and wp_id == 102:
            receipt["_links"]["type"] = {"href": "/api/v3/types/6"}
        receipts[wp_id] = receipt
        return {"id": wp_id}

    op_client.create_work_package_once.side_effect = create
    op_client.get_work_package.side_effect = receipts.__getitem__
    wbs = {
        "delivery_context": {"native_intake": {"verified": True}},
        "subtasks": [{"subject": "Story", "children": [{"subject": "Task"}]}],
    }

    result = await writer.write_wbs(parent_wp_id=1, project_id=10, wbs_result=wbs, assignee_id=42)

    if story_assignee != "/api/v3/users/42":
        op_client.create_work_package_once.assert_awaited_once()
        assert result["story_ids"] == []
        assert result["tasks_created"] == 0
        assert result["errors"] == ["native_story_create_uncertain"]
        return
    assert [
        call.args[1]["_links"]["type"]["href"]
        for call in op_client.create_work_package_once.await_args_list
    ] == ["/api/v3/types/6", "/api/v3/types/1"]
    assert result["story_ids"] == [101]
    assert result["tasks_created"] == (0 if substituted_type else 1)
    assert result["errors"] == (["native_child_create_uncertain"] if substituted_type else [])
