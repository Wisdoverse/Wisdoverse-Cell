"""Agent wakeup adapter value objects for Control Plane runtime boundaries."""

from __future__ import annotations

import math
import re
import shlex
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from types import MappingProxyType
from typing import Any

from .execution_policy import ExecutionDenied, bounded_cost
from .metadata import ControlPlaneMetadata

DEFAULT_AGENT_WAKEUP_ACTION = "wakeup"
DEFAULT_AGENT_WAKEUP_ADAPTER_TYPE = "builtin"
DEFAULT_HEARTBEAT_INTERVAL_SECONDS = 300
MIN_HEARTBEAT_INTERVAL_SECONDS = 60
SCHEDULED_HEARTBEAT = "scheduled_heartbeat"
HEARTBEAT_REVIEW_VERSION = 1
_UNIX_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)


def heartbeat_slot(
    agent_id: str, interval_seconds: int, now: datetime
) -> tuple[str, dict[str, Any]]:
    seconds = (now - _UNIX_EPOCH) // timedelta(seconds=1)
    starts_at = seconds // interval_seconds * interval_seconds
    return f"heartbeat:{agent_id}:{interval_seconds}:{starts_at}", {
        "trigger": "heartbeat",
        "scheduled_at": (_UNIX_EPOCH + timedelta(seconds=starts_at)).isoformat(),
        "heartbeat_interval_seconds": interval_seconds,
    }


def legacy_heartbeat_key(agent_id: str, canonical_payload: dict[str, Any]) -> str:
    """Derive the historical receipt key from a verified heartbeat payload."""
    starts_at = datetime.fromisoformat(canonical_payload["scheduled_at"])
    seconds = (starts_at - _UNIX_EPOCH) // timedelta(seconds=1)
    return f"heartbeat:{agent_id}:{seconds // canonical_payload['heartbeat_interval_seconds']}"


def canonical_heartbeat_slot(
    agent_id: str, payload: Any
) -> tuple[str, dict[str, Any]] | None:
    if not isinstance(payload, dict):
        return None
    interval = payload.get("heartbeat_interval_seconds")
    scheduled_at = payload.get("scheduled_at")
    if type(interval) is not int or interval < MIN_HEARTBEAT_INTERVAL_SECONDS:
        return None
    if not isinstance(scheduled_at, str):
        return None
    try:
        parsed = datetime.fromisoformat(scheduled_at)
        if parsed.tzinfo is None:
            return None
        key, canonical = heartbeat_slot(agent_id, interval, parsed)
    except (ValueError, OverflowError):
        return None
    return (key, canonical) if canonical == payload else None


def is_scheduled_heartbeat_approval(metadata: Mapping[str, Any]) -> bool:
    """Identify versioned and legacy scheduler approvals."""
    return (
        metadata.get("execution_namespace") == SCHEDULED_HEARTBEAT
        or "heartbeat_review_version" in metadata
    )


def requires_heartbeat_review_confirmation(metadata: Mapping[str, Any]) -> bool:
    """Require wakeup evidence for versioned or unmarked scheduled HTTP reviews."""
    if "heartbeat_review_version" in metadata:
        return True
    if metadata.get("execution_namespace") != SCHEDULED_HEARTBEAT:
        return False
    if metadata.get("reviewed_adapter_type") != "http":
        return metadata.get("reviewed_action") == DEFAULT_AGENT_WAKEUP_ACTION
    return (
        metadata.get("heartbeat_custom_action") is not True
        or "reviewed_action" in metadata
    )


