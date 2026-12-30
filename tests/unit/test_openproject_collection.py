"""Check the OpenProject work-package collection contract."""

from functools import partial
from itertools import product
from unittest.mock import AsyncMock

import httpx
import pytest

from scripts import batch_task_check
from shared.integrations.openproject.client import OpenProjectClient, OpenProjectCollectionError
from shared.schemas.event import EventTypes
from shared.schemas.event_payloads import SyncTaskNeedsDecomposePayload


@pytest.fixture
async def openproject_client(monkeypatch):
    client = OpenProjectClient(base_url="https://openproject.example", api_key="fixture-key")

    def with_transport(handler):
        transport = httpx.MockTransport(handler)
        monkeypatch.setattr(httpx, "AsyncClient", partial(httpx.AsyncClient, transport=transport))
        return client

    yield with_transport
    await client.close()


def collection(ids, *, offset=1, page_size=2, total=3):
    return {
        "_type": "WorkPackageCollection",
        "total": total,
        "count": len(ids),
        "pageSize": page_size,
        "offset": offset,
        "_embedded": {"elements": [{"id": wp_id} for wp_id in ids]},
        "_links": {"self": {"href": f"/api/v3/work_packages?offset={offset}"}},
    }


async def test_full_collection_uses_the_server_page_size_and_preserves_scope(openproject_client):
    requests = []
    filters = '[{"status":{"operator":"o","values":[]}}]'

    def respond(request):
        requests.append(request)
        page = request.url.params.get("offset")
        if page == "2":
            return httpx.Response(200, json=collection([4], offset=2))

        first_page = collection([7, 91])
        first_page["_type"] = "Collection"
        first_page["_links"]["nextByOffset"] = {
            "href": "https://unrelated.example/api/v3/work_packages?offset=2"
        }
        return httpx.Response(200, json=first_page)

    client = openproject_client(respond)
    first_page = await client.get_work_packages(project_id=31, filters=filters)
    assert [wp["id"] for wp in first_page] == [7, 91]
    assert [dict(request.url.params) for request in requests] == [
        {"pageSize": "100", "filters": filters},
    ]

    requests.clear()
    rows = await client.get_all_work_packages(project_id=31, filters=filters)

    assert [wp["id"] for wp in rows] == [7, 91, 4]
    assert [dict(request.url.params) for request in requests] == [
        {"offset": "1", "pageSize": "100", "sortBy": '[["id","asc"]]', "filters": filters},
        {"offset": "2", "pageSize": "2", "sortBy": '[["id","asc"]]', "filters": filters},
    ]
    assert {request.url.host for request in requests} == {"openproject.example"}
    assert {request.url.path for request in requests} == {"/api/v3/projects/31/work_packages"}
    assert all(request.headers["Authorization"].startswith("Basic ") for request in requests)


async def test_bounded_collection_keeps_the_caller_limit(openproject_client):
    requests = []

    def respond(request):
        requests.append(request)
        return httpx.Response(200, json=collection([7], page_size=1))

    client = openproject_client(respond)

    assert await client.get_work_packages(page_size=1) == [{"id": 7}]
    assert [dict(request.url.params) for request in requests] == [{"pageSize": "1"}]


@pytest.mark.parametrize("width", [1, 2, 5, 100])
@pytest.mark.parametrize("total", range(11))
@pytest.mark.parametrize("semantic_order", [False, True])
async def test_full_collection_returns_each_record_once(openproject_client, width, total, semantic_order):
    ids = list(range(101, 101 + total * 2, 2))
    if semantic_order:
        ids = ids[1::2] + ids[::2]
    requested_pages = []

    def respond(request):
        assert request.url.path == "/api/v3/work_packages"
        offset = int(request.url.params["offset"])
        page_size = min(int(request.url.params["pageSize"]), width)
        requested_pages.append(offset)
        start = (offset - 1) * page_size
        page = collection(ids[start : start + page_size], offset=offset, page_size=page_size, total=total)
        return httpx.Response(200, json=page)

    rows = await openproject_client(respond).get_all_work_packages()

    assert [wp["id"] for wp in rows] == ids
    page_count = max(1, len(range(0, total, width)))
    assert requested_pages == list(range(1, page_count + 1))


