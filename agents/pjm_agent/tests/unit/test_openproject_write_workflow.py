"""Verify one-shot OpenProject writes and the PJM recovery journal."""

import asyncio
from contextlib import asynccontextmanager
from copy import deepcopy
from itertools import combinations
from types import SimpleNamespace

import pytest

from agents.pjm_agent.core.op_writer import OPWriterService
from agents.pjm_agent.core.openproject_write_workflow import OpenProjectWriteWorkflow
from shared.schemas.event import Event, EventTypes


class Store:
    def __init__(self, result):
        self.row = SimpleNamespace(
            id=9,
            wp_id=7,
            project_id=15,
            assignee_id=42,
            approved_by="operator",
            status="writing",
            decompose_result=result,
        )
        self.lock = asyncio.Lock()
        self.owner = None
        self.events = []
        self.before_commit = None
        self.after_commit = None
        self.after_transaction = None

    @asynccontextmanager
    async def transaction(self):
        async with self.lock:
            self.owner = asyncio.current_task()
            try:
                yield Transaction(self)
            finally:
                self.owner = None
        if self.after_transaction is not None:
            await self.after_transaction()


class Transaction:
    def __init__(self, store):
        self.store = store
        self.row = deepcopy(store.row)
        self.events = []
        self.locked = False

    async def get_by_wp_id(self, wp_id, *, for_update=False):
        assert wp_id == self.row.wp_id
        self.locked = self.locked or for_update
        return self.row

    async def update_status(self, wp_id, status, *, decompose_result=None):
        assert wp_id == self.row.wp_id and self.locked
        self.row.status = status
        if decompose_result is not None:
            self.row.decompose_result = deepcopy(decompose_result)
        return True

    async def stage_event(self, event):
        assert self.locked
        self.events.append(event)

    async def commit(self):
        if self.store.before_commit is not None:
            self.store.before_commit(self)
        self.store.row = self.row
        self.store.events.extend(self.events)
        if self.store.after_commit is not None:
            self.store.after_commit(self)


class OpenProject:
    def __init__(self, store):
        self.store = store
        self.packages = {
            7: {"id": 7, "description": {"raw": None}, "_links": {"project": self.project_link}}
        }
        self.posts = []
        self.type_ids = frozenset({267, 272})
        self.on_create = None
        self.list_projection = None
        self.create_response = None

    @property
    def project_link(self):
        return {"href": "/api/v3/projects/15"}

    async def get_work_package(self, wp_id):
        assert self.store.owner is not asyncio.current_task()
        return deepcopy(self.packages[wp_id])

    async def get_project_type_ids(self, project_id):
        assert self.store.owner is not asyncio.current_task()
        assert project_id == 15
        return self.type_ids

    async def get_all_work_packages(self, *, project_id, filters):
        assert self.store.owner is not asyncio.current_task()
        assert project_id == 15
        assert filters == "[]"
        packages = deepcopy(list(self.packages.values()))
        return self.list_projection(packages) if self.list_projection else packages

    async def create_work_package_once(self, project_id, data):
        assert self.store.owner is not asyncio.current_task()
        assert project_id == 15
        self.posts.append(deepcopy(data))
        wp_id = 100 + len(self.posts)
        self.packages[wp_id] = {
            **deepcopy(data),
            "id": wp_id,
            "_links": {**deepcopy(data["_links"]), "project": self.project_link},
        }
        if self.on_create is not None:
            await self.on_create(wp_id)
        return self.create_response(wp_id) if self.create_response else {"id": wp_id}


def task(subject="Build API"):
    return {"subject": subject, "estimated_hours": 6}


def proposal(*, direct=False):
    return {
        **({"type": "task_refinement"} if direct else {}),
        "summary": "Reviewed parent",
        "proposal_id": "proposal",
        "proposal_trace_id": "proposal-trace",
        "delivery_context": {"trace_id": "delivery-trace", "company_id": "company"},
        "subtasks": (
            [task(), task()]
            if direct
            else [{"subject": "Story", "estimated_days": 2, "children": [task(), task()]}]
        ),
        "openproject_write": {"confirmed_ids": [], "pending_marker": None},
    }


def create_event(event_type, payload, trace_id=None):
    return Event.create(event_type, "pjm-agent", payload, trace_id=trace_id)


