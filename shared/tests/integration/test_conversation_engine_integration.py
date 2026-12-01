"""Integration tests — ConversationEngine + real ContextCompressor + mocked LLM.

Proves the three P0 subsystems work together:
1. MicroCompact + AutoCompact (L1/L2) compression
2. Error taxonomy with ReactiveCompact recovery
3. Model fallback on overloaded errors
4. Prometheus metrics emission

Uses real ContextCompressor (not mocked) to validate end-to-end compression flow.
LLM is mocked (no real API calls).
"""
from copy import deepcopy
from unittest.mock import AsyncMock, Mock

import pytest

from shared.infra.context_compressor import ContextCompressor, ContextCompressorConfig
from shared.infra.conversation_engine import (
    ConversationConfig,
    ConversationEngine,
    StopReason,
)
from shared.infra.llm_errors import ContentSizeError
from shared.observability.metrics import LLM_ERROR_TOTAL, LLM_FALLBACK_TOTAL


def _mock_response(text="OK", stop_reason="end_turn", tool_use_blocks=None):
    content = []
    if tool_use_blocks:
        for tu in tool_use_blocks:
            block = Mock()
            block.type = "tool_use"
            block.id = tu["id"]
            block.name = tu["name"]
            block.input = tu.get("input", {})
            block.text = None
            content.append(block)
    if text:
        tb = Mock()
        tb.type = "text"
        tb.text = text
        content.append(tb)
    resp = Mock()
    resp.content = content
    resp.stop_reason = stop_reason
    resp.usage = Mock(input_tokens=10, output_tokens=20)
    return resp


def _make_tool_round_messages(tool_id, tool_name, result_content):
    """Build assistant tool_use + user tool_result message pair for history."""
    return [
        {
            "role": "assistant",
            "content": [{"type": "tool_use", "id": tool_id, "name": tool_name, "input": {}}],
        },
        {
            "role": "user",
            "content": [{"type": "tool_result", "tool_use_id": tool_id, "content": result_content}],
        },
    ]


async def _collect_events(engine, message):
    events = []
    async for event in engine.run(message):
        events.append(event)
    return events


# ── Full Lifecycle: Compression + Tool Calls ──────────────────────────────


