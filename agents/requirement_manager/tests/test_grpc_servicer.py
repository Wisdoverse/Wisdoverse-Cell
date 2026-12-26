"""
Tests for gRPC Servicer

Tests the gRPC servicer implementation.
"""
from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock, patch

import grpc
import pytest

from agents.requirement_manager.grpc import requirement_pb2 as pb2
from agents.requirement_manager.grpc.servicer import (
    RequirementServicer,
    _requirement_to_proto,
)
from agents.requirement_manager.models.requirement import Requirement, RequirementStatus


@pytest.fixture
def mock_requirement():
    """Create a mock Requirement object."""
    req = MagicMock(spec=Requirement)
    req.id = "req_test123"
    req.title = "Test Requirement"
    req.description = "Test description"
    req.status = RequirementStatus.PENDING.value
    req.priority = "high"
    req.category = "功能"
    req.source_quote = "Original text"
    req.confirmed_by = None
    req.confirmed_at = None
    req.rejection_reason = None
    req.created_at = datetime.now(UTC)
    req.updated_at = datetime.now(UTC)
    return req


class TestRequirementToProto:
    """Tests for _requirement_to_proto helper."""

    def test_basic_conversion(self, mock_requirement):
        """Should convert requirement to proto message."""
        proto = _requirement_to_proto(mock_requirement)

        assert proto.id == "req_test123"
        assert proto.title == "Test Requirement"
        assert proto.description == "Test description"
        assert proto.status == "pending"
        assert proto.priority == "high"

    def test_handles_none_values(self, mock_requirement):
        """Should handle None values gracefully."""
        mock_requirement.description = None
        mock_requirement.source_quote = None
        mock_requirement.confirmed_by = None
        mock_requirement.confirmed_at = None

        proto = _requirement_to_proto(mock_requirement)

        assert proto.description == ""
        assert proto.source_quote == ""
        assert proto.confirmed_by == ""
        assert proto.confirmed_at == 0