async def run(store, provider, *, writer_types=None, **overrides):
    workflow = OpenProjectWriteWorkflow(
        decomposition_store=store,
        op_writer=OPWriterService(provider, **(writer_types or {})),
        create_event_fn=create_event,
    )
    return await workflow.run(
        **{
            "wp_id": 7,
            "project_id": 15,
            "assignee_id": 42,
            "record_id": 9,
            "approved_by": "operator",
            "wbs_result": deepcopy(store.row.decompose_result),
            **overrides,
        }
    )


@pytest.mark.parametrize(
    ("direct", "assignee_id"),
    [
        pytest.param(False, 42, id="False"),
        pytest.param(True, 42, id="True"),
        pytest.param(False, None, id="unassigned"),
    ],
)
async def test_release_uses_real_provider_ids_and_original_trace(direct, assignee_id):
    store = Store(proposal(direct=direct))
    store.row.assignee_id = assignee_id
    provider = OpenProject(store)
    provider.type_ids = frozenset({1} if direct else {1, 6})
    writer_types = {"user_story_type_id": 6, "task_type_id": 1}

    async def assign_provider_default(wp_id):
        provider.packages[wp_id]["_links"].setdefault(
            "assignee", {"href": "/api/v3/users/43"}
        )

    provider.on_create = assign_provider_default
    result, events = await run(store, provider, writer_types=writer_types, assignee_id=assignee_id)

    assert result == {
        "status": "approved",
        "wp_id": 7,
        "subject": "Reviewed parent",
        "story_count": 0 if direct else 1,
        "task_count": 2,
        "success": True,
    }
    assert [post["_links"]["type"]["href"] for post in provider.posts] == (
        ["/api/v3/types/1"] * 2 if direct else ["/api/v3/types/6", "/api/v3/types/1", "/api/v3/types/1"]
    )
    assert provider.posts[0]["_links"].get("assignee") == (
        {"href": "/api/v3/users/42"} if assignee_id is not None else None
    )
    assert provider.posts[-1]["_links"]["parent"] == {
        "href": f"/api/v3/work_packages/{7 if direct else 101}"
    }
    assert ("assignee" in provider.posts[-1]["_links"]) is direct
    assert provider.posts[-1]["estimatedTime"] == "PT6H"
    assert len({data["description"]["raw"] for data in provider.posts}) == len(provider.posts)
    assert [event.event_type for event in events] == [
        EventTypes.PM_DECOMPOSE_COMPLETED,
        EventTypes.PM_TASKS_READY_FOR_DEV,
    ]
    dev = events[1]
    assert [entry["id"] for entry in dev.payload["tasks"]] == ([101, 102] if direct else [102, 103])
    assert all(event.metadata.trace_id == "proposal-trace" for event in events)
    assert dev.payload["delivery_context"] == store.row.decompose_result["delivery_context"]
    assert store.row.decompose_result["openproject_write"]["dev_event_id"] == dev.event_id
    assert store.events == list(events)

    replay, extra_events = await run(
        store, provider, writer_types=writer_types, assignee_id=assignee_id
    )
    assert replay == result
    assert extra_events == ()
    assert len(store.events) == 2


