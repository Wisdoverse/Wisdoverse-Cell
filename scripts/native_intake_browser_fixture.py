"""Serve the synthetic native delivery fixture for the real browser flow."""

from __future__ import annotations

import argparse
import asyncio
import shutil
import signal
from contextlib import AsyncExitStack, asynccontextmanager
from datetime import timedelta
from importlib import import_module
from unittest.mock import AsyncMock, Mock

import pytest
from fastapi import Depends
from pydantic import SecretStr

from agents.dev_agent.adapters.agentforge_client import ForgeClient
from agents.dev_agent.adapters.gitlab_client import GitLabClient
from agents.dev_agent.api.dev import router as dev_router
from agents.dev_agent.app import main as dev_main
from agents.dev_agent.app.plugins import DevOutboxDispatcherPlugin
from agents.dev_agent.core.security_scanner import ScanReport
from agents.dev_agent.db.database import DatabaseManager as DevDatabase
from agents.dev_agent.models.base import Base as DevBase
from agents.dev_agent.service.agent import DevAgent
from agents.pjm_agent.api import pm as pjm_api
from agents.pjm_agent.app.plugins import PJMOutboxDispatcherPlugin
from agents.pjm_agent.db.database import DatabaseManager as PJMDatabase
from agents.qa_agent.app.plugins import QAOutboxDispatcherPlugin
from agents.qa_agent.db.database import DatabaseManager as QADatabase
from agents.qa_agent.models.qa import Base as QABase
from agents.qa_agent.service.agent import QAAgent
from agents.requirement_manager.app.plugins.outbox_dispatcher import (
    RequirementOutboxDispatcherPlugin,
)
from agents.requirement_manager.core.extractor import RequirementExtractor
from shared.app import create_agent_app
from shared.app.runtime import AgentRuntime
from shared.config import settings
from shared.control_plane.agent_prompt_config import resolve_agent_system_prompt
from shared.control_plane.api_routes.internal_delivery import create_internal_delivery_router
from shared.control_plane.database import control_plane_db_manager
from shared.control_plane.domain.parent_delivery import DELIVERY_ACTION
from shared.control_plane.models import AgentRole, BudgetPeriod, BudgetPolicy, BudgetScope
from shared.control_plane.store_factory import ControlPlaneStores
from shared.infra.event_bus import EventBus
from shared.integrations.openproject.client import OpenProjectClient
from shared.middleware.internal_auth import verify_internal_key
from tests.helpers.gitlab_source import serve_gitlab_source
from tests.helpers.native_delivery_browser_provider import (
    CHILDREN,
    DeliveryFixtureLLM,
    create_delivery_provider,
)
from tests.integration.test_requirement_delivery_handoff import (
    DATABASE_URL,
    _database,
    _delivery_bus,
    _listen,
    _native_requirement_app,
    _operator_token,
    _seed_native_work,
)


async def _start_runtime(stack: AsyncExitStack, runtime: AgentRuntime) -> None:
    await runtime.startup()
    stack.push_async_callback(runtime.shutdown)
    runtime.start_event_loop()


async def _seed_delivery_role(sessions, company_id: str, pjm_url: str) -> None:
    async with sessions() as session:
        stores = ControlPlaneStores(session)
        role = await stores.agent_registry.create_agent_role(AgentRole(
            company_id=company_id, agent_id="pjm-agent", display_name="Native delivery PJM",
            adapter_type="http", permissions=["work.execute", "adapter:http", f"tool:{DELIVERY_ACTION}"],
            adapter_config={"base_url": pjm_url, "action": DELIVERY_ACTION, "max_cost_usd": 1},
        ))
        await stores.budgets.create_budget_policy(BudgetPolicy(
            company_id=company_id, scope=BudgetScope.AGENT, scope_id=role.agent_id,
            period=BudgetPeriod.TOTAL, limit_usd=2,
        ))
        await session.commit()


async def _poll_dev() -> None:
    while True:
        await dev_main._reconcile()
        await asyncio.sleep(.2)


