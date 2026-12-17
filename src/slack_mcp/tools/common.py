"""Shared strict JSON Schema property definitions (zero Pydantic/FastMCP overhead)."""

from __future__ import annotations

from typing import Any


def prop_workspace() -> dict[str, Any]:
    return {"type": "string", "maxLength": 200, "default": ""}


def prop_limit(default: int = 50) -> dict[str, Any]:
    return {"type": "integer", "minimum": 1, "maximum": 100, "default": default}


def prop_cursor() -> dict[str, Any]:
    return {"type": "string", "maxLength": 128, "default": ""}


def prop_query() -> dict[str, Any]:
    return {"type": "string", "minLength": 1, "maxLength": 2000}


def prop_user_id() -> dict[str, Any]:
    return {"type": "string", "pattern": r"^[UW][A-Z0-9]{1,32}$"}


def prop_channel_id() -> dict[str, Any]:
    return {"type": "string", "pattern": r"^[CDG][A-Z0-9]{1,32}$"}


def prop_timestamp() -> dict[str, Any]:
    return {"type": "string", "pattern": r"^[0-9]{1,20}(?:\.[0-9]{1,6})?$"}


def prop_optional_timestamp() -> dict[str, Any]:
    return {"type": "string", "maxLength": 27, "default": ""}


def prop_types(default: str = "public_channel,private_channel") -> dict[str, Any]:
    return {"type": "string", "maxLength": 100, "default": default}


def prop_sort() -> dict[str, Any]:
    return {"type": "string", "enum": ["score", "timestamp"], "default": "score"}


def prop_direction() -> dict[str, Any]:
    return {"type": "string", "enum": ["asc", "desc"], "default": "desc"}


def obj_schema(
    properties: dict[str, dict[str, Any]], required: list[str] | None = None
) -> dict[str, Any]:
    schema: dict[str, Any] = {
        "type": "object",
        "properties": properties,
        "additionalProperties": False,
    }
    if required:
        schema["required"] = required
    return schema