@pytest.mark.parametrize(
    ("shape", "dropped_slots"),
    [
        pytest.param(shape, slots, id=f"{shape}-drop-{','.join(map(str, slots)) or 'none'}")
        for shape, slot_count in (("refinement", 2), ("wbs", 5))
        for loss_count in range(slot_count + 1)
        for slots in combinations(range(slot_count), loss_count)
    ],
)
async def test_uncertain_create_recovers_without_reposting(shape, dropped_slots):
    direct = shape == "refinement"
    approved = proposal(direct=direct)
    if direct:
        slots = [("Build API", 6, 267, 7, "")] * 2
    else:
        approved["subtasks"][0]["children"][1]["estimated_hours"] = 4
        approved["subtasks"].append(
            {"subject": "Follow-up story", "estimated_days": 1, "children": [task()]}
        )
        slots = [
            ("Story", 16, 272, 7, ""),
            ("Build API", 6, 267, 101, "Story"),
            ("Build API", 4, 267, 101, "Story"),
            ("Follow-up story", 8, 272, 7, ""),
            ("Build API", 6, 267, 104, "Follow-up story"),
        ]
    store = Store(approved)
    provider = OpenProject(store)
    provider_ids = list(range(101, 101 + len(slots)))
    dropped_ids = {provider_ids[position] for position in dropped_slots}
    private_response = "private provider response"

    async def lose_ack(wp_id):
        if wp_id in dropped_ids:
            raise TimeoutError(private_response)

    provider.on_create = lose_ack
    failure_events = []
    for position in dropped_slots:
        result, events = await run(store, provider)
        assert result["status"] == store.row.status == "write_failed"
        assert result["success"] is False
        story_count = sum(slot[2] == 272 for slot in slots[:position])
        assert (result["story_count"], result["task_count"]) == (
            story_count,
            position - story_count,
        )
        assert len(provider.posts) == position + 1
        markers = [post["description"]["raw"] for post in provider.posts]
        journal = store.row.decompose_result["openproject_write"]
        assert journal["confirmed_ids"] == provider_ids[:position]
        assert journal["confirmed_markers"] == markers[:-1]
        assert journal["pending_marker"] == markers[-1]
        assert journal["dev_event_id"] is None
        assert [event.event_type for event in events] == [EventTypes.PM_DECOMPOSE_COMPLETED]
        assert events[0].payload == {
            "wp_id": 7,
            "status": "write_failed",
            "user_story_count": story_count,
            "task_count": position - story_count,
        }
        assert private_response not in repr((result, journal, events))
        failure_events.extend(events)
        assert store.events == failure_events

    result, events = await run(store, provider)
    assert result["status"] == store.row.status == "approved"
    assert result["success"] is True
    assert (result["story_count"], result["task_count"]) == ((0, 2) if direct else (2, 3))
    assert [
        (post["subject"], post["estimatedTime"], post["_links"]["type"], post["_links"]["parent"])
        for post in provider.posts
    ] == [
        (
            title,
            f"PT{hours}H",
            {"href": f"/api/v3/types/{kind}"},
            {"href": f"/api/v3/work_packages/{parent_id}"},
        )
        for title, hours, kind, parent_id, _ in slots
    ]
    assert [event.event_type for event in events] == [
        EventTypes.PM_DECOMPOSE_COMPLETED,
        EventTypes.PM_TASKS_READY_FOR_DEV,
    ]
    assert store.events == [*failure_events, *events]
    dev = events[1]
    assert [
        (entry["id"], entry["title"], entry["estimated_hours"], entry["parent_story"])
        for entry in dev.payload["tasks"]
    ] == [
        (wp_id, title, hours, parent_story)
        for wp_id, (title, hours, kind, _, parent_story) in zip(provider_ids, slots, strict=True)
        if kind == 267
    ]
    journal = store.row.decompose_result["openproject_write"]
    markers = [post["description"]["raw"] for post in provider.posts]
    assert journal["confirmed_ids"] == provider_ids
    assert journal["confirmed_markers"] == markers
    assert len(set(markers)) == len(markers)
    assert journal["pending_marker"] is None
    assert journal["dev_event_id"] == dev.event_id

    terminal_state = deepcopy((store.row, provider.posts, provider.packages))
    for _ in range(2):
        assert await run(store, provider) == (result, ())
        assert (store.row, provider.posts, provider.packages) == terminal_state
        assert store.events == [*failure_events, *events]


async def test_exact_marker_required_and_repeated_absence_does_not_stage_events():
    result = proposal(direct=True)
    result["openproject_write"]["pending_marker"] = "missing-marker"
    store = Store(result)
    provider = OpenProject(store)
    provider.packages[99] = {
        "id": 99,
        "subject": task()["subject"],
        "description": {"raw": "another-marker"},
        "_links": {
            "project": provider.project_link,
            "parent": {"href": "/api/v3/work_packages/7"},
            "type": {"href": "/api/v3/types/267"},
        },
    }

    before = deepcopy(store.row)
    first, events = await run(store, provider)
    assert first["status"] == "writing"
    assert events == ()
    second, events = await run(store, provider)
    assert second == first
    assert events == ()
    assert provider.posts == []
    assert store.row == before
    assert store.events == []


@pytest.mark.parametrize("durable", [True, False])
async def test_lost_reservation_ack_never_authorizes_post(durable):
    store = Store(proposal(direct=True))
    provider = OpenProject(store)

    def lose_ack(transaction):
        if transaction.row.decompose_result["openproject_write"]["pending_marker"]:
            raise RuntimeError("reservation failed")

    if durable:
        store.after_commit = lose_ack
    else:
        store.before_commit = lose_ack

    result, events = await run(store, provider)
    assert result["status"] == "writing"
    assert events == ()
    assert provider.posts == []

    store.after_commit = store.before_commit = None
    retried, _ = await run(store, provider)
    assert retried["success"] is (not durable)
    assert len(provider.posts) == (0 if durable else 2)


