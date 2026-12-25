"""Tests for coordinator prompt contract references."""

from services.orchestration.coordinator.core.prompts import build_system_prompt
from shared.schemas.event import EventTypes


def test_system_prompt_uses_canonical_event_names() -> None:
    prompt = build_system_prompt()

    assert EventTypes.PM_PRD_READY in prompt
    assert "pm.prd_ready" not in prompt


def test_system_prompt_omits_coordinator_dev_release_instructions() -> None:
    prompt = build_system_prompt()

    assert '"dev-agent"' not in prompt
    assert "- For dev-agent:" not in prompt
    assert "before sending work to dev-agent" not in prompt
