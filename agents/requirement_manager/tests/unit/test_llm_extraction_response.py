"""Unit tests for the Requirement LLM extraction response ACL."""

from __future__ import annotations

import json

import pytest

from agents.requirement_manager.core.llm_extraction_response import (
    LLMExtractionResponse,
)


def test_llm_extraction_response_translates_markdown_json_to_local_vocabulary() -> None:
    response = LLMExtractionResponse.from_text(
        """
        ```json
        {
          "requirements": [
            {
              "title": "Offline recording",
              "description": "Import offline recordings",
              "category": "feature",
              "priority": "高",
              "source_quote": "Need offline recording"
            }
          ],
          "decisions": [{"content": "Ship MVP", "decided_by": "PM"}],
          "open_questions": [{"question": "Which file format?", "context": "Import"}]
        }
        ```
        """
    )

    assert response.requirements[0].title == "Offline recording"
    assert response.requirements[0].category == "功能"
    assert response.requirements[0].priority == "high"
    assert response.decisions[0].content == "Ship MVP"
    assert response.open_questions[0].question == "Which file format?"


def test_llm_extraction_response_ignores_non_mapping_items() -> None:
    response = LLMExtractionResponse.from_text(
        """
        {
          "requirements": ["bad", {"title": "Security", "category": "security"}],
          "decisions": {},
          "open_questions": null
        }
        """
    )

    assert len(response.requirements) == 1
    assert response.requirements[0].title == "Security"
    assert response.requirements[0].description == ""
    assert response.requirements[0].category == "安全"
    assert response.decisions == ()
    assert response.open_questions == ()


@pytest.mark.parametrize(
    "response",
    ["", "not json", "null", "[]", "{}", '{"requirements":null}', '{"requirements":"none"}'],
)
def test_extraction_requires_an_explicit_requirement_list(response: str) -> None:
    with pytest.raises(ValueError):
        LLMExtractionResponse.from_text(response)


@pytest.mark.parametrize(
    ("collection", "field"),
    [
        ("requirements", "description"),
        ("requirements", "source_quote"),
        ("open_questions", "question"),
        ("open_questions", "context"),
    ],
)
def test_extracted_text_must_be_storable(collection: str, field: str) -> None:
    payload = {"requirements": [{"title": "Export"}], "open_questions": [{"question": "When?"}]}
    payload[collection][0][field] = "bad\x00text"
    with pytest.raises(ValueError):
        LLMExtractionResponse.from_text(json.dumps(payload))


def test_only_an_explicit_empty_list_can_produce_no_requirements() -> None:
    def titles(rows):
        response = LLMExtractionResponse.from_text(json.dumps({"requirements": rows}))
        return [requirement.title for requirement in response.requirements]

    assert titles([]) == []
    valid = [{"title": "Export"}, {"title": "Import"}]
    invalid = [
        None,
        "skip",
        {},
        {"title": None},
        {"title": 1},
        {"title": []},
        {"title": " \t"},
        {"title": "a" * 257},
        {"title": "bad\x00title"},
    ]
    for row in invalid:
        with pytest.raises(ValueError):
            titles([row])
        for position in range(len(valid) + 1):
            assert titles(valid[:position] + [row] + valid[position:]) == ["Export", "Import"]
    with pytest.raises(ValueError):
        titles(invalid)
    assert titles([{"title": "a" * 256}]) == ["a" * 256]