async def test_lost_final_ack_reads_approved_and_keeps_single_outbox_release():
    store = Store(proposal(direct=True))
    provider = OpenProject(store)

    def lose_ack(transaction):
        if transaction.row.status == "approved":
            raise RuntimeError("finalization acknowledgement lost")

    store.after_commit = lose_ack

    result, events = await run(store, provider)
    assert result["success"] is True
    assert events == ()
    assert len(store.events) == 2
    assert (await run(store, provider)) == (result, ())
    assert len(store.events) == 2
    assert len(provider.posts) == 2


@pytest.mark.parametrize("fail_during_recovery", [False, True])
async def test_confirmed_receipt_releases_despite_concurrent_sender_failure(
    monkeypatch, fail_during_recovery
):
    result = proposal(direct=True)
    result["subtasks"].pop()
    store = Store(result)
    provider = OpenProject(store)
    created = asyncio.Event()
    release_ack = asyncio.Event()

    async def lose_ack(_wp_id):
        created.set()
        await release_ack.wait()
        raise TimeoutError("provider acknowledgement lost")

    provider.on_create = lose_ack
    sender = asyncio.create_task(run(store, provider))
    if fail_during_recovery:
        get_package = provider.get_work_package

        async def read_package(wp_id):
            package = await get_package(wp_id)
            if wp_id == 101:
                release_ack.set()
                await asyncio.wait_for(sender, 2)
            return package

        monkeypatch.setattr(provider, "get_work_package", read_package)

    try:
        await asyncio.wait_for(created.wait(), 2)
        recovered, recovery_events = await asyncio.wait_for(run(store, provider), 2)
        assert recovered["success"] is True
        assert len(recovery_events) == 2
    finally:
        release_ack.set()
        sent, sender_events = await asyncio.wait_for(sender, 2)

    assert sent["status"] == ("write_failed" if fail_during_recovery else "approved")
    assert len(sender_events) == (1 if fail_during_recovery else 0)
    assert len(provider.posts) == 1
    assert store.events == [*sender_events, *recovery_events]


@pytest.mark.parametrize(
    "override",
    [
        {"record_id": 10},
        {"project_id": 16},
        {"assignee_id": None},
        {"approved_by": "another-operator"},
        {"wbs_result": {**proposal(), "proposal_id": "stale"}},
    ],
)
async def test_stale_authorized_snapshot_cannot_write(override):
    store = Store(proposal())
    provider = OpenProject(store)

    result, events = await run(store, provider, **override)

    assert result["success"] is False
    assert events == ()
    assert provider.posts == []
    assert store.row.status == "writing"


@pytest.mark.parametrize("stage", ["receipt", "release"])
async def test_failed_local_commit_restarts_from_durable_progress(stage):
    store = Store(proposal(direct=True))
    provider = OpenProject(store)

    def rollback(transaction):
        progress = transaction.row.decompose_result["openproject_write"]
        if (
            stage == "receipt" and progress["confirmed_ids"]
        ) or transaction.row.status == "approved":
            raise RuntimeError("local transaction rolled back")

    store.before_commit = rollback
    result, events = await run(store, provider)

    assert result["status"] == "writing"
    assert events == ()
    assert store.events == []
    assert len(provider.posts) == (1 if stage == "receipt" else 2)

    store.before_commit = None
    retried, events = await run(store, provider)

    assert retried["success"] is True
    assert len(provider.posts) == 2
    assert len(events) == 2


@pytest.mark.parametrize("bad_id", [True, "101", 0, 7])
async def test_rejects_invalid_posted_provider_id(bad_id):
    store = Store(proposal(direct=True))
    provider = OpenProject(store)
    provider.create_response = lambda _wp_id: {"id": bad_id}

    result, events = await run(store, provider)

    assert result["status"] == "write_failed"
    assert [event.event_type for event in events] == [EventTypes.PM_DECOMPOSE_COMPLETED]
    assert len(provider.posts) == 1
    assert store.row.decompose_result["openproject_write"]["confirmed_ids"] == []