@pytest.mark.parametrize(
    "last_page",
    [
        pytest.param({"offset": 1}, id="repeated-page"),
        pytest.param({"offset": "2"}, id="string-offset"),
        pytest.param({"total": 2}, id="shrinking-total"),
        pytest.param({"total": 4}, id="growing-total"),
        pytest.param({"pageSize": 0}, id="zero-page-size"),
        pytest.param({"pageSize": 1}, id="smaller-page-size"),
        pytest.param({"pageSize": 3}, id="larger-page-size"),
        pytest.param({"count": True}, id="boolean-count"),
        pytest.param({"count": 2}, id="count-mismatch"),
        pytest.param({"count": 0, "_embedded": {"elements": []}}, id="missing-final-record"),
        pytest.param(
            {"count": 2, "_embedded": {"elements": [{"id": 150}, {"id": 162}]}},
            id="extra-record",
        ),
        pytest.param({"_embedded": {}}, id="missing-elements"),
        pytest.param({"_embedded": {"elements": {"id": 150}}}, id="malformed-elements"),
        pytest.param({"_embedded": {"elements": [7]}}, id="malformed-record"),
        pytest.param({"_embedded": {"elements": [{}]}}, id="missing-id"),
        pytest.param({"_embedded": {"elements": [{"id": True}]}}, id="invalid-id"),
        pytest.param({"_embedded": {"elements": [{"id": 91}]}}, id="duplicate-id"),
        pytest.param({"_type": "Error"}, id="error-body"),
    ],
)
async def test_full_collection_rejects_an_invalid_later_page(openproject_client, last_page):
    responses = iter([collection([7, 91]), collection([150], offset=2) | last_page])
    client = openproject_client(lambda request: httpx.Response(200, json=next(responses)))

    with pytest.raises(OpenProjectCollectionError):
        await client.get_all_work_packages()


@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(403, json={"message": "synthetic-private-diagnostic"}),
        httpx.Response(200, content=b"synthetic-private-diagnostic"),
        httpx.Response(200, json=[]),
    ],
    ids=["http-error", "invalid-json", "invalid-collection"],
)
async def test_full_collection_redacts_failed_later_page(openproject_client, response):
    responses = iter([httpx.Response(200, json=collection([7, 91])), response])
    client = openproject_client(lambda request: next(responses))

    with pytest.raises(OpenProjectCollectionError) as error:
        await client.get_all_work_packages()

    assert "synthetic-private-diagnostic" not in str(error.value)


@pytest.mark.parametrize("valid", [True, False], ids=["complete", "truncated"])
async def test_batch_checks_for_children_across_all_pages(
    openproject_client, monkeypatch, capsys, valid
):
    def respond(request):
        assert request.url.path == "/api/v3/projects/72/work_packages"
        if request.url.params["offset"] == "1":
            first = collection(range(1, 101), page_size=100, total=101)
            first["_embedded"]["elements"][0].update(
                subject="Parent", _links={"type": {"title": "Task"}}
            )
            return httpx.Response(200, json=first)

        last = collection([101] if valid else [], offset=2, page_size=100, total=101)
        if valid:
            last["_embedded"]["elements"][0].update(
                subject="synthetic-private-child-subject",
                _links={"type": {"title": "Task"}, "parent": {"href": "/api/v3/work_packages/1"}},
            )
        return httpx.Response(200, json=last)

    client = openproject_client(respond)
    bus = AsyncMock()
    monkeypatch.setattr(batch_task_check, "get_op_client", lambda: client)
    monkeypatch.setattr(batch_task_check, "event_bus", bus)

    if not valid:
        with pytest.raises(OpenProjectCollectionError):
            await batch_task_check.main()
        bus.connect.assert_not_awaited()
        bus.publish.assert_not_awaited()
        return

    await batch_task_check.main()

    bus.publish.assert_awaited_once()
    event = bus.publish.await_args.args[0]
    assert event.payload["wp_id"] == 101
    captured = capsys.readouterr()
    assert "synthetic-private-child-subject" not in captured.out + captured.err


