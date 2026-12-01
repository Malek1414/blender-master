# SPDX-FileCopyrightText: 2026 Scenario Inc.
# SPDX-License-Identifier: GPL-3.0-or-later
"""JSON-RPC 2.0 + MCP method handling. No bpy, no sockets: pure functions over dicts."""

import dis
import json
import logging
import time
from dataclasses import dataclass, field

log = logging.getLogger("blender_master.mcp")
# "scenario" in tests, "bl_ext.<repository>.scenario" when installed.
_EXTENSION_PACKAGE = __name__.rsplit(".", 2)[0]
_RAISE_VARARGS = dis.opmap["RAISE_VARARGS"]

PROTOCOL_VERSIONS = ("2025-06-18", "2025-03-26", "2024-11-05")
PARSE_ERROR, INVALID_REQUEST, METHOD_NOT_FOUND, INVALID_PARAMS, INTERNAL_ERROR, TOOL_TIMEOUT = (
    -32700,
    -32600,
    -32601,
    -32602,
    -32603,
    -32000,
)
INSTRUCTIONS = (
    "Blender is open on the user's machine. Start with scene_summary, prefer the specific tools over execute_python, "
    "quote the CU cost (estimate_cost) before generating, and place results where the user is working. "
    "Use list_assets or search_assets for scoped library metadata and reusable asset IDs; these do not download or apply assets. "
    "Use estimate_workflow then run_workflow for an explicitly approved workflow in this local scope. "
    "To add library assets to or remove them from collections, change their tags or create a collection, "
    "call prepare_asset_organization, show the review and call apply_asset_organization only after explicit approval; "
    "never repeat an unconfirmed change. "
    "Decide waiting workflow steps (workflow_job_steps, decide_workflow_step) only with the user's explicit choice. "
    "For other platform-wide work (collection rename or deletion, training, workflow authoring, usage) "
    "use the mcp.scenario.com server when it is connected."
)


class ToolTimeout(Exception):
    pass


@dataclass
class DeferredTool:
    """Main-thread preparation, HTTP-thread work, then main-thread delivery.

    `finish` may return another DeferredTool to continue on the HTTP thread.
    """

    run: object
    finish: object


@dataclass
class ToolSpec:
    name: str
    description: str
    input_schema: dict
    handler: object
    annotations: dict = field(default_factory=dict)
    offthread: bool = False  # True: safe to run on the HTTP thread (network only, no bpy)


class Registry:
    def __init__(self):
        self._tools = {}

    def add(self, spec):
        self._tools[spec.name] = spec
        return spec

    def get(self, name):
        return self._tools.get(name)

    def names(self):
        return list(self._tools)

    def list_payload(self):
        out = []
        for spec in self._tools.values():
            item = {
                "name": spec.name,
                "description": spec.description,
                "inputSchema": spec.input_schema,
            }
            if spec.annotations:
                item["annotations"] = spec.annotations
            out.append(item)
        return out


def _error(msg_id, code, message, data=None):
    err = {"code": code, "message": message}
    if data is not None:
        err["data"] = data
    return {"jsonrpc": "2.0", "id": msg_id, "error": err}


def _result(msg_id, result):
    return {"jsonrpc": "2.0", "id": msg_id, "result": result}


def _in_extension(module):
    return module == _EXTENSION_PACKAGE or module.startswith(_EXTENSION_PACKAGE + ".")


def _written_by_extension(error):
    """True when this extension wrote the failure's message, so the client may read it.

    Tool handlers and the code they call report user-facing failures with their own text: an
    error class this extension defines (ScenarioError, StoreError and the other sanitized UI and
    worker errors), or a raise statement in its own code (a validation ValueError, a refusing
    PermissionError, a "still loading" RuntimeError). A failure raised by the OS, bpy or a
    library can carry local paths, profile layout or service details. That includes one raised
    by a C function called directly from extension code: its innermost instruction is the call,
    not a raise. An OSError naming a file is never returned.
    """
    if isinstance(error, OSError) and (error.filename is not None or error.filename2 is not None):
        return False
    if _in_extension(getattr(type(error), "__module__", None) or ""):
        return True
    tb = error.__traceback__
    if tb is None:
        return False
    while tb.tb_next is not None:
        tb = tb.tb_next
    if not _in_extension(tb.tb_frame.f_globals.get("__name__") or ""):
        return False
    code = tb.tb_frame.f_code.co_code
    return 0 <= tb.tb_lasti < len(code) and code[tb.tb_lasti] == _RAISE_VARARGS


def tool_failure_text(name, error):
    """Client text for a failed tool call; the traceback stays in the local log."""
    kind = type(error).__name__
    if _written_by_extension(error):
        log.debug("MCP tool %s failed", name, exc_info=error)
        return f"{kind}: {error}"
    log.error("MCP tool %s failed unexpectedly", name, exc_info=error)
    return f"{kind}: {name} failed unexpectedly; see the Blender console"


