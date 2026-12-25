"""Unit tests for PJM core configuration values."""

import pytest
from pydantic import ValidationError

from agents.pjm_agent.core.config import PJMCoreConfig
from shared.config import Settings


def test_pjm_core_config_prefers_decompose_notification_open_id() -> None:
    config = PJMCoreConfig.from_values(
        feishu_report_chat_id="report-chat",
        decompose_notify_open_id="approval-open-id",
    )

    assert config.decompose_notification_chat_id == "approval-open-id"


def test_pjm_core_config_falls_back_to_report_chat_id() -> None:
    config = PJMCoreConfig.from_values(
        feishu_report_chat_id="report-chat",
        decompose_notify_open_id="",
    )

    assert config.decompose_notification_chat_id == "report-chat"


def test_pjm_core_config_uses_planner_fallback_model_when_empty() -> None:
    config = PJMCoreConfig.from_values(decompose_model="")

    assert config.decompose_model == "claude-sonnet-4-20250514"


def test_pjm_core_config_parses_decompose_project_ids() -> None:
    config = PJMCoreConfig.from_values(decompose_project_ids="1, 2, , 3")

    assert config.decompose_project_ids == ("1", "2", "3")


def test_openproject_type_ids_use_environment(monkeypatch) -> None:
    monkeypatch.setenv("OPENPROJECT_USER_STORY_TYPE_ID", "6")
    monkeypatch.setenv("OPENPROJECT_TASK_TYPE_ID", "1")

    settings = Settings(_env_file=None)

    assert settings.openproject_user_story_type_id == 6
    assert settings.openproject_task_type_id == 1


@pytest.mark.parametrize("name", ["OPENPROJECT_USER_STORY_TYPE_ID", "OPENPROJECT_TASK_TYPE_ID"])
@pytest.mark.parametrize("value", ["0", "-1", "1.5", "true"])
def test_openproject_type_ids_require_positive_integers(monkeypatch, name, value) -> None:
    monkeypatch.setenv(name, value)

    with pytest.raises(ValidationError, match=name.lower()):
        Settings(_env_file=None)