@pytest.mark.parametrize(
    "invalid_href", ["/api/v3/groups/42", "synthetic-private-malformed-link"],
    ids=["group-link", "malformed-link"],
)
async def test_batch_skips_invalid_assignees_and_publishes_later_tasks(
    monkeypatch, capsys, invalid_href
):
    client = AsyncMock()
    client.get_all_work_packages.return_value = [
        {
            "id": 101,
            "subject": "synthetic-private-subject",
            "description": {"raw": "synthetic-private-description"},
            "_links": {
                "type": {"title": "Task"},
                "assignee": {"title": "synthetic-private-assignee", "href": invalid_href},
                "project": {"title": "synthetic-private-project"},
            },
        },
        {
            "id": 102,
            "subject": "Synthetic bug",
            "_links": {"type": {"title": "Bug"}, "assignee": {"href": True}},
        },
        {
            "id": 103,
            "subject": "Synthetic task",
            "_links": {"type": {"title": "Task"}, "assignee": {"href": "/api/v3/users/42"}},
        },
    ]
    bus = AsyncMock()
    monkeypatch.setattr(batch_task_check, "get_op_client", lambda: client)
    monkeypatch.setattr(batch_task_check, "event_bus", bus)

    await batch_task_check.main()

    client.get_all_work_packages.assert_awaited_once_with(project_id=72)
    bus.disconnect.assert_awaited_once()
    bus.publish.assert_awaited_once()
    event = bus.publish.await_args.args[0]
    assert event.event_type == EventTypes.SYNC_TASK_NEEDS_DECOMPOSE
    assert (event.payload["wp_id"], event.payload["assignee_id"]) == (103, 42)
    captured = capsys.readouterr()
    output = captured.out + captured.err
    assert "synthetic-private" not in output
    assert invalid_href not in output


@pytest.mark.parametrize("published", product((False, True), repeat=3))
async def test_batch_preserves_user_ids_and_counts_publications(
    openproject_client, monkeypatch, capsys, published
):
    page = collection([101, 102, 103], page_size=3)
    links = [
        {"href": None, "title": None},
        {"href": "/api/v3/users/42", "title": None},
        {"href": "/api/v3/users/43", "title": "synthetic-private-assignee"},
    ]
    for row, link in zip(page["_embedded"]["elements"], links, strict=True):
        row.update(
            subject="synthetic-private-subject",
            _links={"type": {"title": "Task"}, "assignee": link},
        )
    client = openproject_client(lambda request: httpx.Response(200, json=page))
    bus = AsyncMock()
    bus.publish.side_effect = published
    monkeypatch.setattr(batch_task_check, "get_op_client", lambda: client)
    monkeypatch.setattr(batch_task_check, "event_bus", bus)

    await batch_task_check.main()

    bus.disconnect.assert_awaited_once()
    captured = capsys.readouterr()
    assert "synthetic-private" not in captured.out + captured.err
    assert f"Total: {sum(published)} task check events published" in captured.out
    payloads = [
        SyncTaskNeedsDecomposePayload.model_validate(call.args[0].payload)
        for call in bus.publish.await_args_list
    ]
    assert [(p.wp_id, p.assignee, p.assignee_id) for p in payloads] == [
        (101, "", None),
        (102, "", 42),
        (103, "synthetic-private-assignee", 43),
    ]


async def test_project_types_are_scoped_to_the_project(openproject_client):
    def respond(request):
        assert request.method == "GET"
        assert request.url.path == "/api/v3/projects/31/types"
        return httpx.Response(200, json={"_embedded": {"elements": [{"id": 1}, {"id": 6}]}})

    assert await openproject_client(respond).get_project_type_ids(31) == {1, 6}


@pytest.mark.parametrize("elements", [None, [{}], [{"id": True}], [{"id": -1}], [{"id": "6"}]])
async def test_project_types_reject_malformed_elements(openproject_client, elements):
    client = openproject_client(
        lambda request: httpx.Response(200, json={"_embedded": {"elements": elements}})
    )

    with pytest.raises(ValueError, match="openproject_project_types_invalid"):
        await client.get_project_type_ids(31)
