"""Real PostgreSQL ownership, replay and interrupted native executor coverage."""

import asyncio
import os
from contextlib import asynccontextmanager
from importlib import import_module
from itertools import product
from uuid import uuid4

import pytest
from sqlalchemy import null, select, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from shared.app.native_executor import NativeExecutorUseCase, request_digest
from shared.core.native_executor import NativeExecutorError
from shared.infra.native_executor_store import SqlAlchemyNativeExecutorLedger
from shared.protocols.executor import ExecutorRequest, ExecutorResponse

DATABASE_URL = os.environ.get("TEST_DATABASE_URL", "")
pytestmark = [
    pytest.mark.asyncio,
    pytest.mark.skipif(
        not DATABASE_URL.startswith("postgresql"),
        reason="TEST_DATABASE_URL must provide disposable PostgreSQL",
    ),
]
OWNERS = [
    ("requirement_manager", "ingest"),
    ("pjm_agent", "get_decompose"),
    ("dev_agent", "get_task_status"),
    ("qa_agent", "run"),
]


@asynccontextmanager
async def _ledger(owner):
    schema = "native_executor_test_" + uuid4().hex
    admin = create_async_engine(DATABASE_URL)
    async with admin.begin() as connection:
        await connection.execute(text(f'CREATE SCHEMA "{schema}"'))
    engine = create_async_engine(
        DATABASE_URL, connect_args={"server_settings": {"search_path": schema}}
    )
    table = import_module(f"agents.{owner}.db.executor_ledger").executor_table
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    ledger = SqlAlchemyNativeExecutorLedger(sessions, table)
    try:
        await ledger.initialize()
        yield ledger, sessions, table
    finally:
        await engine.dispose()
        async with admin.begin() as connection:
            await connection.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
        await admin.dispose()


def _command(action):
    return ExecutorRequest(
        schema_version="1.0",
        company_id="cmp_native_pg",
        agent_id="delivery-role",
        run_id="run-native-pg",
        action="wakeup",
        input={"action": action},
        max_cost_usd=0.5,
    )


def _use_case(ledger, handler, action):
    return NativeExecutorUseCase(
        ledger,
        handler,
        runtime_id="native-owner",
        company_id="cmp_native_pg",
        allowed_actions=frozenset({action}),
    )


@pytest.mark.parametrize("owner,action", OWNERS)
async def test_postgres_native_executor_competing_claims_and_restart_replay(owner, action):
    async with _ledger(owner) as (ledger, sessions, table):
        entered, release = asyncio.Event(), asyncio.Event()
        effects = []

        async def handler(_):
            effects.append("effect")
            entered.set()
            await release.wait()
            return {"status": "ok", "native_id": "synthetic-result"}

        command = _command(action)
        first = asyncio.create_task(
            _use_case(ledger, handler, action).execute(command, command.run_id)
        )
        try:
            await asyncio.wait_for(entered.wait(), 5)
            # Independent session sees intent before the handler completes.
            fresh = SqlAlchemyNativeExecutorLedger(sessions, table)
            assert (await fresh.lookup(command.company_id, command.run_id)).state == "running"
            with pytest.raises(NativeExecutorError, match="executor_effects_uncertain"):
                await _use_case(fresh, handler, action).execute(command, command.run_id)
        finally:
            release.set()
            result = await asyncio.wait_for(first, 5)
        assert result.status == "recorded"
        replay = await _use_case(
            SqlAlchemyNativeExecutorLedger(sessions, table), handler, action
        ).execute(command, command.run_id)
        assert replay == result
        assert effects == ["effect"]
        changed = command.model_copy(update={"input": {"action": action, "different": True}})
        with pytest.raises(NativeExecutorError, match="executor_request_conflict"):
            await _use_case(fresh, handler, action).execute(changed, command.run_id)
        assert effects == ["effect"]


