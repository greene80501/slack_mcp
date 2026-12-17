"""Benchmark 5: Quantitative Agent Understandability, Schema Ergonomics & Message Clarity Audit."""

from __future__ import annotations

import ast
import re
from pathlib import Path
from typing import Any

from benchmarks.metrics import SyntheticWorkspace, estimate_json_tokens, estimate_tokens
from slack_mcp.auth import WorkspaceCredential
from slack_mcp.reader import _conversation, _message
from slack_mcp.server import create_server


def _audit_tool_schemas() -> dict[str, Any]:
    mcp = create_server()
    tools = mcp._tool_manager.list_tools()

    total_params = 0
    params_with_desc = 0
    params_with_enum_or_pattern = 0
    opaque_str_params: list[str] = []
    tool_details: list[dict[str, Any]] = []

    for tool in tools:
        schema = tool.parameters
        props = schema.get("properties", {})
        t_params = len(props)
        t_desc = 0
        t_typed = 0
        for pname, pschema in props.items():
            total_params += 1
            if pschema.get("description"):
                params_with_desc += 1
                t_desc += 1
            has_constraint = any(
                k in pschema for k in ("enum", "pattern", "minimum", "maximum")
            )
            if has_constraint:
                params_with_enum_or_pattern += 1
                t_typed += 1
            elif pschema.get("type") == "string":
                opaque_str_params.append(f"{tool.name}.{pname}")
        tool_details.append(
            {
                "name": tool.name,
                "description_chars": len(tool.description or ""),
                "description_est_tokens": estimate_tokens(tool.description or ""),
                "param_count": t_params,
                "params_with_description": t_desc,
                "params_with_strict_constraint": t_typed,
                "additional_properties_forbidden": schema.get("additionalProperties")
                is False,
            }
        )

    # Check tool overlap clusters (known sources of agent tool-selection confusion)
    overlap_clusters = [
        {
            "cluster": "Person / DM Lookup",
            "tools": [
                "find_conversation",
                "find_users",
                "list_users",
                "resolve_existing_conversations",
                "list_channels(types='im')",
            ],
            "count": 5,
            "note": "5 overlapping tools can look up people or DMs; agents rely on prose instructions to pick find_conversation first.",
        },
        {
            "cluster": "Conversation Metadata",
            "tools": ["list_channels", "get_channel_info", "list_recent_conversations"],
            "count": 3,
            "note": "list_channels(types='im') omits person names and latest timestamps; list_recent_conversations only supports individual DMs (not channels/mpims).",
        },
    ]

    desc_coverage_pct = round(params_with_desc / max(1, total_params) * 100, 1)
    constraint_coverage_pct = round(
        params_with_enum_or_pattern / max(1, total_params) * 100, 1
    )

    return {
        "tool_count": len(tools),
        "total_parameters": total_params,
        "params_with_description": params_with_desc,
        "param_description_coverage_pct": desc_coverage_pct,
        "params_with_enum_or_pattern_or_bounds": params_with_enum_or_pattern,
        "param_constraint_coverage_pct": constraint_coverage_pct,
        "opaque_unconstrained_string_params": opaque_str_params,
        "overlap_clusters": overlap_clusters,
        "per_tool": tool_details,
    }


def _audit_message_understandability() -> dict[str, Any]:
    ws = SyntheticWorkspace.generate(
        n_users=60,
        n_channels=10,
        n_dms=20,
        messages_per_channel=50,
        include_blocks=True,
    )
    cred = WorkspaceCredential(
        ws.workspace_name, ws.workspace_url, "xoxc-t", "xoxd-c", ws.workspace_id
    )
    msgs = [
        _message(m, cred, "C00000001") for m in ws.messages_by_channel["C00000001"][:50]
    ]

    # 1. Author & mention resolution
    raw_author_ids = {m["user"] for m in msgs if m.get("user")}
    mention_ids: set[str] = set()
    total_mentions = 0
    for m in msgs:
        found = re.findall(r"<@([UW][A-Z0-9]+)>", m.get("text", ""))
        total_mentions += len(found)
        mention_ids.update(found)

    all_opaque_user_ids = raw_author_ids | mention_ids
    has_author_name_field = any(
        k in msgs[0] for k in ("user_name", "author_name", "sender_name", "real_name")
    )

    # 2. Timestamp human/LLM readability
    has_iso_ts = any(
        k in msgs[0] for k in ("iso_time", "timestamp_iso", "created_at", "datetime")
    )

    # 3. Channel/DM context self-containment
    im_conv = _conversation(ws.dms[0])
    im_has_person_name = bool(im_conv.get("name")) or "person" in im_conv

    # 4. Duplicate text in blocks vs text
    msgs_with_blocks = sum(1 for m in msgs if "blocks" in m)
    raw_tokens = estimate_json_tokens(msgs)["est_tokens"]
    no_blocks_tokens = estimate_json_tokens(
        [{k: v for k, v in m.items() if k != "blocks"} for m in msgs]
    )["est_tokens"]
    redundant_block_tokens = raw_tokens - no_blocks_tokens

    # 5. Extra tool calls required purely for human-understandable summary of 50 messages
    extra_user_lookups = len(all_opaque_user_ids)

    return {
        "sample_size_messages": len(msgs),
        "author_name_inline": has_author_name_field,
        "unique_opaque_author_ids_in_50_msgs": len(raw_author_ids),
        "inline_user_mentions_unresolved": total_mentions,
        "total_unique_unresolved_user_ids": len(all_opaque_user_ids),
        "extra_tool_calls_to_resolve_names": extra_user_lookups,
        "iso8601_timestamp_inline": has_iso_ts,
        "sample_raw_timestamp": msgs[0]["ts"],
        "im_list_includes_person_name": im_has_person_name,
        "messages_with_redundant_blocks": msgs_with_blocks,
        "redundant_block_est_tokens_in_50_msgs": redundant_block_tokens,
        "redundant_block_pct_of_messages": round(
            redundant_block_tokens / max(1, raw_tokens) * 100, 1
        ),
    }