def to_content(value):
    if isinstance(value, dict) and "_image" in value:
        return [
            {
                "type": "image",
                "data": value["_image"],
                "mimeType": value.get("mimeType", "image/png"),
            }
        ]
    if (
        isinstance(value, list)
        and value
        and all(isinstance(v, dict) and "type" in v for v in value)
    ):
        return value
    if isinstance(value, str):
        return [{"type": "text", "text": value}]
    return [{"type": "text", "text": json.dumps(value, indent=1, default=str)}]


def _check_arguments(spec, arguments):
    """Refuse a call that omits an argument its input schema requires, before any work.

    Handlers would otherwise read a missing context as a changed one, or fail
    on a missing key. Only presence is checked; handlers still validate values.
    Returns the arguments without top-level nulls: clients that fill every declared
    property, as strict function calling does, send null for an option the model
    left out, and no tool schema declares null as a value. A required argument sent
    as null counts as missing.
    """
    if not isinstance(arguments, dict):
        raise ValueError("Tool arguments must be a JSON object")
    arguments = {name: value for name, value in arguments.items() if value is not None}
    missing = [name for name in spec.input_schema.get("required", ()) if name not in arguments]
    if missing:
        plural = "s" if len(missing) > 1 else ""
        raise ValueError(f"Missing required argument{plural}: {', '.join(missing)}")
    return arguments


def _elapsed_ms(started):
    return max(0, round((time.monotonic() - started) * 1000))


def _observe(observer, event, *args):
    """Report to the optional observer; its failure never changes the response."""
    if observer is None:
        return
    try:
        getattr(observer, event)(*args)
    except Exception:
        log.debug("MCP observer failed", exc_info=True)


def handle_message(message, registry, server_info, executor=None, observer=None):
    """Answer one JSON-RPC message; `observer` optionally sees connections and tool calls.

    The observer's `client_connected(client_info)` receives an initialize request's
    clientInfo as sent. Its `tool_called(name, outcome, duration_ms)` receives each call
    of a registered tool with outcome "ok", "error" or "timeout", never its arguments or
    result. Calls naming an unknown tool are not reported.
    """
    if not isinstance(message, dict) or "method" not in message:
        return _error(
            message.get("id") if isinstance(message, dict) else None,
            INVALID_REQUEST,
            "Invalid JSON-RPC request",
        )
    method, msg_id, params = message["method"], message.get("id"), message.get("params")
    if msg_id is None:  # notification
        return None
    if params is None:  # Omitted, or null from a lenient client.
        params = {}
    if not isinstance(params, dict):
        return _error(msg_id, INVALID_PARAMS, "Invalid params: use a JSON object")
    if method == "initialize":
        wanted = params.get("protocolVersion")
        version = wanted if wanted in PROTOCOL_VERSIONS else PROTOCOL_VERSIONS[0]
        response = _result(
            msg_id,
            {
                "protocolVersion": version,
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": dict(server_info),
                "instructions": INSTRUCTIONS,
            },
        )
        _observe(observer, "client_connected", params.get("clientInfo"))
        return response
    if method == "ping":
        return _result(msg_id, {})
    if method == "tools/list":
        return _result(msg_id, {"tools": registry.list_payload()})
    if method == "tools/call":
        name = params.get("name")
        spec = registry.get(name) if isinstance(name, str) else None
        if spec is None:
            return _error(msg_id, INVALID_PARAMS, f"Unknown tool: {name}")
        arguments = params.get("arguments") or {}
        started = time.monotonic()
        try:
            arguments = _check_arguments(spec, arguments)
            if executor is not None and not spec.offthread:
                value = executor(spec.handler, arguments)
            else:
                value = spec.handler(arguments)
            # A finish may hand more work back, such as a quote after the model
            # description it waited for; each step returns to the main thread.
            while isinstance(value, DeferredTool):
                deferred = value
                completed = deferred.run()
                value = (
                    executor(deferred.finish, completed)
                    if executor is not None
                    else deferred.finish(completed)
                )
        except ToolTimeout as err:
            _observe(observer, "tool_called", spec.name, "timeout", _elapsed_ms(started))
            return _error(msg_id, TOOL_TIMEOUT, f"Tool timeout: {err}")
        except Exception as err:  # tool failures are results, not protocol errors
            text = tool_failure_text(spec.name, err)
            _observe(observer, "tool_called", spec.name, "error", _elapsed_ms(started))
            return _result(msg_id, {"content": [{"type": "text", "text": text}], "isError": True})
        content = to_content(value)
        _observe(observer, "tool_called", spec.name, "ok", _elapsed_ms(started))
        return _result(msg_id, {"content": content})
    return _error(msg_id, METHOD_NOT_FOUND, f"Method not found: {method}")


def parse_body(raw):
    try:
        return json.loads(raw.decode("utf-8") if isinstance(raw, (bytes, bytearray)) else raw), None
    except (ValueError, RecursionError) as err:  # Python 3.11 stops near 1000 nested levels.
        return None, _error(None, PARSE_ERROR, f"Parse error: {err}")