class TestRequirementServicer:
    """Tests for RequirementServicer."""

    @pytest.fixture
    def requirement_store(self):
        """Create a mock gRPC requirement store."""
        store = AsyncMock()
        store.get_many = AsyncMock(return_value=[])
        store.get_by_id = AsyncMock(return_value=None)
        store.list_requirements = AsyncMock(return_value=([], 0))
        store.search_requirements = AsyncMock(return_value=([], 0))
        store.confirm = AsyncMock(return_value=None)
        store.reject = AsyncMock(return_value=None)
        return store

    @pytest.fixture
    def health_store(self):
        """Create a mock gRPC health store."""
        store = AsyncMock()
        store.is_database_ready = AsyncMock(return_value=True)
        return store

    @pytest.fixture
    def servicer(self, requirement_store, health_store):
        """Create a servicer without agent."""
        return RequirementServicer(
            agent=None,
            requirement_store=requirement_store,
            health_store=health_store,
        )

    @pytest.fixture
    def servicer_with_agent(self, requirement_store, health_store):
        """Create a servicer with mock agent."""
        mock_agent = AsyncMock()
        return RequirementServicer(
            agent=mock_agent,
            requirement_store=requirement_store,
            health_store=health_store,
        )

    @pytest.fixture
    def mock_context(self):
        """Create a mock gRPC context."""
        context = MagicMock()
        context.set_code = MagicMock()
        context.set_details = MagicMock()
        return context

    @pytest.mark.asyncio
    async def test_health_check_without_agent(self, servicer, mock_context, health_store):
        """HealthCheck should work without agent."""
        request = pb2.HealthRequest()
        response = await servicer.HealthCheck(request, mock_context)

        assert response.version == "1.0.0"
        assert response.services["db"] is True
        assert response.services["agent"] is False
        health_store.is_database_ready.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_health_check_with_agent(self, servicer_with_agent, mock_context):
        """HealthCheck should report agent available."""
        request = pb2.HealthRequest()
        response = await servicer_with_agent.HealthCheck(request, mock_context)

        assert response.services["agent"] is True

    @pytest.mark.asyncio
    async def test_list_requirements_empty(self, servicer, mock_context, requirement_store):
        """ListRequirements should return empty list when no requirements."""
        requirement_store.list_requirements.return_value = ([], 0)

        request = pb2.ListRequest(page=1, page_size=20)
        response = await servicer.ListRequirements(request, mock_context)

        assert response.total == 0
        assert len(response.requirements) == 0
        requirement_store.list_requirements.assert_awaited_once_with(
            status=None,
            page=1,
            page_size=20,
        )

    @pytest.mark.asyncio
    async def test_list_requirements_with_data(
        self,
        servicer,
        mock_context,
        mock_requirement,
        requirement_store,
    ):
        """ListRequirements should return requirements."""
        requirement_store.list_requirements.return_value = ([mock_requirement], 1)

        request = pb2.ListRequest(page=1, page_size=20)
        response = await servicer.ListRequirements(request, mock_context)

        assert response.total == 1
        assert len(response.requirements) == 1
        assert response.requirements[0].id == "req_test123"

    @pytest.mark.asyncio
    async def test_get_requirement_found(
        self,
        servicer,
        mock_context,
        mock_requirement,
        requirement_store,
    ):
        """GetRequirement should return requirement when found."""
        requirement_store.get_by_id.return_value = mock_requirement

        request = pb2.GetRequest(id="req_test123")
        response = await servicer.GetRequirement(request, mock_context)

        assert response.id == "req_test123"
        assert response.title == "Test Requirement"
        requirement_store.get_by_id.assert_awaited_once_with("req_test123")

    @pytest.mark.asyncio
    async def test_get_requirement_not_found(self, servicer, mock_context, requirement_store):
        """GetRequirement should set NOT_FOUND when requirement doesn't exist."""
        requirement_store.get_by_id.return_value = None

        request = pb2.GetRequest(id="nonexistent")
        await servicer.GetRequirement(request, mock_context)

        mock_context.set_code.assert_called()

    @pytest.mark.asyncio
    async def test_confirm_requirement_with_agent(self, servicer_with_agent, mock_context, mock_requirement):
        """ConfirmRequirement should use agent when available."""
        mock_requirement.status = RequirementStatus.CONFIRMED.value
        servicer_with_agent.agent.confirm_requirement.return_value = mock_requirement

        actor = "ou_SyntheticReviewer"
        request = pb2.ConfirmRequest(id="req_test123", confirmed_by=actor)
        with patch("agents.requirement_manager.grpc.servicer.logger") as logger:
            response = await servicer_with_agent.ConfirmRequirement(request, mock_context)

        assert response.success is True
        servicer_with_agent.agent.confirm_requirement.assert_awaited_once_with(
            requirement_id="req_test123", confirmed_by=actor
        )
        assert actor not in str(logger.mock_calls)

    @pytest.mark.asyncio
    async def test_reject_requirement_with_agent(self, servicer_with_agent, mock_context, mock_requirement):
        """RejectRequirement should use agent when available."""
        mock_requirement.status = RequirementStatus.REJECTED.value
        servicer_with_agent.agent.reject_requirement.return_value = mock_requirement

        request = pb2.RejectRequest(id="req_test123", reason="Not valid", rejected_by="user1")
        response = await servicer_with_agent.RejectRequirement(request, mock_context)

        assert response.success is True
        servicer_with_agent.agent.reject_requirement.assert_called_once()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("use_agent", [True, False], ids=["agent", "store"])
    @pytest.mark.parametrize(
        ("rpc", "operation", "request_type", "actor_field"),
        [
            ("ConfirmRequirement", "confirm", pb2.ConfirmRequest, "confirmed_by"),
            ("RejectRequirement", "reject", pb2.RejectRequest, "rejected_by"),
        ],
    )
    async def test_decision_exception_hides_backend_and_actor(
        self,
        use_agent,
        rpc,
        operation,
        request_type,
        actor_field,
        servicer,
        servicer_with_agent,
        requirement_store,
        mock_context,
    ):
        actor = "ou_SyntheticErrorReviewer"
        backend_error = "synthetic_backend_failure"
        handler = servicer_with_agent if use_agent else servicer
        dependency = (
            getattr(handler.agent, f"{operation}_requirement")
            if use_agent
            else getattr(requirement_store, operation)
        )
        dependency.side_effect = RuntimeError(f"{backend_error} for {actor}")
        request = request_type(id="req_test123", **{actor_field: actor})

        with patch("agents.requirement_manager.grpc.servicer.logger") as logger:
            response = await getattr(handler, rpc)(request, mock_context)

        dependency.assert_awaited_once()
        mock_context.set_code.assert_called_once_with(grpc.StatusCode.INTERNAL)
        mock_context.set_details.assert_called_once()
        assert response.success is False
        assert response.error
        outputs = {
            "gRPC details": str(mock_context.set_details.call_args),
            "response error": response.error,
            "logger arguments": str(logger.mock_calls),
        }
        assert [
            name for name, value in outputs.items() if actor in value or backend_error in value
        ] == []

    @pytest.mark.asyncio
    async def test_extract_requirements_without_agent(self, servicer, mock_context):
        """ExtractRequirements should fail without agent."""
        request = pb2.ExtractRequest(content="Meeting notes...", source="test")
        response = await servicer.ExtractRequirements(request, mock_context)

        assert response.success is False
        assert "not initialized" in response.error.lower()

    @pytest.mark.asyncio
    async def test_search_requirements(
        self,
        servicer,
        mock_context,
        mock_requirement,
        requirement_store,
    ):
        """SearchRequirements should search by keyword."""
        requirement_store.search_requirements.return_value = ([mock_requirement], 1)

        request = pb2.SearchRequest(keyword="test", page=1, page_size=20)
        response = await servicer.SearchRequirements(request, mock_context)

        assert response.total == 1
        requirement_store.search_requirements.assert_awaited_once_with(
            keyword="test",
            page=1,
            page_size=20,
        )