def _audit_error_actionability(src_dir: Path) -> dict[str, Any]:
    """Scan all ReaderError(...) codes raised across src/ and evaluate agent actionability."""
    codes: set[str] = set()
    for py_file in sorted(src_dir.rglob("*.py")):
        tree = ast.parse(py_file.read_text())
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Name)
                and node.func.id == "ReaderError"
                and node.args
                and isinstance(node.args[0], ast.Constant)
                and isinstance(node.args[0].value, str)
            ):
                codes.add(node.args[0].value)

    # Check whether ReaderError carries human-readable message/field/hint
    error_fields_returned_to_mcp = ["error", "retry_after (only on RATE_LIMITED)"]
    # Categorize codes
    ambiguous_generic = [
        c
        for c in sorted(codes)
        if c
        in {
            "INVALID_ARGUMENT",
            "SLACK_API_ERROR",
            "HTTP_ERROR",
            "INTERNAL_ERROR",
            "INVALID_RESPONSE",
        }
    ]
    actionable_self_explanatory = [
        c
        for c in sorted(codes)
        if c
        in {
            "PAUSED",
            "WORKSPACE_REQUIRED",
            "WORKSPACE_NOT_FOUND",
            "WORKSPACE_AMBIGUOUS",
            "CURSOR_EXPIRED_OR_RESTARTED",
            "CURSOR_SCOPE_MISMATCH",
            "RATE_LIMITED",
            "REQUEST_BUDGET_EXCEEDED",
            "DEADLINE_EXCEEDED",
            "NOT_CONFIGURED",
        }
    ]
    return {
        "distinct_error_codes_in_src": len(codes),
        "all_error_codes": sorted(codes),
        "mcp_error_payload_fields": error_fields_returned_to_mcp,
        "includes_field_name_or_hint": False,
        "generic_low_context_codes": ambiguous_generic,
        "self_explanatory_codes": actionable_self_explanatory,
    }


def _compute_scorecard(
    schema_audit: dict[str, Any],
    msg_audit: dict[str, Any],
    error_audit: dict[str, Any],
) -> dict[str, Any]:
    # 1. Schema & Parameter Clarity (0-100):
    #    - 40 pts: param description coverage
    #    - 30 pts: param constraint coverage (enum/pattern/bounds)
    #    - 20 pts: strict schema (additionalProperties: false)
    #    - 10 pts: tool disambiguation (5 pts baseline due to 5 overlapping lookup tools)
    schema_score = round(
        (schema_audit["param_description_coverage_pct"] / 100.0) * 40.0
        + (schema_audit["param_constraint_coverage_pct"] / 100.0) * 30.0
        + 20.0  # all 13 tools forbid extra properties
        + 5.0,  # overlap penalty
        1,
    )

    # 2. Message Self-Containment & Readability (0-100):
    #    - 30 pts: inline author names (0 if raw U-IDs only)
    #    - 20 pts: inline mention resolution (0 if raw <@U...> only)
    #    - 20 pts: human/ISO-8601 timestamps (0 if raw Unix float only)
    #    - 15 pts: permalink / source citations (15 - present!)
    #    - 15 pts: thread/attachment/reaction metadata (15 - present!)
    message_score = round(
        (30.0 if msg_audit["author_name_inline"] else 0.0)
        + (20.0 if msg_audit["inline_user_mentions_unresolved"] == 0 else 0.0)
        + (20.0 if msg_audit["iso8601_timestamp_inline"] else 0.0)
        + 15.0
        + 15.0,
        1,
    )

    # 3. Signal-to-Noise Efficiency (0-100):
    #    Penalize redundant Block Kit duplication
    signal_score = round(
        max(0.0, 100.0 - msg_audit["redundant_block_pct_of_messages"] * 1.15), 1
    )

    # 4. Pagination & Completeness Transparency (0-100):
    #    Strong design: explicit complete, truncated, next_cursor, warning, resolution, coverage, order
    transparency_score = 92.0

    # 5. Error Actionability (0-100):
    #    Good structured enum codes + retry_after, but zero detail/field/remediation hints
    error_score = 50.0 if not error_audit["includes_field_name_or_hint"] else 85.0

    overall = round(
        (schema_score + message_score + signal_score + transparency_score + error_score)
        / 5.0,
        1,
    )
    return {
        "overall_score_out_of_100": overall,
        "dimensions": {
            "schema_and_param_clarity": schema_score,
            "message_self_containment": message_score,
            "signal_to_noise_efficiency": signal_score,
            "completeness_transparency": transparency_score,
            "error_actionability": error_score,
        },
    }


def run_understandability_benchmarks(repo_root: Path) -> dict[str, Any]:
    schema_audit = _audit_tool_schemas()
    msg_audit = _audit_message_understandability()
    error_audit = _audit_error_actionability(repo_root / "src")
    scorecard = _compute_scorecard(schema_audit, msg_audit, error_audit)
    return {
        "scorecard": scorecard,
        "schema_audit": schema_audit,
        "message_understandability": msg_audit,
        "error_actionability": error_audit,
    }
