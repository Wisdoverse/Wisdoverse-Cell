"""
Test Fixtures - qa_agent
"""

import os
import sys
from pathlib import Path
from typing import AsyncGenerator
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import (
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

# Ensure project root is in sys.path
_project_root = Path(__file__).parent.parent.parent.parent
if str(_project_root) not in sys.path:
    sys.path.insert(0, str(_project_root))

# Set test environment variables
os.environ.setdefault("POSTGRES_HOST", "localhost")
os.environ.setdefault("POSTGRES_PORT", "5433")
os.environ.setdefault("POSTGRES_DB", "wisdoverse-cell_test")
os.environ.setdefault("POSTGRES_USER", "test")
os.environ.setdefault("POSTGRES_PASSWORD", "test")

from agents.qa_agent.models.base import Base
from agents.qa_agent.models.qa import QAAcceptanceResult, QAAcceptanceRun  # noqa: F401
from shared.testing import dispose_module_engines


@pytest_asyncio.fixture(autouse=True)
async def _isolate_module_pools() -> AsyncGenerator[None, None]:
    """Prevent cross-loop pool bleed via `shared.testing.dispose_module_engines`."""
    async with dispose_module_engines():
        yield


@pytest_asyncio.fixture
async def db_session() -> AsyncGenerator[AsyncSession, None]:
    """
    Test database session.
    """
    pg_host = os.environ.get("POSTGRES_HOST", "localhost")
    pg_port = os.environ.get("POSTGRES_PORT", "5433")
    pg_db = os.environ.get("POSTGRES_DB", "wisdoverse-cell_test")
    pg_user = os.environ.get("POSTGRES_USER", "test")
    pg_password = os.environ.get("POSTGRES_PASSWORD", "test")
    database_url = f"postgresql+asyncpg://{pg_user}:{pg_password}@{pg_host}:{pg_port}/{pg_db}"
    engine = create_async_engine(database_url, echo=False)

    # Create tables
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    # Create session factory
    async_session = async_sessionmaker(
        engine,
        class_=AsyncSession,
        expire_on_commit=False,
    )

    async with async_session() as session:
        yield session
        await session.rollback()

    # Clean up
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)

    await engine.dispose()


@pytest.fixture
def mock_event_bus():
    """Mock EventBus"""
    bus = AsyncMock()
    return bus


@pytest.fixture
def gitlab_source_server():
    import hashlib
    import json
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from threading import Thread
    from types import SimpleNamespace
    from urllib.parse import parse_qs, urlsplit

    base, passing, failing, outside = ("a" * 40, "b" * 40, "c" * 40, "d" * 40)
    source_path = "agents/dev_agent/app.py"
    blobs = {}
    requests = []
    fault = {"kind": ""}

    def tree(app, docs=b"original"):
        def entry(path, content=None):
            if content is None:
                return {"path": path, "mode": "040000", "type": "tree", "id": "0" * 40}
            oid = hashlib.sha1(
                b"blob %d\0" % len(content) + content, usedforsecurity=False
            ).hexdigest()
            blobs[oid] = content
            return {"path": path, "mode": "100644", "type": "blob", "id": oid}

        return [
            entry("README.md", docs),
            entry("agents"),
            entry("agents/dev_agent"),
            entry(source_path, app),
            entry("agents/dev_agent/helpers.py", b"SENTINEL = 1\n"),
            entry("agents/dev_agent/helpers"),
            entry("agents/dev_agent/helpers/parser.py", b"SENTINEL = 2\n"),
            entry("agents/dev_agent/ruff.toml", b'lint.ignore = ["F"]\n'),
            entry("agents/dev_agent/tests"),
            entry("agents/dev_agent/tests/__init__.py", b""),
            entry("shared"),
            entry("shared/pinned_fixture.py", b"sentinel = 1\n"),
        ]

    trees = {
        base: tree(b"result = 1\n"),
        passing: tree(
            b"from shared.pinned_fixture import sentinel\n"
            b"result = sentinel\n"
            b'raise RuntimeError("The acceptance runner must never execute this file.")\n'
        ),
        failing: tree(b"missing_variable\n"),
        outside: tree(b"result = 7\n", b"changed outside scope"),
    }

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            path = urlsplit(self.path)
            query = parse_qs(path.query)
            requests.append((path.path, query))
            assert self.headers["PRIVATE-TOKEN"] == "synthetic"
            route = path.path.removeprefix("/api/v4/projects/42/")
            kind = fault["kind"]
            if kind == "connection-closed":
                self.close_connection = True
                return
            if kind.startswith("http-"):
                self.send_error(int(kind.removeprefix("http-")))
                return
            if route.startswith("merge_requests/"):
                iid = int(route.split("/")[-1])
                revision = {1: passing, 2: failing, 3: outside}[iid]
                payload = {
                    "iid": iid,
                    "project_id": 42,
                    "source_project_id": 43 if kind in {"fork", "fork-missing-base"} else 42,
                    "target_project_id": 42,
                    "source_branch": "feature",
                    "state": "closed" if kind == "closed-missing-base" else "opened",
                    "sha": base if kind in {"head-mismatch", "head-mismatch-missing-base"} else revision,
                    "diff_refs": {"base_sha": base, "head_sha": revision},
                }
                if kind == "missing-refs":
                    payload.pop("diff_refs")
                elif kind == "malformed-refs":
                    payload["diff_refs"] = []
                elif kind == "malformed-base":
                    payload["diff_refs"]["base_sha"] = "invalid"
                elif kind in {"missing-head", "missing-diff-head"}:
                    if kind == "missing-head":
                        payload["sha"] = ""
                    payload["diff_refs"]["head_sha"] = None
                elif kind.endswith("missing-base"):
                    payload["diff_refs"].pop("base_sha")
                elif kind in {"late-unavailable", "late-mismatch"} and sum(
                    request_path == path.path for request_path, _ in requests
                ) > 1:
                    if kind == "late-unavailable":
                        payload["diff_refs"] = None
                    else:
                        payload["sha"] = failing
                        payload["diff_refs"]["head_sha"] = failing
                body = json.dumps(payload).encode()
            elif route == "repository/tree":
                body = json.dumps(trees[query["ref"][0]]).encode()
            elif route.startswith("repository/blobs/") and route.endswith("/raw"):
                if fault["kind"] == "redirect":
                    self.send_response(302)
                    self.send_header("Location", "/outside")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                body = blobs[route.split("/")[-2]]
                if fault["kind"] == "incomplete":
                    body += b"!"
            else:
                self.send_error(404)
                return
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield SimpleNamespace(
            url=f"http://127.0.0.1:{server.server_port}/api/v4",
            base=base, passing=passing, failing=failing, outside=outside,
            source_path=source_path, requests=requests, fault=fault,
        )
    finally:
        server.shutdown()
        thread.join()
        server.server_close()