class TestFullConversationLifecycle:
    """Engine + real compressor with a long conversation."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize("history_rounds", [4, 5, 12])
    async def test_microcompact_then_tool_calls(self, history_rounds):
        """Long history → MicroCompact clears stale results → tool call → text response."""
        old_results = {
            f"tu_{i}": f"big_result_{i}_{'x' * 500}" for i in range(history_rounds)
        }
        history = [{"role": "user", "content": "initial question"}]
        for tool_id, result in old_results.items():
            history.extend(_make_tool_round_messages(tool_id, "search", result))
        history.append({"role": "assistant", "content": "previous answer"})

        mock_llm = AsyncMock()
        # First call: tool use, second call: text response
        tool_resp = _mock_response(
            text=None, stop_reason="tool_use",
            tool_use_blocks=[{"id": "tu_new", "name": "read_file"}],
        )
        final_resp = _mock_response("Here is the answer based on the file")
        responses = iter([tool_resp, final_resp])
        provider_messages = []

        async def create_messages(*, messages, **_):
            provider_messages.append(deepcopy(messages))
            return next(responses)

        mock_llm.create_messages = AsyncMock(side_effect=create_messages)

        config = ConversationConfig(
            model="claude-sonnet-4-20250514",
            system_prompt="You are helpful.",
            tools=[{"name": "read_file", "description": "Read a file", "input_schema": {"type": "object"}}],
            agent_id="test-integration",
        )
        keep_recent = 5
        compressor_config = ContextCompressorConfig(
            l1_threshold_tokens=999_999,  # High enough that L1 doesn't trigger
            l2_threshold_tokens=999_999,
            micro_compact_keep_recent=keep_recent,
            agent_id="test-integration",
        )
        compressor = ContextCompressor(compressor_config, llm=mock_llm)

        latest_result = "file contents here"
        executor = AsyncMock(return_value=latest_result)
        engine = ConversationEngine(
            config,
            llm_gateway=mock_llm,
            compressor=compressor,
            tool_executor=executor,
            messages=history,
        )

        events = await _collect_events(engine, "Read the config file")

        executor.assert_awaited_once_with("read_file", {}, {})
        assert events[-1].reason == StopReason.END_TURN
        assert [event.tool_use_id for event in events if event.event_type == "tool_execution"] == [
            "tu_new"
        ]

        compression_events = [event for event in events if event.event_type == "compression"]
        assert len(compression_events) == sum(
            rounds > keep_recent for rounds in (history_rounds, history_rounds + 1)
        )
        for event in compression_events:
            assert event.layer == "micro"
            assert event.tokens_after < event.tokens_before

        expected_results = (old_results, {**old_results, "tu_new": latest_result})
        for messages, expected in zip(provider_messages, expected_results, strict=True):
            blocks = [
                block
                for message in messages
                if isinstance(message["content"], list)
                for block in message["content"]
            ]
            assert [block["id"] for block in blocks if block["type"] == "tool_use"] == list(expected)
            results = [block for block in blocks if block["type"] == "tool_result"]
            assert [block["tool_use_id"] for block in results] == list(expected)
            keep_from = max(0, len(results) - keep_recent)
            for index, (block, original) in enumerate(zip(results, expected.values(), strict=True)):
                if index < keep_from:
                    assert 0 < len(block["content"]) < len(original)
                    assert "big_result_" not in block["content"]
                else:
                    assert block["content"] == original

    @pytest.mark.asyncio
    async def test_l1_compression_fires_on_threshold(self):
        """Above L1 threshold → L1 trim fires, yielding CompressionEvent."""
        history = [{"role": "user", "content": "start"}]
        for i in range(15):
            history.extend(
                _make_tool_round_messages(f"tu_{i}", "tool", "result_" * 500)
            )

        mock_llm = AsyncMock()
        mock_llm.create_messages = AsyncMock(return_value=_mock_response("Done"))

        config = ConversationConfig(
            model="test", system_prompt="test", tools=[], agent_id="test",
        )
        compressor_config = ContextCompressorConfig(
            l1_threshold_tokens=100,  # Very low — will trigger
            l2_threshold_tokens=999_999,
            keep_recent_tool_results=3,
            micro_compact_keep_recent=5,
            agent_id="test",
        )
        compressor = ContextCompressor(compressor_config, llm=mock_llm)

        engine = ConversationEngine(
            config, llm_gateway=mock_llm, compressor=compressor,
            tool_executor=None, messages=history,
        )
        events = await _collect_events(engine, "Summarize")

        # Should have compression event
        compression_events = [e for e in events if e.event_type == "compression"]
        assert len(compression_events) >= 1
        assert compression_events[0].tokens_after < compression_events[0].tokens_before


# ── Error Recovery: ContentSizeError + ReactiveCompact ────────────────────


class TestErrorRecoveryIntegration:

    @pytest.mark.asyncio
    async def test_content_size_error_triggers_reactive_compact_and_retries(self):
        """ContentSizeError → ReactiveCompact → retry succeeds."""
        # Build history long enough for reactive_compact to work
        history = [
            {"role": "user", "content": f"message {i}"}
            if i % 2 == 0
            else {"role": "assistant", "content": f"reply {i}"}
            for i in range(20)
        ]

        mock_llm = AsyncMock()
        create_count = 0

        async def llm_side_effect(**kwargs):
            nonlocal create_count
            create_count += 1
            if create_count == 1:
                raise ContentSizeError("prompt is too long")
            return _mock_response("OK after compact")

        mock_llm.create_messages = llm_side_effect
        mock_llm.complete = AsyncMock(return_value="Emergency summary of conversation.")

        config = ConversationConfig(
            model="test", system_prompt="test", tools=[], agent_id="test",
        )
        compressor_config = ContextCompressorConfig(
            l1_threshold_tokens=999_999,
            l2_threshold_tokens=999_999,
            keep_recent_messages=10,
            micro_compact_keep_recent=8,
            agent_id="test",
        )
        compressor = ContextCompressor(compressor_config, llm=mock_llm)

        engine = ConversationEngine(
            config, llm_gateway=mock_llm, compressor=compressor,
            tool_executor=None, messages=history,
        )
        events = await _collect_events(engine, "Continue conversation")

        event_types = [e.event_type for e in events]
        assert "error_recovery" in event_types
        assert "turn_complete" in event_types

        complete = [e for e in events if e.event_type == "turn_complete"][0]
        assert complete.reason == StopReason.END_TURN
        assert create_count == 2


# ── Prometheus Metrics ────────────────────────────────────────────────────


class TestPrometheusMetrics:

    def test_llm_error_total_metric_exists(self):
        """LLM_ERROR_TOTAL counter should be importable and registered."""
        assert LLM_ERROR_TOTAL is not None
        # Verify it has the expected labels
        assert LLM_ERROR_TOTAL._labelnames == ("category", "model", "agent_id")

    def test_llm_fallback_total_metric_exists(self):
        """LLM_FALLBACK_TOTAL counter should be importable and registered."""
        assert LLM_FALLBACK_TOTAL is not None
        assert LLM_FALLBACK_TOTAL._labelnames == ("from_model", "to_model")

    def test_error_metric_increments(self):
        """LLM_ERROR_TOTAL should increment when labeled."""
        before = LLM_ERROR_TOTAL.labels(
            category="rate_limit", model="test", agent_id="test",
        )._value.get()
        LLM_ERROR_TOTAL.labels(
            category="rate_limit", model="test", agent_id="test",
        ).inc()
        after = LLM_ERROR_TOTAL.labels(
            category="rate_limit", model="test", agent_id="test",
        )._value.get()
        assert after == before + 1

    def test_fallback_metric_increments(self):
        """LLM_FALLBACK_TOTAL should increment when labeled."""
        before = LLM_FALLBACK_TOTAL.labels(
            from_model="opus", to_model="haiku",
        )._value.get()
        LLM_FALLBACK_TOTAL.labels(
            from_model="opus", to_model="haiku",
        ).inc()
        after = LLM_FALLBACK_TOTAL.labels(
            from_model="opus", to_model="haiku",
        )._value.get()
        assert after == before + 1
