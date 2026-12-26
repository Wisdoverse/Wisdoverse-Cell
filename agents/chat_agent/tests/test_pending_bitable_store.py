"""Check how the pending Bitable store handles invalid proposals and Redis errors."""

import json
from unittest.mock import AsyncMock, MagicMock

import pytest
from redis.asyncio import Redis
from redis.exceptions import ConnectionError

from agents.chat_agent.adapters.pending_bitable_store import RedisPendingBitableStore

ACTION_ID = "c6236735-5f91-4ed7-a625-6b11462f7221"
REVIEWED = {
    "operation": "update",
    "proposer_id": "ou_owner",
    "table_id": "tbl_reviewed",
    "record_id": "rec_reviewed",
    "approved_fields": {"Status": "Done"},
}


@pytest.fixture
def redis_pipeline():
    client = MagicMock(spec=Redis)
    pipeline = client.pipeline.return_value
    pipeline.__aenter__.return_value = pipeline
    pipeline.get = AsyncMock()
    pipeline.watch = AsyncMock()
    pipeline.execute = AsyncMock(return_value=[1])
    return RedisPendingBitableStore(client), pipeline


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "raw",
    [
        b"invalid JSON",
        json.dumps({key: value for key, value in REVIEWED.items() if key != "operation"}),
        json.dumps({**REVIEWED, "proposer_id": " "}),
        json.dumps({**REVIEWED, "table_id": ""}),
        json.dumps({**REVIEWED, "record_id": ""}),
        json.dumps({**REVIEWED, "approved_fields": {}}),
        json.dumps({**REVIEWED, "approved_fields": {"Status": None}}),
        json.dumps({**REVIEWED, "approved_fields": {"Link": {"text": None}}}),
        json.dumps({**REVIEWED, "approved_fields": {"Tags": ["Ready", None]}}),
        json.dumps({**REVIEWED, "approved_fields": {"Details": [{"Tags": [None]}]}}),
        json.dumps({
            **{key: value for key, value in REVIEWED.items() if key != "approved_fields"},
            "fields": {"Status": "Done"},
        }),
    ],
    ids=[
        "invalid-json", "legacy", "blank-owner", "blank-table", "blank-record",
        "empty-fields", "null-only-fields", "null-in-object", "null-in-array",
        "null-in-mixed-containers", "unreviewed-fields",
    ],
)
async def test_invalid_stored_proposal_cannot_be_claimed(redis_pipeline, raw):
    store, pipeline = redis_pipeline
    pipeline.get.return_value = raw

    assert await store.claim(ACTION_ID, "ou_owner", "update") is None
    pipeline.delete.assert_not_called()


@pytest.mark.asyncio
async def test_pending_proposal_claim_preserves_reviewed_fields(redis_pipeline):
    store, pipeline = redis_pipeline
    fields = {"Status": "Done", "Details": {"Tags": [False, 0, "null", []]}}
    pipeline.get.return_value = json.dumps({**REVIEWED, "approved_fields": fields})

    proposal = await store.claim(ACTION_ID, "ou_owner", "update")

    assert proposal is not None
    assert json.dumps(proposal.approved_fields, sort_keys=True) == json.dumps(fields, sort_keys=True)
    pipeline.delete.assert_called_once_with(f"pending_op:{ACTION_ID}")


@pytest.mark.asyncio
async def test_create_proposal_cannot_contain_record_id(redis_pipeline):
    store, pipeline = redis_pipeline
    pipeline.get.return_value = json.dumps({**REVIEWED, "operation": "create"})

    assert await store.claim(ACTION_ID, "ou_owner", "create") is None
    pipeline.delete.assert_not_called()


@pytest.mark.asyncio
async def test_invalid_action_id_never_reaches_redis(redis_pipeline):
    store, pipeline = redis_pipeline

    assert await store.claim("invalid", "ou_owner", "update") is None
    pipeline.watch.assert_not_awaited()


@pytest.mark.asyncio
async def test_claim_fails_closed_when_redis_disconnects(redis_pipeline):
    store, pipeline = redis_pipeline
    pipeline.get.return_value = json.dumps(REVIEWED)
    pipeline.execute = AsyncMock(side_effect=ConnectionError("Private Redis address"))

    assert await store.claim(ACTION_ID, "ou_owner", "update") is None
    pipeline.execute.assert_awaited_once()