@asynccontextmanager
async def serve_native_delivery(*, port: int = 0):
    if not shutil.which("ruff"):
        raise RuntimeError("The native delivery fixture requires Ruff on PATH for the QA runner")
    company_id = "cmp_native_browser"
    llm = DeliveryFixtureLLM()

    with pytest.MonkeyPatch.context() as patch, serve_gitlab_source(delivery_children=CHILDREN) as source:
        async with _database() as (sessions, _), _delivery_bus() as bus, AsyncExitStack() as stack:
            @asynccontextmanager
            async def read_prompt_session():
                async with sessions() as session:
                    yield session

            def runtime_bus():
                return EventBus(redis_url=bus.redis_url, queue_prefix=bus.queue_prefix)

            def runtime_database(manager):
                database = manager(DATABASE_URL)
                patch.setattr(database, "async_session", sessions)
                return database

            async with sessions.kw["bind"].begin() as connection:
                await connection.run_sync(DevBase.metadata.create_all)
                await connection.run_sync(QABase.metadata.create_all)
            patch.setattr(settings, "app_env", "test")
            patch.setattr(control_plane_db_manager, "async_session", sessions)
            patch.setattr(control_plane_db_manager, "read_session_ctx", read_prompt_session)
            patch.setattr(settings, "gitlab_api_url", source.url)
            patch.setattr(settings, "gitlab_project_id", "42")
            patch.setattr(settings, "gitlab_qa_token", SecretStr("synthetic"))
            patch.setattr(settings, "delivery_release_api_key", "synthetic-release-key")
            patch.setattr(settings, "dev_max_concurrent_workflows", 2)
            patch.setattr(settings, "dev_agentforge_project_id", "synthetic-fixture-project")
            patch.setattr(settings, "event_handler_timeout_seconds", 20)

            rm_bus = runtime_bus()
            app, _, _, _ = await _native_requirement_app(
                patch, sessions, rm_bus, company_id=company_id,
                requirement_extractor=RequirementExtractor(llm=llm, system_prompt_resolver=resolve_agent_system_prompt),
            )
            _operator_token(patch, companies=[company_id], scopes=[
                "work:execute", "work:write", "control-plane:read", "approval:resolve",
            ])
            app.include_router(create_internal_delivery_router(session_provider=sessions))
            app.state.runtime.use(RequirementOutboxDispatcherPlugin(interval=1))
            provider_url = await stack.enter_async_context(_listen(create_delivery_provider(source.push_branch)))
            op = OpenProjectClient(base_url=provider_url, api_key="synthetic-op-key")
            forge = ForgeClient(provider_url, "synthetic-forge-token")
            gitlab = GitLabClient(source.url.removesuffix("/api/v4"), "synthetic", 42)
            for provider in (op, forge, gitlab):
                stack.push_async_callback(provider.close)

            pjm_service = import_module("agents.pjm_agent.service.agent")
            patch.setattr(pjm_service, "get_op_client", lambda: op)
            patch.setattr(pjm_service, "llm_gateway", llm)
            patch.setattr(pjm_service, "get_feishu_client", lambda: Mock(send_message=AsyncMock()))
            patch.setattr(pjm_service.PMConfigService, "refresh", AsyncMock())
            pjm = pjm_service.PMAgent(db=runtime_database(PJMDatabase), bus=runtime_bus())
            pjm_app = create_agent_app(
                pjm, routers=[(pjm_api.router, [Depends(verify_internal_key)])],
                evolution_enabled=False, harden_excluded=True, plugins=[PJMOutboxDispatcherPlugin(interval=1)],
            )
            patch.setattr(pjm_api, "get_agent", lambda: pjm_app.state.runtime.agent)

            dev_bus = runtime_bus()
            await dev_bus.connect()
            stack.push_async_callback(dev_bus.disconnect)
            dev = DevAgent(bus=dev_bus)
            dev._db_manager = runtime_database(DevDatabase)
            dev._forge = forge
            dev._gitlab_client = gitlab
            dev._core_config = dev._core_config.from_values(gitlab_project_id=42)
            dev._planner._llm = llm
            dev._notifier = AsyncMock()
            # Keep the synthetic workspace and its dependency scan off external services.
            dev._scanner = Mock(scan=AsyncMock(return_value=ScanReport(passed=True)))
            dev_app = create_agent_app(
                dev, routers=[(dev_router, [Depends(verify_internal_key)])],
                evolution_enabled=False, harden_excluded=True, plugins=[DevOutboxDispatcherPlugin(interval=1)],
            )
            patch.setattr(dev_main, "app", dev_app)
            patch.setattr(dev_main, "db_manager", dev._db_manager)
            patch.setattr(dev_main, "_forge_client", forge)
            patch.setattr(dev_main, "_gitlab_client", gitlab)
            patch.setattr(dev_main._scheduler_use_case, "poll_interval", lambda _: timedelta(milliseconds=200))

            qa_bus = runtime_bus()
            await qa_bus.connect()
            stack.push_async_callback(qa_bus.disconnect)
            qa = QAAgent(
                db=runtime_database(QADatabase), bus=qa_bus,
                notifier=Mock(notify_all=AsyncMock(return_value={})),
            )
            qa_runtime = AgentRuntime(qa).use(QAOutboxDispatcherPlugin(interval=1))

            for runtime in (app.state.runtime, pjm_app.state.runtime, dev_app.state.runtime, qa_runtime):
                await _start_runtime(stack, runtime)

            pjm_url = await stack.enter_async_context(_listen(pjm_app))
            dev_url = await stack.enter_async_context(_listen(dev_app))
            url = await stack.enter_async_context(_listen(app, port=port))
            for field, value in {
                "delivery_context_base_url": url, "delivery_native_rm_base_url": url,
                "control_plane_http_adapter_allowlist": f"{url},{pjm_url}",
                "pjm_agent_url": pjm_url, "delivery_native_dev_base_url": dev_url,
            }.items():
                patch.setattr(settings, field, value)
            await _seed_native_work(
                sessions, cell_url=url, company_id=company_id, goal_id="g_native_browser",
                work_item_id="work_native_browser", work_title="Native browser intake",
            )
            await _seed_delivery_role(sessions, company_id, pjm_url)
            poller = asyncio.create_task(_poll_dev(), name="native_browser_dev_reconciliation")
            try:
                yield url
            finally:
                poller.cancel()
                await asyncio.gather(poller, return_exceptions=True)


async def main(*, port: int = 0) -> None:
    stop = asyncio.Event()
    async with serve_native_delivery(port=port) as url:
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            loop.add_signal_handler(sig, stop.set)
        print(f"Native intake API is listening at {url}/api/v1", flush=True)
        await stop.wait()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=0, help="loopback port (default: ephemeral)")
    asyncio.run(main(port=parser.parse_args().port))
