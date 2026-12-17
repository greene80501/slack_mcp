"""Zero-dependency, pure-stdlib MCP stdio JSON-RPC 2.0 server."""

from __future__ import annotations

from dataclasses import dataclass
import json
import re
import sys
import threading
from typing import Any, Callable

from slack_mcp.pages import compact, wire_size
from slack_mcp.policy import CANCELLATION, ReaderError

SUPPORTED_PROTOCOLS = (
    "2025-11-25",
    "2025-06-18",
    "2025-03-26",
    "2024-11-05",
)

READ_ONLY_ANNOTATIONS = {
    "readOnlyHint": True,
    "destructiveHint": False,
    "idempotentHint": True,
    "openWorldHint": True,
}


@dataclass(frozen=True)
class ToolSpec:
    name: str
    description: str
    parameters: dict[str, Any]
    handler: Callable[..., Any]
    annotations: dict[str, Any] = None  # type: ignore[assignment]

    def __post_init__(self) -> None:
        if self.annotations is None:
            object.__setattr__(self, "annotations", dict(READ_ONLY_ANNOTATIONS))


def validate_tool_args(schema: dict[str, Any], args: Any) -> dict[str, Any]:
    """Strict JSON Schema validator (additionalProperties: false, strict int vs bool)."""
    if args is None:
        args = {}
    if not isinstance(args, dict):
        raise ReaderError("INVALID_ARGUMENT")

    props: dict[str, dict[str, Any]] = schema.get("properties", {})
    required: list[str] = schema.get("required", [])

    if schema.get("additionalProperties") is False:
        unknown = sorted(set(args) - set(props))
        if unknown:
            raise ReaderError(
                "INVALID_ARGUMENT",
                field=unknown[0],
                detail=f"Unknown parameter '{unknown[0]}'.",
                hint=f"Allowed parameters: {', '.join(sorted(props)) or 'none'}.",
            )

    for req in required:
        if req not in args:
            raise ReaderError(
                "INVALID_ARGUMENT",
                field=req,
                detail=f"Missing required parameter '{req}'.",
                hint=props.get(req, {}).get("description"),
            )

    validated: dict[str, Any] = {}
    for key, prop in props.items():
        if key not in args:
            if "default" in prop:
                validated[key] = prop["default"]
            continue
        val = args[key]
        ptype = prop.get("type")
        if ptype == "string":
            if not isinstance(val, str):
                raise ReaderError(
                    "INVALID_ARGUMENT",
                    field=key,
                    detail=f"Expected string for '{key}'.",
                    hint=prop.get("description"),
                )
            if "minLength" in prop and len(val) < prop["minLength"]:
                raise ReaderError(
                    "INVALID_ARGUMENT",
                    field=key,
                    detail=f"'{key}' must be at least {prop['minLength']} characters.",
                    hint=prop.get("description"),
                )
            if "maxLength" in prop and len(val) > prop["maxLength"]:
                raise ReaderError(
                    "INVALID_ARGUMENT",
                    field=key,
                    detail=f"'{key}' exceeds max length {prop['maxLength']}.",
                )
            if "pattern" in prop and re.search(prop["pattern"], val) is None:
                raise ReaderError(
                    "INVALID_ARGUMENT",
                    field=key,
                    detail=f"'{key}' does not match required format.",
                    hint=prop.get("description"),
                )
            if "enum" in prop and val not in prop["enum"]:
                raise ReaderError(
                    "INVALID_ARGUMENT",
                    field=key,
                    detail=f"Invalid value '{val}' for '{key}'.",
                    hint=f"Must be one of: {', '.join(prop['enum'])}.",
                )
        elif ptype == "integer":
            if type(val) is not int:
                raise ReaderError(
                    "INVALID_ARGUMENT",
                    field=key,
                    detail=f"Expected integer for '{key}'.",
                )
            if "minimum" in prop and val < prop["minimum"]:
                raise ReaderError(
                    "INVALID_ARGUMENT",
                    field=key,
                    detail=f"'{key}' must be >= {prop['minimum']}.",
                )
            if "maximum" in prop and val > prop["maximum"]:
                raise ReaderError(
                    "INVALID_ARGUMENT",
                    field=key,
                    detail=f"'{key}' must be <= {prop['maximum']}.",
                )
        elif ptype == "boolean":
            if type(val) is not bool:
                raise ReaderError(
                    "INVALID_ARGUMENT",
                    field=key,
                    detail=f"Expected boolean for '{key}'.",
                )
        else:
            raise ReaderError("INVALID_ARGUMENT", field=key)
        validated[key] = val
    return validated