@pytest.mark.parametrize("child_id", [2_147_483_647, 2_147_483_648])
async def test_verified_provider_id_must_fit_the_dev_store(child_id):
    plan = proposal(direct=True)
    plan["subtasks"].pop()
    store = Store(plan)
    provider = OpenProject(store)

    async def assign_id(wp_id):
        provider.packages[child_id] = {**provider.packages.pop(wp_id), "id": child_id}

    provider.on_create = assign_id
    provider.create_response = lambda _: {"id": child_id}

    result, events = await run(store, provider)

    if child_id == 2_147_483_647:
        assert result["status"] == "approved"
        assert events[-1].payload["tasks"][0]["id"] == child_id
    else:
        assert result["status"] == "write_failed"
        assert [event.event_type for event in events] == [EventTypes.PM_DECOMPOSE_COMPLETED]
        assert store.row.decompose_result["openproject_write"]["confirmed_ids"] == []
        assert (await run(store, provider))[0]["status"] == "write_failed"
    assert len(provider.posts) == 1


@pytest.mark.parametrize("status", ["writing", "write_failed", "approved"])
async def test_historical_oversized_id_never_restarts_a_write(status):
    plan = proposal(direct=True)
    plan["subtasks"].pop()
    plan["openproject_write"].update(
        confirmed_ids=[2_147_483_648],
        confirmed_markers=["original-marker"],
        dev_event_id="original-release" if status == "approved" else None,
    )
    store = Store(plan)
    store.row.status = status
    before = deepcopy(store.row)
    provider = OpenProject(store)

    outcome, events = await run(store, provider)

    assert outcome["success"] is (status == "approved")
    assert (store.row, events, provider.posts) == (before, (), [])


@pytest.mark.parametrize(
    "field", ["subject", "marker", "project", "parent", "type", "assignee", "missing_assignee"]
)
async def test_mismatched_canonical_provider_receipt_preserves_reservation(field):
    store = Store(proposal(direct=True))
    provider = OpenProject(store)

    async def alter_receipt(wp_id):
        package = provider.packages[wp_id]
        if field == "subject":
            package["subject"] += " changed"
        elif field == "marker":
            package["description"]["raw"] = "wrong-marker"
        elif field == "missing_assignee":
            del package["_links"]["assignee"]
        else:
            package["_links"][field]["href"] += "0"

    provider.on_create = alter_receipt

    result, events = await run(store, provider)
    assert result["status"] == "write_failed"
    assert [event.event_type for event in events] == [EventTypes.PM_DECOMPOSE_COMPLETED]
    assert len(provider.posts) == 1
    assert store.row.decompose_result["openproject_write"]["confirmed_ids"] == []

    result, events = await run(store, provider)
    assert result["status"] == "write_failed"
    assert events == ()
    assert len(provider.posts) == 1


@pytest.mark.parametrize("posted_assignee", [None, "/api/v3/users/43"])
async def test_create_receipt_uses_approved_assignee(posted_assignee):
    plan = proposal(direct=True)
    plan["subtasks"].pop()
    store = Store(plan)
    provider = OpenProject(store)

    def create_response(wp_id):
        response = deepcopy(provider.packages[wp_id])
        if posted_assignee is None:
            del response["_links"]["assignee"]
        else:
            response["_links"]["assignee"]["href"] = posted_assignee
        return response

    provider.create_response = create_response
    if posted_assignee is None:
        async def change_canonical_assignee(wp_id):
            provider.packages[wp_id]["_links"]["assignee"]["href"] = "/api/v3/users/43"

        provider.on_create = change_canonical_assignee

    result, failure_events = await run(store, provider)

    assert result["status"] == "write_failed"
    assert [event.event_type for event in failure_events] == [EventTypes.PM_DECOMPOSE_COMPLETED]
    journal = store.row.decompose_result["openproject_write"]
    assert journal["confirmed_ids"] == []
    assert journal["dev_event_id"] is None
    assert journal["pending_marker"] == provider.posts[0]["description"]["raw"]
    assert store.events == list(failure_events)

    provider.packages[101]["_links"]["assignee"]["href"] = "/api/v3/users/42"
    recovered, events = await run(store, provider)

    assert recovered["status"] == "approved"
    assert events[-1].event_type == EventTypes.PM_TASKS_READY_FOR_DEV
    assert events[-1].payload["tasks"][0]["id"] == 101
    assert store.events == [*failure_events, *events]
    assert len(provider.posts) == 1


