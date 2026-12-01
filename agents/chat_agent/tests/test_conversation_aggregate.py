"""Unit tests for the chat-agent ConversationTranscript aggregate."""

from __future__ import annotations

import json
from itertools import product

import pytest

from agents.chat_agent.core.domain.conversation import (
    ConversationHistoryTrimmed,
    ConversationTranscript,
)


def _message(role: str, content):
    return {"role": role, "content": content}


def test_construct_requires_user_id() -> None:
    with pytest.raises(ValueError):
        ConversationTranscript(user_id="", messages=[])


def test_trim_to_message_limit_keeps_newest_messages() -> None:
    transcript = ConversationTranscript(
        user_id="u_1",
        messages=[
            _message("user", "one"),
            _message("assistant", "two"),
            _message("user", "three"),
        ],
    )

    transcript.trim_to_message_limit(2)

    assert transcript.messages == [_message("user", "three")]
    events = transcript.pull_events()
    assert [event.reason for event in events] == [
        "message_limit",
        "orphaned_tool_message",
    ]


def test_trim_to_message_limit_removes_leading_orphaned_tool_result() -> None:
    transcript = ConversationTranscript(
        user_id="u_1",
        messages=[
            _message(
                "user",
                [{"type": "tool_result", "tool_use_id": "tu_1", "content": "ok"}],
            ),
            _message("user", "hello"),
            _message("assistant", "reply"),
        ],
    )

    transcript.trim_to_message_limit(10)

    assert transcript.messages[0] == _message("user", "hello")
    events = transcript.pull_events()
    assert len(events) == 1
    assert isinstance(events[0], ConversationHistoryTrimmed)
    assert events[0].reason == "orphaned_tool_message"
    assert events[0].removed_count == 1


def test_valid_user_start_is_preserved() -> None:
    messages = [
        _message("user", "hello"),
        _message("assistant", "reply"),
    ]
    transcript = ConversationTranscript(user_id="u_1", messages=messages)

    transcript.trim_to_message_limit(10)

    assert transcript.messages == messages
    assert transcript.pull_events() == []


def test_trim_to_serialized_size_removes_oldest_until_under_limit() -> None:
    transcript = ConversationTranscript(
        user_id="u_1",
        messages=[
            _message("user", "x" * 120),
            _message("assistant", "ok"),
            _message("user", "short"),
        ],
    )

    transcript.trim_to_serialized_size(90)

    serialized = json.dumps(transcript.messages, ensure_ascii=False).encode("utf-8")
    assert len(serialized) <= 90
    assert transcript.messages == [_message("user", "short")]
    assert [event.reason for event in transcript.pull_events()] == [
        "serialized_size",
        "orphaned_tool_message",
    ]


def test_single_oversized_message_is_left_for_persistence_layer_to_store() -> None:
    transcript = ConversationTranscript(
        user_id="u_1",
        messages=[_message("user", "x" * 120)],
    )

    transcript.trim_to_serialized_size(20)

    assert len(transcript.messages) == 1
    assert transcript.pull_events() == []


def test_trim_rejects_invalid_limits() -> None:
    transcript = ConversationTranscript(user_id="u_1", messages=[])
    with pytest.raises(ValueError):
        transcript.trim_to_message_limit(0)
    with pytest.raises(ValueError):
        transcript.trim_to_serialized_size(0)


def test_serialized_trim_matches_suffix_oracle_at_utf8_boundaries() -> None:
    choices = [
        _message("user", {"text": "汉🌱\"\\\n", "nested": [1, {"ok": True}]}),
        _message("user", "second valid start"),
        _message("assistant", [{"type": "tool_use", "input": {"tag": "🐈"}}]),
        _message("user", [None, {"type": "tool_result", "content": "résultat"}]),
    ]

    for length in range(5):
        for history in product(choices, repeat=length):
            sizes = [
                len(json.dumps(history[start:], ensure_ascii=False).encode("utf-8"))
                for start in range(max(length, 1))
            ]
            limits = {1} | {
                size + delta for size in sizes for delta in (-1, 0, 1) if size + delta > 0
            }
            for limit in limits:
                prefix = next(
                    (index for index, size in enumerate(sizes) if size <= limit), len(sizes) - 1
                )
                retained = history[prefix:]
                # Both plain user choices can start a retained transcript.
                start = next(
                    (index for index, message in enumerate(retained) if message in choices[:2]),
                    len(retained),
                )
                expected_events = []
                if prefix:
                    expected_events.append(
                        ConversationHistoryTrimmed("u_1", prefix, "serialized_size", len(retained))
                    )
                if start:
                    expected_events.append(
                        ConversationHistoryTrimmed(
                            "u_1", start, "orphaned_tool_message", len(retained) - start,
                        )
                    )

                transcript = ConversationTranscript("u_1", list(history))
                original_list = transcript.messages
                assert transcript.trim_to_serialized_size(limit) is transcript
                assert transcript.messages is original_list
                assert transcript.messages == list(retained[start:])
                assert transcript.pull_events() == expected_events


def test_serialized_trim_preserves_validation_of_discarded_invalid_messages() -> None:
    cycle = []
    cycle.append(cycle)
    bad_histories = [
        [_message("user", object()), _message("user", "ok")],
        [_message("assistant", "\ud800"), _message("user", "ok")],
        [_message("user", cycle), _message("user", "ok")],
        [_message("user", "\ud800"), _message("user", object()), _message("user", "ok")],
    ]
    for history in bad_histories:
        transcript = ConversationTranscript("u_1", history)
        with pytest.raises((TypeError, ValueError)) as expected:
            json.dumps(history, ensure_ascii=False).encode("utf-8")
        with pytest.raises(type(expected.value)) as actual:
            transcript.trim_to_serialized_size(1)
        assert actual.value.args == expected.value.args
        assert transcript.messages == history
        assert transcript.pull_events() == []
