"""Serve the synthetic native intake fixture for the real browser flow."""

from __future__ import annotations

import argparse
import asyncio
import signal

import pytest

from shared.config import settings
from tests.integration.test_requirement_delivery_handoff import (
    _database,
    _delivery_bus,
    _listen,
    _native_requirement_app,
    _seed_native_work,
)


async def main(*, port: int = 0) -> None:
    company_id = "cmp_native_browser"
    stop = asyncio.Event()

    with pytest.MonkeyPatch.context() as patch:
        async with _database() as (sessions, _), _delivery_bus() as bus:
            app, _, _, _ = await _native_requirement_app(
                patch, sessions, bus, company_id=company_id
            )
            async with _listen(app, port=port) as url:
                for field in (
                    "delivery_context_base_url",
                    "delivery_native_rm_base_url",
                    "control_plane_http_adapter_allowlist",
                ):
                    patch.setattr(settings, field, url)
                await _seed_native_work(
                    sessions,
                    cell_url=url,
                    company_id=company_id,
                    goal_id="g_native_browser",
                    work_item_id="work_native_browser",
                    work_title="Native browser intake",
                )

                loop = asyncio.get_running_loop()
                for sig in (signal.SIGINT, signal.SIGTERM):
                    loop.add_signal_handler(sig, stop.set)
                print(f"Native intake API is listening at {url}/api/v1", flush=True)
                await stop.wait()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--port", type=int, default=0, help="loopback port (default: ephemeral)"
    )
    asyncio.run(main(port=parser.parse_args().port))
