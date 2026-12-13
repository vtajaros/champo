"""Unit tests for Gemini JSON Schema sanitization."""

from __future__ import annotations

import copy
from enum import StrEnum
from typing import Any

from google.genai import types
from pydantic import BaseModel, ConfigDict, Field

from champo.providers.gemini_provider import sanitize_schema_for_gemini


class _Severity(StrEnum):
    LOW = "low"
    HIGH = "high"


class _Tag(BaseModel):
    model_config = ConfigDict(extra="forbid")

    key: str = Field(description="Tag key")
    value: str | None = Field(default=None, description="Optional tag value")


class _ComplexToolArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    target: str = Field(description="Target name")
    count: int | None = Field(default=1, ge=1, le=100, description="Repeat count")
    severity: _Severity = Field(default=_Severity.LOW, description="Severity level")
    primary_tag: _Tag | None = Field(default=None, description="Optional primary tag")
    tags: list[_Tag] = Field(default_factory=list, description="Additional tags")


class _EmptyArgs(BaseModel):
    pass


def _collect_keys(node: Any) -> set[str]:
    keys: set[str] = set()
    if isinstance(node, dict):
        for k, v in node.items():
            keys.add(k)
            keys.update(_collect_keys(v))
    elif isinstance(node, list):
        for item in node:
            keys.update(_collect_keys(item))
    return keys


def test_sanitize_flattens_pydantic_nullable_anyof_and_strips_unsupported_keywords() -> None:
    raw = _ComplexToolArgs.model_json_schema()
    raw["$schema"] = "https://json-schema.org/draft/2020-12/schema"
    snapshot = copy.deepcopy(raw)

    sanitized = sanitize_schema_for_gemini(raw)

    # Original schema dict must not be mutated.
    assert raw == snapshot

    all_keys = _collect_keys(sanitized)
    for forbidden in ("$defs", "$ref", "$schema", "title", "default", "additionalProperties"):
        assert forbidden not in all_keys

    props = sanitized["properties"]
    assert props["target"]["type"] == "string"
    assert props["target"]["description"] == "Target name"

    # Optional int | None flattened to nullable integer without anyOf.
    assert "anyOf" not in props["count"]
    assert props["count"]["type"] == "integer"
    assert props["count"]["nullable"] is True
    assert props["count"]["description"] == "Repeat count"

    # Enum $ref inlined cleanly.
    assert props["severity"]["type"] == "string"
    assert set(props["severity"]["enum"]) == {"low", "high"}

    # Optional nested model ($ref inside anyOf with null) inlined and marked nullable.
    primary_tag = props["primary_tag"]
    assert "anyOf" not in primary_tag
    assert primary_tag["type"] == "object"
    assert primary_tag["nullable"] is True
    assert primary_tag["properties"]["key"]["type"] == "string"
    assert primary_tag["properties"]["value"]["type"] == "string"
    assert primary_tag["properties"]["value"]["nullable"] is True

    # Array items $ref inlined cleanly.
    tags = props["tags"]
    assert tags["type"] == "array"
    assert tags["items"]["type"] == "object"
    assert tags["items"]["properties"]["key"]["type"] == "string"

    # Real google-genai SDK Schema must accept the sanitized output.
    parsed = types.Schema.model_validate(sanitized)
    assert parsed.type == types.Type.OBJECT
    assert parsed.properties is not None
    assert parsed.properties["count"].nullable is True
    assert parsed.properties["primary_tag"].nullable is True


def test_sanitize_empty_pydantic_model_validates_against_genai_schema() -> None:
    raw = _EmptyArgs.model_json_schema()
    sanitized = sanitize_schema_for_gemini(raw)

    assert sanitized == {"type": "object", "properties": {}}
    parsed = types.Schema.model_validate(sanitized)
    assert parsed.type == types.Type.OBJECT


def test_sanitize_handles_null_first_anyof_and_type_union_list() -> None:
    raw: dict[str, Any] = {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "title": "ManualSchema",
        "type": "object",
        "additionalProperties": False,
        "properties": {
            "note": {
                "anyOf": [{"type": "null"}, {"type": "string", "minLength": 1}],
                "default": None,
                "description": "Nullable note",
            },
            "flag": {
                "type": ["boolean", "null"],
                "default": False,
            },
        },
    }

    sanitized = sanitize_schema_for_gemini(raw)

    assert sanitized["properties"]["note"] == {
        "type": "string",
        "minLength": 1,
        "nullable": True,
        "description": "Nullable note",
    }
    assert sanitized["properties"]["flag"] == {
        "type": "boolean",
        "nullable": True,
    }
    parsed = types.Schema.model_validate(sanitized)
    assert parsed.properties is not None
    assert parsed.properties["note"].nullable is True
    assert parsed.properties["flag"].nullable is True