async def test_parent_project_mismatch_blocks_writes():
    store = Store(proposal())
    provider = OpenProject(store)
    provider.packages[7]["_links"]["project"]["href"] += "0"

    result, _ = await run(store, provider)

    assert result["status"] == "write_failed"
    assert provider.posts == []


async def test_release_preserves_the_longest_dev_title():
    plan = proposal(direct=True)
    title = "é" * 200
    plan["subtasks"] = [task(title)]
    store = Store(plan)

    outcome, events = await run(store, OpenProject(store))

    assert outcome["success"] is True
    assert events[-1].payload["tasks"][0]["title"] == title


@pytest.mark.parametrize(
    "invalid",
    [[], [task()] * 11, [task(" ")], [task("x" * 201)], [{"subject": "Task", "estimated_hours": True}]],
)
async def test_invalid_refinement_plan_fails_before_provider_io(invalid):
    result = proposal(direct=True)
    result["subtasks"] = invalid
    store = Store(result)
    provider = OpenProject(store)

    outcome, _ = await run(store, provider)

    assert outcome["status"] == "write_failed"
    assert provider.posts == []


@pytest.mark.parametrize(
    "assignee_href", ["/api/v3/users/42", "/api/v3/users/43", None],
    ids=["matching", "wrong", "missing"],
)
async def test_abbreviated_collection_is_resolved_by_id(assignee_href):
    store = Store(proposal(direct=True))
    provider = OpenProject(store)

    async def lose_first_ack(wp_id):
        if wp_id == 101:
            raise TimeoutError

    provider.on_create = lose_first_ack
    failed, failure_events = await run(store, provider)
    assert failed["status"] == "write_failed"
    assert [event.event_type for event in failure_events] == [EventTypes.PM_DECOMPOSE_COMPLETED]

    provider.list_projection = lambda packages: [{"id": package["id"]} for package in packages]
    links = provider.packages[101]["_links"]
    approved_assignee = links.pop("assignee")
    if assignee_href is not None:
        links["assignee"] = {"href": assignee_href}
    if links.get("assignee") != approved_assignee:
        before = deepcopy(store.row)
        result, events = await run(store, provider)
        assert result["status"] == "write_failed"
        assert events == ()
        assert store.row == before
        assert store.events == list(failure_events)
        assert len(provider.posts) == 1

    links["assignee"] = approved_assignee
    result, events = await run(store, provider)

    assert result["success"] is True
    assert events[-1].event_type == EventTypes.PM_TASKS_READY_FOR_DEV
    assert [entry["id"] for entry in events[-1].payload["tasks"]] == [101, 102]
    assert store.events == [*failure_events, *events]
    assert len(provider.posts) == 2


async def test_recovery_refuses_duplicate_exact_marker():
    store = Store(proposal(direct=True))
    provider = OpenProject(store)

    async def lose_ack(_wp_id):
        raise TimeoutError

    provider.on_create = lose_ack
    await run(store, provider)
    provider.packages[123] = {**provider.packages[101], "id": 123}

    result, events = await run(store, provider)

    assert result["status"] == "write_failed"
    assert events == ()
    assert len(provider.posts) == 1


@pytest.mark.parametrize("field", ["marker", "assignee", "missing_assignee"])
async def test_changed_confirmed_ancestor_blocks_recovery(field):
    store = Store(proposal())
    provider = OpenProject(store)

    async def lose_ack(wp_id):
        if wp_id == 102:
            raise TimeoutError

    provider.on_create = lose_ack
    failed, failure_events = await run(store, provider)
    assert failed["status"] == "write_failed"
    assert [event.event_type for event in failure_events] == [EventTypes.PM_DECOMPOSE_COMPLETED]
    before = deepcopy(store.row)
    assert before.decompose_result["openproject_write"]["confirmed_ids"] == [101]
    original_receipt = deepcopy(provider.packages[101])
    if field == "marker":
        provider.packages[101]["description"]["raw"] = "changed-marker"
    elif field == "assignee":
        provider.packages[101]["_links"]["assignee"]["href"] = "/api/v3/users/43"
    else:
        del provider.packages[101]["_links"]["assignee"]

    result, events = await run(store, provider)

    assert result["status"] == "write_failed"
    assert events == ()
    assert store.row == before
    assert store.events == list(failure_events)
    assert len(provider.posts) == 2

    provider.packages[101] = original_receipt
    result, events = await run(store, provider)

    assert result["status"] == "approved"
    assert events[-1].event_type == EventTypes.PM_TASKS_READY_FOR_DEV
    assert [entry["id"] for entry in events[-1].payload["tasks"]] == [102, 103]
    assert store.events == [*failure_events, *events]
    assert len(provider.posts) == 3