@pytest.mark.parametrize("owner,action", OWNERS)
async def test_postgres_native_uncertain_intent_is_not_reclaimed_after_restart(owner, action):
    async with _ledger(owner) as (ledger, sessions, table):
        command = _command(action)
        digest = request_digest(command)
        assert (await ledger.claim(command, digest)).acquired
        await ledger.mark_uncertain(command.run_id, digest)
        effects = []

        async def handler(_):
            effects.append("must-not-run")
            return {}

        fresh = SqlAlchemyNativeExecutorLedger(sessions, table)
        with pytest.raises(NativeExecutorError, match="executor_effects_uncertain"):
            await _use_case(fresh, handler, action).execute(command, command.run_id)
        assert effects == []
        # A stale completion cannot overwrite an explicitly uncertain owner state.
        with pytest.raises(NativeExecutorError, match="executor_receipt_ownership_changed"):
            await fresh.complete(
                command.run_id,
                digest,
                ExecutorResponse(
                    schema_version="1.0",
                    status="recorded",
                    summary="late",
                    cost_usd=0.5,
                    cost_is_estimate=True,
                ),
            )
        assert (await fresh.lookup(command.company_id, command.run_id)).state == "uncertain"


@pytest.mark.parametrize(("state", "native_result"), [
    ("recorded", {"status": "ok", "items": ["one", "two"]}),
    ("failed", {"status": "failed", "error": "native failure", "items": ["one"]}),
])
async def test_postgres_native_terminal_receipt_preserves_canonical_request(state, native_result):
    owner, action = OWNERS[0]
    async with _ledger(owner) as (ledger, sessions, table):
        parts = [{"title": "first", "metadata": {"a": 1, "b": 2}}, {"title": "second"}]
        base = _command(action)

        def ordered(fields, reverse):
            return dict(reversed(fields)) if reverse else dict(fields)

        def request_with_parts(request_parts, reverse_input=False, reverse_context=False):
            context = ordered((("parts", request_parts), ("locale", "en")), reverse_context)
            return base.model_copy(update={
                "input": ordered((("action", action), ("context", context)), reverse_input),
            })

        command = request_with_parts(parts)
        effects = []

        async def handler(native):
            effects.append(native["context"]["parts"])
            return native_result

        result = await _use_case(ledger, handler, action).execute(command, command.run_id)
        digest = request_digest(command)
        payload = result.model_dump(mode="json")
        assert result.status == state
        assert payload["output"]["native_result"] == native_result
        assert payload["output"]["executor_receipt"]["request_hash"] == digest

        async def assert_receipt():
            async with sessions() as session:
                row = (await session.execute(select(table))).mappings().one()
            assert (row["request_hash"], row["state"], row["response"]) == (digest, state, payload)
            assert effects == [parts]

        async def check_retry(retry, *, conflict=False):
            fresh = SqlAlchemyNativeExecutorLedger(sessions, table)
            use_case = _use_case(fresh, handler, action)
            if conflict:
                with pytest.raises(NativeExecutorError, match="executor_request_conflict") as exc:
                    await use_case.execute(retry, command.run_id)
                assert exc.value.status_code == 409
            else:
                replay = await use_case.execute(retry, command.run_id)
                assert replay.model_dump(mode="json") == payload
            await assert_receipt()

        await assert_receipt()
        for reverse_input, reverse_context, reverse_part, reverse_metadata in product(
            (False, True), repeat=4,
        ):
            metadata = ordered(tuple(parts[0]["metadata"].items()), reverse_metadata)
            first = ordered((("title", parts[0]["title"]), ("metadata", metadata)), reverse_part)
            reordered = [first, parts[1]]
            equivalent = request_with_parts(reordered, reverse_input, reverse_context)
            await check_retry(equivalent)
            await check_retry(
                request_with_parts(reordered[::-1], reverse_input, reverse_context), conflict=True,
            )
            await check_retry(command)
            await check_retry(
                request_with_parts([first, {"title": "changed"}], reverse_input, reverse_context),
                conflict=True,
            )
            await check_retry(equivalent)

        typed_drift = [{"title": "first", "metadata": {"a": True, "b": 2}}, parts[1]]
        await check_retry(request_with_parts(typed_drift), conflict=True)