def scheduled_http_wakeup_review_hash(agent_id: str, metadata: Mapping[str, Any]) -> str | None:
    """Return the digest for a complete scheduled HTTP wakeup review."""
    version = metadata.get("heartbeat_review_version")
    digest = metadata.get("execution_intent_hash")
    ceiling = metadata.get("cost_ceiling_usd")
    if (
        type(version) is not int
        or version != HEARTBEAT_REVIEW_VERSION
        or "heartbeat_custom_action" in metadata
        or metadata.get("execution_namespace") != SCHEDULED_HEARTBEAT
        or metadata.get("reviewed_adapter_type") != "http"
        or metadata.get("reviewed_action") != DEFAULT_AGENT_WAKEUP_ACTION
        or not isinstance(digest, str)
        or not re.fullmatch(r"[0-9a-f]{64}", digest)
        or not isinstance(ceiling, str)
        or not re.fullmatch(r"(?:0|[1-9][0-9]{0,6})\.[0-9]{6}", ceiling)
    ):
        return None
    try:
        bounded_cost(ceiling)
    except ExecutionDenied:
        return None
    slot = canonical_heartbeat_slot(agent_id, metadata.get("reviewed_parameters"))
    return digest if slot is not None and slot[0] == metadata.get("execution_key") else None


@dataclass(frozen=True, slots=True)
class AgentWakeupAdapterConfig:
    """Immutable interpretation of an AgentRole runtime adapter contract."""

    agent_id: str
    adapter_type: str = DEFAULT_AGENT_WAKEUP_ADAPTER_TYPE
    config: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(self, "agent_id", str(self.agent_id))
        object.__setattr__(
            self,
            "adapter_type",
            str(self.adapter_type or DEFAULT_AGENT_WAKEUP_ADAPTER_TYPE),
        )
        object.__setattr__(
            self,
            "config",
            MappingProxyType(ControlPlaneMetadata.from_mapping(self.config).as_dict()),
        )

    @classmethod
    def from_agent_role(cls, agent: Any) -> AgentWakeupAdapterConfig:
        return cls(
            agent_id=agent.agent_id,
            adapter_type=getattr(
                agent,
                "adapter_type",
                DEFAULT_AGENT_WAKEUP_ADAPTER_TYPE,
            ),
            config=dict(getattr(agent, "adapter_config", None) or {}),
        )

    def action(self) -> Any:
        return self.config.get("action", DEFAULT_AGENT_WAKEUP_ACTION)

    def string_value(self, *keys: str) -> str | None:
        for key in keys:
            value = self.config.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()
        return None

    def command(self) -> list[str]:
        command = self.config.get("command")
        if isinstance(command, str):
            return shlex.split(command)
        if isinstance(command, Sequence) and not isinstance(command, (bytes, bytearray)):
            return [str(part) for part in command if str(part)]
        return []

    def allowlist_key(self) -> str:
        configured = self.string_value("allowlist_key", "registry_key")
        return configured or f"{self.adapter_type}:{self.agent_id}"

    def heartbeat_enabled(self) -> bool:
        return self.config.get("heartbeat_enabled") is True

    def heartbeat_interval_seconds(self) -> int:
        return self.normalize_heartbeat_interval_seconds(
            self.config.get("heartbeat_interval_seconds")
        )

    @staticmethod
    def normalize_heartbeat_interval_seconds(raw: Any) -> int:
        try:
            value = int(raw)
        except (TypeError, ValueError, OverflowError):
            value = DEFAULT_HEARTBEAT_INTERVAL_SECONDS
        return max(value, MIN_HEARTBEAT_INTERVAL_SECONDS)

    def http_timeout_seconds(self) -> float:
        value = float(self.config.get("timeout_sec", 30))
        if not math.isfinite(value) or value <= 0:
            raise ValueError("invalid_executor_timeout")
        return min(value, 120.0)

    def process_timeout_seconds(self, *, max_seconds: int) -> int:
        value = int(self.config.get("timeout_sec", 300))
        if value <= 0:
            raise ValueError("invalid_executor_timeout")
        return min(value, max_seconds)


__all__ = [
    "AgentWakeupAdapterConfig",
    "DEFAULT_AGENT_WAKEUP_ACTION",
    "DEFAULT_AGENT_WAKEUP_ADAPTER_TYPE",
    "DEFAULT_HEARTBEAT_INTERVAL_SECONDS",
    "MIN_HEARTBEAT_INTERVAL_SECONDS",
]
