"""Unit tests for Control Plane agent wakeup adapter value objects."""

from __future__ import annotations

from dataclasses import FrozenInstanceError
from datetime import UTC, datetime, timedelta, timezone
from itertools import product
from types import SimpleNamespace

import pytest

from shared.control_plane.domain.agent_wakeup_adapter import (
    DEFAULT_HEARTBEAT_INTERVAL_SECONDS,
    MIN_HEARTBEAT_INTERVAL_SECONDS,
    AgentWakeupAdapterConfig,
    canonical_heartbeat_slot,
    heartbeat_slot,
    legacy_heartbeat_key,
    scheduled_http_wakeup_review_hash,
)


def test_adapter_config_normalizes_agent_role_fields() -> None:
    adapter = AgentWakeupAdapterConfig.from_agent_role(
        SimpleNamespace(
            agent_id="ops-runner",
            adapter_type="process",
            adapter_config={
                "action": "execute",
                "allowlist_key": "reviewed:ops-runner",
                "base_url": "  http://agent.test  ",
            },
        )
    )

    assert adapter.agent_id == "ops-runner"
    assert adapter.adapter_type == "process"
    assert adapter.action() == "execute"
    assert adapter.allowlist_key() == "reviewed:ops-runner"
    assert adapter.string_value("url", "base_url") == "http://agent.test"


def test_adapter_config_is_immutable_value_object() -> None:
    adapter = AgentWakeupAdapterConfig(
        agent_id="ops-runner",
        config={"base_url": "http://agent.test"},
    )

    with pytest.raises(FrozenInstanceError):
        adapter.agent_id = "other"  # type: ignore[misc]
    with pytest.raises(TypeError):
        adapter.config["base_url"] = "http://other.test"  # type: ignore[index]


def test_adapter_config_derives_command_and_allowlist_key() -> None:
    string_command = AgentWakeupAdapterConfig(
        agent_id="ops-runner",
        adapter_type="codex_local",
        config={"command": "python -m worker --flag"},
    )
    list_command = AgentWakeupAdapterConfig(
        agent_id="ops-runner",
        adapter_type="process",
        config={"command": ["python", "", "-m", "worker"]},
    )
    registry_key = AgentWakeupAdapterConfig(
        agent_id="ops-runner",
        adapter_type="process",
        config={"registry_key": "reviewed:process:ops"},
    )

    assert string_command.command() == ["python", "-m", "worker", "--flag"]
    assert list_command.command() == ["python", "-m", "worker"]
    assert list_command.allowlist_key() == "process:ops-runner"
    assert registry_key.allowlist_key() == "reviewed:process:ops"


def test_adapter_config_owns_heartbeat_interval_policy() -> None:
    enabled = AgentWakeupAdapterConfig(
        agent_id="ops-runner",
        config={"heartbeat_enabled": True, "heartbeat_interval_seconds": 10},
    )
    invalid_interval = AgentWakeupAdapterConfig(
        agent_id="ops-runner",
        config={"heartbeat_enabled": False, "heartbeat_interval_seconds": "bad"},
    )

    assert enabled.heartbeat_enabled() is True
    assert enabled.heartbeat_interval_seconds() == MIN_HEARTBEAT_INTERVAL_SECONDS
    assert invalid_interval.heartbeat_enabled() is False
    assert (
        invalid_interval.heartbeat_interval_seconds()
        == DEFAULT_HEARTBEAT_INTERVAL_SECONDS
    )


@pytest.mark.parametrize("positive_epoch", [604_801, 1_800_000_000, 253_402_000_000])
@pytest.mark.parametrize("interval", [60, 300, 301, 604_800])
def test_heartbeat_slot_encodes_exact_boundaries_across_timezones(
    positive_epoch: int, interval: int
) -> None:
    start = positive_epoch // interval * interval
    boundary = datetime(1970, 1, 1, tzinfo=UTC) + timedelta(seconds=start)
    before_boundary = boundary - timedelta(microseconds=1)
    last_in_slot = boundary + timedelta(seconds=interval, microseconds=-1)
    next_boundary = boundary + timedelta(seconds=interval)
    expected = (
        f"heartbeat:ops:{interval}:{start}",
        {
            "trigger": "heartbeat",
            "scheduled_at": boundary.isoformat(),
            "heartbeat_interval_seconds": interval,
        },
    )
    for zone in (UTC, timezone(timedelta(minutes=345)), timezone(timedelta(minutes=-210))):
        assert heartbeat_slot("ops", interval, boundary.astimezone(zone)) == expected
        assert heartbeat_slot("ops", interval, last_in_slot.astimezone(zone)) == expected
        assert heartbeat_slot("ops", interval, before_boundary.astimezone(zone))[0] != expected[0]
        assert heartbeat_slot("ops", interval, next_boundary.astimezone(zone))[0] != expected[0]
    assert canonical_heartbeat_slot("ops", expected[1]) == expected


@pytest.mark.parametrize("version", [1, True, 1.0, "1", 2, None])
def test_http_review_binds_agent_cadence_and_occurrence_572(version: object) -> None:
    digest = "a" * 64
    agents = ("ops", "dev")
    slots = list(product((60, 300), (0, 300)))
    for agent, owner, (interval, start), reviewed in product(agents, agents, slots, slots):
        metadata = {
            "heartbeat_review_version": version,
            "execution_namespace": "scheduled_heartbeat",
            "reviewed_adapter_type": "http",
            "reviewed_action": "wakeup",
            "execution_intent_hash": digest,
            "cost_ceiling_usd": "0.010000",
            "execution_key": f"heartbeat:{owner}:{interval}:{start}",
            "reviewed_parameters": {
                "trigger": "heartbeat",
                "scheduled_at": datetime.fromtimestamp(reviewed[1], UTC).isoformat(),
                "heartbeat_interval_seconds": reviewed[0],
            },
        }
        same_slot = agent == owner and (interval, start) == reviewed
        valid = type(version) is int and version == 1 and same_slot
        assert scheduled_http_wakeup_review_hash(agent, metadata) == (digest if valid else None)


def test_legacy_heartbeat_quotient_aliases_different_cadences_and_occurrences() -> None:
    old_start = datetime.fromtimestamp(5_900_000 * 300, UTC)
    later_start = datetime.fromtimestamp(5_900_000 * 301, UTC)
    old_key, old_payload = heartbeat_slot("ops", 300, old_start)
    later_key, later_payload = heartbeat_slot("ops", 301, later_start)

    assert later_start - old_start == timedelta(seconds=5_900_000)
    assert legacy_heartbeat_key("ops", old_payload) == "heartbeat:ops:5900000"
    assert legacy_heartbeat_key("ops", later_payload) == "heartbeat:ops:5900000"
    assert old_key != later_key
    assert heartbeat_slot("ops", 600, old_start)[0] != old_key
    assert canonical_heartbeat_slot("ops", {
        **later_payload,
        "scheduled_at": later_start.astimezone(timezone(timedelta(hours=2))).isoformat(),
    }) is None
