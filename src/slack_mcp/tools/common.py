"""Lean, strict JSON Schema property builders (100% described, zero regex token bloat)."""

from __future__ import annotations

from typing import Any


def prop_workspace() -> dict[str, Any]:
    return {
        "type": "string",
        "maxLength": 200,
        "description": "Workspace ID or name (default if omitted).",
    }


def prop_limit(default: int = 50) -> dict[str, Any]:
    return {
        "type": "integer",
        "minimum": 1,
        "maximum": 100,
        "description": f"Page size 1-100 (default {default}).",
    }


def prop_cursor() -> dict[str, Any]:
    return {
        "type": "string",
        "maxLength": 128,
        "description": "next_cursor from previous page.",
    }


def prop_query(required: bool = True, desc: str = "Search query.") -> dict[str, Any]:
    schema: dict[str, Any] = {"type": "string", "maxLength": 2000, "description": desc}
    if required:
        schema["minLength"] = 1
    return schema


def prop_channel_target() -> dict[str, Any]:
    return {
        "type": "string",
        "minLength": 1,
        "maxLength": 200,
        "description": "Channel/DM ID, #channel, or @person.",
    }


def prop_timestamp() -> dict[str, Any]:
    return {
        "type": "string",
        "pattern": r"^[0-9]+(\.[0-9]+)?$",
        "description": "Parent message ts.",
    }


def prop_time_bound(label: str) -> dict[str, Any]:
    return {
        "type": "string",
        "maxLength": 40,
        "description": f"{label}: ts, ISO date, or 24h/7d.",
    }


def prop_types() -> dict[str, Any]:
    return {
        "type": "string",
        "maxLength": 100,
        "description": "public_channel,private_channel,im,mpim.",
    }


def prop_format() -> dict[str, Any]:
    return {
        "type": "string",
        "enum": ["compact", "json"],
        "description": "compact (default) or json.",
    }


def prop_bool(desc: str) -> dict[str, Any]:
    return {"type": "boolean", "description": desc}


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