@pytest.mark.parametrize("owner,action", OWNERS)
@pytest.mark.parametrize("state,next_state", [("recorded", "failed"), ("failed", "recorded")])
async def test_postgres_native_terminal_receipt_retention(owner, action, state, next_state):
    async with _ledger(owner) as (ledger, sessions, table):
        command = _command(action)
        run_row = table.c.run_id == command.run_id
        effects = []

        async def handler(native):
            effects.append(native)
            outcome = state if len(effects) == 1 else next_state
            return {"status": "ok" if outcome == "recorded" else "failed", "items": ["result"]}

        result = await _use_case(ledger, handler, action).execute(command, command.run_id)
        assert result.status == state
        age = text("INTERVAL '5 years'")
        async with sessions.begin() as session:
            assert await session.scalar(
                table.update().where(run_row).values(
                    created_at=table.c.created_at - age,
                    updated_at=table.c.updated_at - age,
                ).returning(table.c.run_id)
            ) == command.run_id

        fresh = SqlAlchemyNativeExecutorLedger(sessions, table)
        use_case = _use_case(fresh, handler, action)
        replay = await use_case.execute(command, command.run_id)
        assert replay.model_dump(mode="json") == result.model_dump(mode="json")
        assert len(effects) == 1

        async with sessions.begin() as session:
            retained = (
                await session.execute(
                    table.update().where(run_row).values(response=null()).returning(table)
                )
            ).mappings().one()

        claim = await fresh.lookup(command.company_id, command.run_id)
        assert claim is not None
        assert (claim.state, claim.request_hash, claim.response) == (
            state, request_digest(command), None,
        )
        changed = command.model_copy(update={"input": {"action": action, "different": True}})
        for retry, error, status in (
            (changed, "executor_request_conflict", 409),
            (command, "executor_effects_uncertain", 503),
        ):
            with pytest.raises(NativeExecutorError, match=error) as exc:
                await use_case.execute(retry, command.run_id)
            assert exc.value.status_code == status
            async with sessions() as session:
                assert (await session.execute(select(table))).mappings().one() == retained
            assert len(effects) == 1

        async with sessions.begin() as session:
            await session.execute(table.delete().where(run_row, table.c.response.is_(None)))
        assert await fresh.lookup(command.company_id, command.run_id) is None

        redelivery = await use_case.execute(command, command.run_id)
        assert redelivery.status == next_state
        assert redelivery.output["executor_receipt"] == result.output["executor_receipt"]
        assert len(effects) == 2


@pytest.mark.parametrize("owner,action", OWNERS)
@pytest.mark.parametrize(("state", "native_result"), [
    ("recorded", {"status": "ok", "items": ["result"]}),
    ("failed", {"status": "failed", "error": "native failure"}),
])
async def test_postgres_native_terminal_receipt_survives_lost_completion_ack(
    owner, action, state, native_result, monkeypatch,
):
    async with _ledger(owner) as (ledger, sessions, table):
        command = _command(action)
        effects = []
        committed_responses = []

        async def handler(native):
            effects.append(native["action"])
            return native_result

        original_complete = ledger.complete

        async def complete_then_lose_ack(run_id, request_hash, response: ExecutorResponse):
            await original_complete(run_id, request_hash, response)
            committed_responses.append(response.model_dump(mode="json"))
            raise OSError("Simulated lost completion acknowledgement")

        monkeypatch.setattr(ledger, "complete", complete_then_lose_ack)
        with pytest.raises(NativeExecutorError, match="executor_effects_uncertain") as exc:
            await _use_case(ledger, handler, action).execute(command, command.run_id)
        assert exc.value.status_code == 503

        committed, = committed_responses
        assert committed["status"] == state
        async with sessions() as session:
            receipt = (await session.execute(select(table))).mappings().one()
        assert (receipt["state"], receipt["request_hash"], receipt["response"]) == (
            state, request_digest(command), committed,
        )

        fresh = SqlAlchemyNativeExecutorLedger(sessions, table)
        use_case = _use_case(fresh, handler, action)
        replay = await use_case.execute(command, command.run_id)
        assert replay.model_dump(mode="json") == committed
        changed = command.model_copy(update={"input": {"action": action, "different": True}})
        with pytest.raises(NativeExecutorError, match="executor_request_conflict") as exc:
            await use_case.execute(changed, command.run_id)
        assert exc.value.status_code == 409
        replay = await use_case.execute(command, command.run_id)
        assert replay.model_dump(mode="json") == committed
        assert effects == [action]
        async with sessions() as session:
            assert (await session.execute(select(table))).mappings().one() == receipt