async def test_retry_can_resume_after_zero_match_before_sender_reply():
    result = proposal(direct=True)
    result["subtasks"].pop()
    store = Store(result)
    provider = OpenProject(store)
    sent = asyncio.Event()
    release_ack = asyncio.Event()

    async def delayed_visibility(wp_id):
        package = provider.packages.pop(wp_id)
        sent.set()
        await release_ack.wait()
        provider.packages[wp_id] = package

    provider.on_create = delayed_visibility
    sender = asyncio.create_task(run(store, provider))
    try:
        await asyncio.wait_for(sent.wait(), 2)
        before = deepcopy(store.row)
        pending, events = await asyncio.wait_for(run(store, provider), 2)
        assert pending["status"] == "writing"
        assert events == ()
        assert store.row == before
        assert store.events == []
    finally:
        release_ack.set()
        recovered, events = await asyncio.wait_for(sender, 2)

    assert recovered["success"] is True
    assert len(events) == 2
    assert len(provider.posts) == 1


@pytest.mark.parametrize("provider_read", ["empty", "unavailable_type", "matching_receipt"])
async def test_retry_after_reservation_fences_sender_only_on_confirmed_receipt(provider_read):
    result = proposal(direct=True)
    result["subtasks"].pop()
    store = Store(result)
    provider = OpenProject(store)
    reserved = asyncio.Event()
    release_sender = asyncio.Event()

    async def pause_sender_after_reservation():
        marker = store.row.decompose_result["openproject_write"]["pending_marker"]
        if asyncio.current_task() is sender and marker:
            reserved.set()
            await release_sender.wait()

    store.after_transaction = pause_sender_after_reservation
    sender = asyncio.create_task(run(store, provider))
    try:
        await asyncio.wait_for(reserved.wait(), 2)
        before = deepcopy(store.row)
        marker = store.row.decompose_result["openproject_write"]["pending_marker"]
        assert marker
        if provider_read == "unavailable_type":
            provider.type_ids = frozenset()
        if provider_read == "matching_receipt":
            provider.packages[101] = {
                "id": 101,
                "subject": task()["subject"],
                "description": {"raw": marker},
                "_links": {
                    "project": provider.project_link,
                    "parent": {"href": "/api/v3/work_packages/7"},
                    "type": {"href": "/api/v3/types/267"},
                    "assignee": {"href": "/api/v3/users/42"},
                },
            }
        retried, retry_events = await asyncio.wait_for(run(store, provider), 2)
        assert provider.posts == []
        if provider_read == "matching_receipt":
            assert retried["status"] == "approved"
            assert len(retry_events) == 2
        else:
            assert retried["status"] == "writing"
            assert retry_events == ()
            assert store.row == before
            assert store.events == []
    finally:
        release_sender.set()
        sent, sender_events = await asyncio.wait_for(sender, 2)

    assert sent["status"] == store.row.status == "approved"
    if provider_read == "matching_receipt":
        assert sender_events == ()
        assert provider.posts == []
    else:
        assert len(sender_events) == 2
        assert len(provider.posts) == 1
        assert provider.posts[0]["description"]["raw"] == marker
    assert [event.event_type for event in store.events] == [
        EventTypes.PM_DECOMPOSE_COMPLETED,
        EventTypes.PM_TASKS_READY_FOR_DEV,
    ]


async def test_missing_project_type_leaves_no_legacy_post_or_reservation():
    store = Store(proposal())
    provider = OpenProject(store)
    provider.type_ids = frozenset({267})

    result, events = await run(store, provider)

    assert result["status"] == "write_failed"
    assert [event.event_type for event in events] == [EventTypes.PM_DECOMPOSE_COMPLETED]
    assert provider.posts == []
    journal = store.row.decompose_result["openproject_write"]
    assert journal["reconciliation_reason"] == "provider_ancestry_unverified"
    assert journal["pending_marker"] is None
