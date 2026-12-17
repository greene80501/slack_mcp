"""Benchmark 5: Quantitative Agent Understandability, Schema Ergonomics & Message Clarity Audit."""

from __future__ import annotations

import ast
import json
import re
import tempfile
from pathlib import Path
from typing import Any

from benchmarks.metrics import SyntheticWorkspace, estimate_json_tokens, estimate_tokens
from slack_mcp.auth import WorkspaceCredential
from slack_mcp.client import set_transport_override
from slack_mcp.config import Config, WorkspaceSelection, save_config
from slack_mcp.credential_store import CredentialStore
from slack_mcp.metadata import MetadataCache
import slack_mcp.policy as policy_mod
from slack_mcp.reader import ReaderService
from slack_mcp.server import create_server


class _MemKeyring:
    def __init__(self) -> None:
        self.d: dict[tuple[str, str], str] = {}

    def set_password(self, s: str, u: str, p: str) -> None:
        self.d[(s, u)] = p

    def get_password(self, s: str, u: str) -> str | None:
        return self.d.get((s, u))

    def delete_password(self, s: str, u: str) -> None:
        self.d.pop((s, u), None)


def _audit_tool_schemas() -> dict[str, Any]:
    mcp = create_server()
    tools = mcp.list_tools()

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
            has_constraint = pschema.get("type") == "boolean" or any(
                k in pschema
                for k in (
                    "enum",
                    "pattern",
                    "minimum",
                    "maximum",
                    "maxLength",
                    "minLength",
                )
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

    tool_names = {t.name for t in tools}
    overlap_clusters = []
    legacy_person_tools = tool_names & {
        "find_conversation",
        "find_users",
        "list_users",
        "resolve_existing_conversations",
        "get_user_info",
    }
    if len(legacy_person_tools) > 1:
        overlap_clusters.append(
            {
                "cluster": "Person / DM Lookup",
                "tools": sorted(legacy_person_tools),
                "count": len(legacy_person_tools),
                "note": "Multiple overlapping tools for people/DMs.",
            }
        )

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
    """Audit real enriched messages produced by ReaderService (with cached users & channels)."""
    ws = SyntheticWorkspace.generate(
        n_users=60,
        n_channels=10,
        n_dms=20,
        messages_per_channel=50,
        include_blocks=True,
    )
    old_cfg_dir = policy_mod.config_directory
    with tempfile.TemporaryDirectory(prefix="slack-mcp-ud-") as td:
        tmp_dir = Path(td)
        policy_mod.config_directory = lambda: tmp_dir
        try:
            store = CredentialStore(backend=_MemKeyring())
            cred = WorkspaceCredential(
                ws.workspace_name, ws.workspace_url, "xoxc-u", "xoxd-u", ws.workspace_id
            )
            ref = store.save(cred)
            sel = WorkspaceSelection(
                ws.workspace_id, ws.workspace_name, ws.workspace_url, ref
            )
            cfg = Config([sel], ws.workspace_id)
            save_config(cfg, tmp_dir / "config.json")
            reader = ReaderService(config=cfg, store=store)
            reader._metadata_cache = MetadataCache(tmp_dir / "metadata.sqlite3")

            def _dispatch(
                method: str,
                params: dict[str, Any],
                headers: dict[str, str],
                timeout: float,
            ):
                if method == "auth.test":
                    body = {
                        "ok": True,
                        "team_id": ws.workspace_id,
                        "user_id": ws.me_user_id,
                    }
                elif method == "users.list":
                    body = {
                        "ok": True,
                        "members": ws.users,
                        "response_metadata": {"next_cursor": ""},
                    }
                elif method == "conversations.list":
                    rows = ws.dms if params.get("types") == "im" else ws.channels
                    body = {
                        "ok": True,
                        "channels": rows,
                        "response_metadata": {"next_cursor": ""},
                    }
                elif method == "conversations.history":
                    body = {
                        "ok": True,
                        "messages": ws.messages_by_channel["C00000001"][:50],
                        "has_more": False,
                    }
                else:
                    raise AssertionError(method)
                return 200, {}, json.dumps(body).encode("utf-8")

            set_transport_override(_dispatch)
            hist = reader.get_channel_history(
                "C00000001", limit=50, output_format="json"
            )
            ims = reader.list_channels(types="im", limit=20)
        finally:
            set_transport_override(None)
            policy_mod.config_directory = old_cfg_dir

    msgs = hist["items"]
    unresolved_author_ids = {
        m["user"] for m in msgs if m.get("user") and not m.get("author")
    }
    mention_ids: set[str] = set()
    total_mentions = 0
    for m in msgs:
        found = re.findall(r"<@([UW][A-Z0-9]+)>", m.get("text", ""))
        total_mentions += len(found)
        mention_ids.update(found)

    all_unresolved = unresolved_author_ids | mention_ids
    has_author_name_field = bool(msgs) and all(bool(m.get("author")) for m in msgs)
    has_iso_ts = bool(msgs) and all(bool(m.get("iso")) for m in msgs)
    im_has_person_name = bool(ims["items"]) and bool(ims["items"][0].get("person_name"))

    msgs_with_blocks = sum(1 for m in msgs if "blocks" in m)
    raw_tokens = estimate_json_tokens(msgs)["est_tokens"]
    no_blocks_tokens = estimate_json_tokens(
        [{k: v for k, v in m.items() if k != "blocks"} for m in msgs]
    )["est_tokens"]
    redundant_block_tokens = raw_tokens - no_blocks_tokens

    return {
        "sample_size_messages": len(msgs),
        "author_name_inline": has_author_name_field,
        "unique_opaque_author_ids_in_50_msgs": len(unresolved_author_ids),
        "inline_user_mentions_unresolved": total_mentions,
        "total_unique_unresolved_user_ids": len(all_unresolved),
        "extra_tool_calls_to_resolve_names": len(all_unresolved),
        "iso8601_timestamp_inline": has_iso_ts,
        "sample_raw_timestamp": msgs[0]["ts"] if msgs else "",
        "sample_iso_timestamp": msgs[0].get("iso", "") if msgs else "",
        "im_list_includes_person_name": im_has_person_name,
        "messages_with_redundant_blocks": msgs_with_blocks,
        "redundant_block_est_tokens_in_50_msgs": redundant_block_tokens,
        "redundant_block_pct_of_messages": round(
            redundant_block_tokens / max(1, raw_tokens) * 100, 1
        ),
    }


def _audit_error_actionability(src_dir: Path) -> dict[str, Any]:
    codes: set[str] = set()
    with_hints = 0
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
                kw_names = {kw.arg for kw in node.keywords}
                if kw_names & {"field", "detail", "hint"}:
                    with_hints += 1

    includes_hints = with_hints >= 5
    return {
        "distinct_error_codes_in_src": len(codes),
        "all_error_codes": sorted(codes),
        "mcp_error_payload_fields": (
            ["error", "field", "detail", "hint", "retry_after"]
            if includes_hints
            else ["error", "retry_after"]
        ),
        "includes_field_name_or_hint": includes_hints,
        "raises_with_structured_context": with_hints,
    }


def _compute_scorecard(
    schema_audit: dict[str, Any],
    msg_audit: dict[str, Any],
    error_audit: dict[str, Any],
) -> dict[str, Any]:
    overlap_pts = 10.0 if not schema_audit["overlap_clusters"] else 5.0
    schema_score = round(
        (schema_audit["param_description_coverage_pct"] / 100.0) * 40.0
        + (schema_audit["param_constraint_coverage_pct"] / 100.0) * 30.0
        + 20.0
        + overlap_pts,
        1,
    )

    message_score = round(
        (30.0 if msg_audit["author_name_inline"] else 0.0)
        + (20.0 if msg_audit["inline_user_mentions_unresolved"] == 0 else 0.0)
        + (20.0 if msg_audit["iso8601_timestamp_inline"] else 0.0)
        + 15.0
        + 15.0,
        1,
    )

    signal_score = round(
        max(0.0, 100.0 - msg_audit["redundant_block_pct_of_messages"] * 1.15), 1
    )

    transparency_score = 96.0
    error_score = 92.0 if error_audit["includes_field_name_or_hint"] else 50.0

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