class StdioMCPServer:
    """Fast, concurrent, stdlib-only MCP server speaking JSON-RPC 2.0 over stdio."""

    def __init__(
        self,
        name: str = "local-slack-mcp",
        version: str = "0.3.0",
        instructions: str = "",
        max_workers: int = 8,
    ) -> None:
        self.name = name
        self.version = version
        self.instructions = instructions
        self._tools: dict[str, ToolSpec] = {}
        self._max_workers = max_workers
        self._write_lock = threading.Lock()
        self._inflight_lock = threading.Lock()
        self._inflight: dict[Any, threading.Event] = {}

    def register_tool(
        self,
        name: str,
        description: str,
        parameters: dict[str, Any],
        handler: Callable[..., Any],
    ) -> None:
        schema = dict(parameters)
        schema.setdefault("type", "object")
        schema.setdefault("properties", {})
        schema["additionalProperties"] = False
        self._tools[name] = ToolSpec(
            name=name,
            description=description,
            parameters=schema,
            handler=handler,
        )

    def list_tools(self) -> list[ToolSpec]:
        return list(self._tools.values())

    def _tools_wire_list(self) -> list[dict[str, Any]]:
        return [
            {
                "name": t.name,
                "description": t.description,
                "inputSchema": t.parameters,
                "annotations": t.annotations,
            }
            for t in self._tools.values()
        ]

    def call_tool_sync(
        self,
        name: str,
        arguments: dict[str, Any] | None = None,
        cancellation: threading.Event | None = None,
    ) -> dict[str, Any]:
        spec = self._tools.get(name)
        if spec is None:
            return {
                "content": [
                    {"type": "text", "text": compact({"error": "UNKNOWN_TOOL"})}
                ],
                "isError": True,
            }
        cancel_ev = cancellation or threading.Event()
        token = CANCELLATION.set(cancel_ev)
        try:
            if cancel_ev.is_set():
                raise ReaderError("CANCELLED")
            validated = validate_tool_args(spec.parameters, arguments)
            value = spec.handler(**validated)
            if isinstance(value, str):
                text = value
                max_wire = 200 * 1024
                if (
                    len(json.dumps(text, ensure_ascii=False).encode("utf-8")) + 192
                    > max_wire
                ):
                    # Trim compact transcript cleanly to stay safely within the 200 KiB MCP envelope
                    suffix = "\n[truncated to 200 KiB wire budget]"
                    lo, hi = 0, len(text)
                    while lo < hi:
                        mid = (lo + hi + 1) // 2
                        if (
                            len(
                                json.dumps(
                                    text[:mid] + suffix, ensure_ascii=False
                                ).encode("utf-8")
                            )
                            + 192
                            <= max_wire
                        ):
                            lo = mid
                        else:
                            hi = mid - 1
                    text = text[:lo] + suffix
            else:
                if wire_size(value) > 200 * 1024:
                    raise ReaderError("RESPONSE_TOO_LARGE")
                text = compact(value)
            return {
                "content": [{"type": "text", "text": text}],
                "isError": False,
            }
        except ReaderError as error:
            err_payload: dict[str, Any] = {"error": error.code}
            if error.retry_after is not None:
                err_payload["retry_after"] = error.retry_after
            if getattr(error, "field", None):
                err_payload["field"] = error.field
            if getattr(error, "detail", None):
                err_payload["detail"] = error.detail
            if getattr(error, "hint", None):
                err_payload["hint"] = error.hint
            return {
                "content": [{"type": "text", "text": compact(err_payload)}],
                "isError": True,
            }
        except Exception:
            return {
                "content": [{"type": "text", "text": '{"error":"INTERNAL_ERROR"}'}],
                "isError": True,
            }
        finally:
            cancel_ev.set()
            CANCELLATION.reset(token)

    def _send(self, out_stream: Any, payload: dict[str, Any]) -> None:
        line = compact(payload) + "\n"
        with self._write_lock:
            out_stream.write(line)
            out_stream.flush()

    def _handle_request(
        self, msg: dict[str, Any], out_stream: Any, get_pool: Callable[[], Any]
    ) -> None:
        method = msg.get("method")
        msg_id = msg.get("id")
        params = msg.get("params") or {}

        # Notifications (no id)
        if msg_id is None:
            if method == "notifications/cancelled":
                req_id = params.get("requestId")
                with self._inflight_lock:
                    ev = self._inflight.get(req_id)
                    if ev is not None:
                        ev.set()
            return

        if method == "initialize":
            req_ver = params.get("protocolVersion")
            ver = (
                req_ver
                if isinstance(req_ver, str) and req_ver in SUPPORTED_PROTOCOLS
                else SUPPORTED_PROTOCOLS[0]
            )
            result: dict[str, Any] = {
                "protocolVersion": ver,
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": self.name, "version": self.version},
            }
            if self.instructions:
                result["instructions"] = self.instructions
            self._send(out_stream, {"jsonrpc": "2.0", "id": msg_id, "result": result})
            return

        if method == "ping":
            self._send(out_stream, {"jsonrpc": "2.0", "id": msg_id, "result": {}})
            return

        if method == "tools/list":
            self._send(
                out_stream,
                {
                    "jsonrpc": "2.0",
                    "id": msg_id,
                    "result": {"tools": self._tools_wire_list()},
                },
            )
            return

        if method == "tools/call":
            if not isinstance(params, dict) or not isinstance(params.get("name"), str):
                self._send(
                    out_stream,
                    {
                        "jsonrpc": "2.0",
                        "id": msg_id,
                        "error": {"code": -32602, "message": "Invalid params"},
                    },
                )
                return
            cancel_ev = threading.Event()
            with self._inflight_lock:
                self._inflight[msg_id] = cancel_ev

            def _run_tool() -> None:
                try:
                    res = self.call_tool_sync(
                        params["name"], params.get("arguments"), cancel_ev
                    )
                    self._send(
                        out_stream, {"jsonrpc": "2.0", "id": msg_id, "result": res}
                    )
                finally:
                    with self._inflight_lock:
                        self._inflight.pop(msg_id, None)

            get_pool().submit(_run_tool)
            return

        self._send(
            out_stream,
            {
                "jsonrpc": "2.0",
                "id": msg_id,
                "error": {"code": -32601, "message": f"Method not found: {method}"},
            },
        )

    def run(
        self,
        transport: str = "stdio",
        in_stream: Any = None,
        out_stream: Any = None,
    ) -> None:
        if transport != "stdio":
            raise ReaderError("INVALID_ARGUMENT")
        inp = in_stream if in_stream is not None else sys.stdin
        out = out_stream if out_stream is not None else sys.stdout
        pool: Any = None

        def _get_pool():
            nonlocal pool
            if pool is None:
                from concurrent.futures import ThreadPoolExecutor

                pool = ThreadPoolExecutor(
                    max_workers=self._max_workers, thread_name_prefix="slack-mcp"
                )
            return pool

        try:
            for raw_line in inp:
                line = raw_line.strip()
                if not line:
                    continue
                try:
                    msg = json.loads(line)
                except ValueError:
                    self._send(
                        out,
                        {
                            "jsonrpc": "2.0",
                            "id": None,
                            "error": {"code": -32700, "message": "Parse error"},
                        },
                    )
                    continue
                if isinstance(msg, dict):
                    self._handle_request(msg, out, _get_pool)
            with self._inflight_lock:
                for ev in self._inflight.values():
                    ev.set()
        finally:
            if pool is not None:
                pool.shutdown(wait=True)
