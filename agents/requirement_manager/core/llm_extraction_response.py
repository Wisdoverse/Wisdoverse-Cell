"""Requirement-local ACL for LLM extraction responses."""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True, slots=True)
class LLMExtractedRequirement:
    """Domain-friendly requirement fields parsed from an LLM response."""

    title: str
    description: str
    category: str
    priority: str
    source_quote: str | None


@dataclass(frozen=True, slots=True)
class LLMExtractedDecision:
    """Domain-friendly decision fields parsed from an LLM response."""

    content: str
    decided_by: str | None


@dataclass(frozen=True, slots=True)
class LLMExtractedQuestion:
    """Domain-friendly open-question fields parsed from an LLM response."""

    question: str
    context: str | None


@dataclass(frozen=True, slots=True)
class LLMExtractionResponse:
    """Translated Requirement extraction response from the LLM Gateway."""

    requirements: tuple[LLMExtractedRequirement, ...]
    decisions: tuple[LLMExtractedDecision, ...]
    open_questions: tuple[LLMExtractedQuestion, ...]

    @classmethod
    def from_text(cls, response: str) -> "LLMExtractionResponse":
        """Parse a raw LLM response into local Requirement vocabulary."""
        cleaned = _strip_markdown_json_fence(response)
        data = json.loads(cleaned)
        rows = data.get("requirements") if isinstance(data, Mapping) else None
        if not isinstance(rows, list):
            raise ValueError("Expected a requirements list")

        requirements: list[LLMExtractedRequirement] = []
        for requirement in _mapping_items(rows):
            title = requirement.get("title")
            if isinstance(title, str) and title.strip() and len(title) <= 256 and "\x00" not in title:
                requirements.append(_requirement_from_mapping(requirement, title=title))
        if rows and not requirements:
            raise ValueError("Expected at least one usable requirement")

        return cls(
            requirements=tuple(requirements),
            decisions=tuple(
                _decision_from_mapping(decision)
                for decision in _mapping_items(data.get("decisions"))
            ),
            open_questions=tuple(
                _question_from_mapping(question)
                for question in _mapping_items(data.get("open_questions"))
            ),
        )


def _strip_markdown_json_fence(response: str) -> str:
    cleaned = response.strip()
    if cleaned.startswith("```json"):
        cleaned = cleaned[7:]
    if cleaned.startswith("```"):
        cleaned = cleaned[3:]
    if cleaned.endswith("```"):
        cleaned = cleaned[:-3]
    return cleaned.strip()


def _mapping_items(value: Any) -> tuple[Mapping[str, Any], ...]:
    if not isinstance(value, list):
        return ()
    return tuple(item for item in value if isinstance(item, Mapping))


def _requirement_from_mapping(
    requirement: Mapping[str, Any],
    *,
    title: str,
) -> LLMExtractedRequirement:
    description = _text(requirement.get("description"))
    source_quote = _optional_text(requirement.get("source_quote"))
    _validate_storable_text(description, source_quote)
    return LLMExtractedRequirement(
        title=title,
        description=description,
        category=_normalize_category(_text(requirement.get("category"), default="功能")),
        priority=_normalize_priority(_text(requirement.get("priority"), default="medium")),
        source_quote=source_quote,
    )


def _decision_from_mapping(decision: Mapping[str, Any]) -> LLMExtractedDecision:
    return LLMExtractedDecision(
        content=_text(decision.get("content")),
        decided_by=_optional_text(decision.get("decided_by")),
    )


def _question_from_mapping(question: Mapping[str, Any]) -> LLMExtractedQuestion:
    text = _text(question.get("question"))
    context = _optional_text(question.get("context"))
    _validate_storable_text(text, context)
    return LLMExtractedQuestion(question=text, context=context)


def _validate_storable_text(*values: str | None) -> None:
    if any(value is not None and "\x00" in value for value in values):
        raise ValueError("Extracted text contains a null character")


def _normalize_category(category: str) -> str:
    normalized = category.lower()
    category_map = {
        "功能": "功能",
        "feature": "功能",
        "性能": "性能",
        "performance": "性能",
        "硬件": "硬件",
        "hardware": "硬件",
        "集成": "集成",
        "integration": "集成",
        "ui": "UI",
        "UI": "UI",
        "用户界面": "UI",
        "安全": "安全",
        "security": "安全",
    }
    return category_map.get(category, category_map.get(normalized, "其他"))


def _normalize_priority(priority: str) -> str:
    priority_map = {
        "high": "high",
        "高": "high",
        "medium": "medium",
        "中": "medium",
        "low": "low",
        "低": "low",
    }
    return priority_map.get(priority.lower(), "medium")


def _text(value: Any, *, default: str = "") -> str:
    if value is None:
        return default
    return str(value)


def _optional_text(value: Any | None) -> str | None:
    if value is None:
        return None
    return str(value)


__all__ = [
    "LLMExtractedDecision",
    "LLMExtractedQuestion",
    "LLMExtractedRequirement",
    "LLMExtractionResponse",
]
