# SPDX-FileCopyrightText: 2026 Scenario Inc.
# SPDX-License-Identifier: GPL-3.0-or-later
import json
import logging
import os

import pytest

from blender_master.core.api.errors import ScenarioError
from blender_master.core.jobs.coordinator import QuoteError
from blender_master.core.jobs.store import StoreError
from blender_master.mcp import protocol

INFO = {"name": "scenario-blender", "version": "0.4.0"}


def _raise(err):
    raise err


def registry():
    reg = protocol.Registry()
    reg.add(
        protocol.ToolSpec(
            "echo",
            "Echo arguments",
            {"type": "object", "properties": {"text": {"type": "string"}}, "required": ["text"]},
            lambda args: {"echo": args["text"]},
        )
    )
    reg.add(
        protocol.ToolSpec(
            "boom",
            "Always fails",
            {"type": "object", "properties": {}},
            lambda args: _raise(RuntimeError("kaput")),
        )
    )
    reg.add(
        protocol.ToolSpec(
            "shot",
            "Image",
            {"type": "object", "properties": {}},
            lambda args: {"_image": "aGk=", "mimeType": "image/png"},
        )
    )
    return reg


def test_initialize_echoes_supported_version_and_lists_tools_capability():
    resp = protocol.handle_message(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2025-03-26",
                "capabilities": {},
                "clientInfo": {"name": "t", "version": "1"},
            },
        },
        registry(),
        INFO,
    )
    assert resp["id"] == 1 and resp["result"]["protocolVersion"] == "2025-03-26"
    assert resp["result"]["serverInfo"] == INFO and "tools" in resp["result"]["capabilities"]
    newer = protocol.handle_message(
        {
            "jsonrpc": "2.0",
            "id": 2,
            "method": "initialize",
            "params": {"protocolVersion": "2099-01-01"},
        },
        registry(),
        INFO,
    )
    assert newer["result"]["protocolVersion"] == protocol.PROTOCOL_VERSIONS[0]


def test_notifications_return_none_and_ping_returns_empty_result():
    assert (
        protocol.handle_message(
            {"jsonrpc": "2.0", "method": "notifications/initialized"}, registry(), INFO
        )
        is None
    )
    assert (
        protocol.handle_message({"jsonrpc": "2.0", "id": 3, "method": "ping"}, registry(), INFO)[
            "result"
        ]
        == {}
    )


def test_tools_list_and_call_text_result():
    reg = registry()
    listed = protocol.handle_message(
        {"jsonrpc": "2.0", "id": 4, "method": "tools/list"}, reg, INFO
    )["result"]["tools"]
    assert [t["name"] for t in listed] == ["echo", "boom", "shot"] and listed[0]["inputSchema"][
        "required"
    ] == ["text"]
    called = protocol.handle_message(
        {
            "jsonrpc": "2.0",
            "id": 5,
            "method": "tools/call",
            "params": {"name": "echo", "arguments": {"text": "hi"}},
        },
        reg,
        INFO,
    )
    content = called["result"]["content"]
    assert content[0]["type"] == "text" and json.loads(content[0]["text"]) == {"echo": "hi"}
    assert called["result"].get("isError") is not True


def test_tool_errors_and_unknown_tools():
    reg = registry()
    failed = protocol.handle_message(
        {
            "jsonrpc": "2.0",
            "id": 6,
            "method": "tools/call",
            "params": {"name": "boom", "arguments": {}},
        },
        reg,
        INFO,
    )
    assert failed["result"]["isError"] is True
    assert failed["result"]["content"][0]["text"] == (
        "RuntimeError: boom failed unexpectedly; see the Blender console"
    )
    unknown = protocol.handle_message(
        {"jsonrpc": "2.0", "id": 7, "method": "tools/call", "params": {"name": "nope"}}, reg, INFO
    )
    assert unknown["error"]["code"] == -32602
    missing = protocol.handle_message({"jsonrpc": "2.0", "id": 8, "method": "no/such"}, reg, INFO)
    assert missing["error"]["code"] == -32601
    bad = protocol.handle_message({"id": 9}, reg, INFO)
    assert bad["error"]["code"] == -32600


def test_missing_required_arguments_are_refused_before_the_handler_runs():
    reg, calls = protocol.Registry(), []
    reg.add(
        protocol.ToolSpec(
            "status",
            "Requires two arguments",
            {
                "type": "object",
                "properties": {
                    "context_id": {"type": "string"},
                    "reference_id": {"type": "string"},
                },
                "required": ["context_id", "reference_id"],
            },
            calls.append,
        )
    )

    def executor(handler, arguments):
        calls.append(("executor", arguments))
        return handler(arguments)

    for arguments, text in (
        (None, "Missing required arguments: context_id, reference_id"),
        ({"reference_id": "handle"}, "Missing required argument: context_id"),
        ({"context_id": "context"}, "Missing required argument: reference_id"),
        (["context", "handle"], "Tool arguments must be a JSON object"),
    ):
        response = protocol.handle_message(
            {
                "jsonrpc": "2.0",
                "id": 13,
                "method": "tools/call",
                "params": {"name": "status", "arguments": arguments},
            },
            reg,
            INFO,
            executor=executor,
        )
        assert response["result"]["isError"] is True
        assert response["result"]["content"][0]["text"] == f"ValueError: {text}"
    assert calls == []
    complete = {"context_id": "context", "reference_id": "handle"}
    protocol.handle_message(
        {
            "jsonrpc": "2.0",
            "id": 14,
            "method": "tools/call",
            "params": {"name": "status", "arguments": complete},
        },
        reg,
        INFO,
    )
    assert calls == [complete]


def test_null_arguments_are_omitted_arguments():
    """Strict function calling sends every declared property, with null for the options left out."""
    reg, calls = protocol.Registry(), []
    reg.add(
        protocol.ToolSpec(
            "wait",
            "One required and two optional arguments",
            {
                "type": "object",
                "properties": {
                    "job_id": {"type": "string"},
                    "timeout": {"type": "number"},
                    "waypoints": {"type": "array"},
                },
                "required": ["job_id"],
            },
            calls.append,
        )
    )

    def call(arguments):
        return protocol.handle_message(
            {
                "jsonrpc": "2.0",
                "id": 15,
                "method": "tools/call",
                "params": {"name": "wait", "arguments": arguments},
            },
            reg,
            INFO,
        )

    reply = call({"job_id": "job_example", "timeout": None, "waypoints": [{"hold": None}]})
    assert "isError" not in reply["result"]
    # Only top-level nulls are dropped; values inside an argument reach the tool unchanged.
    assert calls == [{"job_id": "job_example", "waypoints": [{"hold": None}]}]
    reply = call({"job_id": None, "timeout": 30})
    assert reply["result"]["isError"] is True
    assert reply["result"]["content"][0]["text"] == "ValueError: Missing required argument: job_id"
    assert len(calls) == 1


def test_image_results_and_executor_hook():
    reg = registry()
    shot = protocol.handle_message(
        {
            "jsonrpc": "2.0",
            "id": 10,
            "method": "tools/call",
            "params": {"name": "shot", "arguments": {}},
        },
        reg,
        INFO,
    )
    assert shot["result"]["content"][0] == {
        "type": "image",
        "data": "aGk=",
        "mimeType": "image/png",
    }
    seen = []

    def executor(handler, arguments):
        seen.append(arguments)
        return handler(arguments)

    protocol.handle_message(
        {
            "jsonrpc": "2.0",
            "id": 11,
            "method": "tools/call",
            "params": {"name": "echo", "arguments": {"text": "x"}},
        },
        reg,
        INFO,
        executor=executor,
    )
    assert seen == [{"text": "x"}]


def test_timeout_error_from_executor():
    def executor(handler, arguments):
        raise protocol.ToolTimeout("main thread busy")

    resp = protocol.handle_message(
        {
            "jsonrpc": "2.0",
            "id": 12,
            "method": "tools/call",
            "params": {"name": "echo", "arguments": {"text": "x"}},
        },
        registry(),
        INFO,
        executor=executor,
    )
    assert resp["error"]["code"] == -32000 and "busy" in resp["error"]["message"]


def test_parse_body_errors():
    message, err = protocol.parse_body(b"{not json")
    assert message is None and err["error"]["code"] == -32700
    assert protocol.parse_body(b'{"jsonrpc":"2.0","id":1,"method":"ping"}')[0]["method"] == "ping"


def test_a_deeply_nested_body_is_a_parse_error():
    message, err = protocol.parse_body(b"[" * 100_000 + b"]" * 100_000)
    assert message is None and err["error"]["code"] == protocol.PARSE_ERROR


@pytest.mark.parametrize("method", ["initialize", "ping", "tools/call"])
@pytest.mark.parametrize("params", [["echo"], "echo", 3, 1.5, True, [], "", 0, 0.0, False])
def test_parameters_that_are_not_an_object_are_invalid(method, params):
    reply = protocol.handle_message(
        {"jsonrpc": "2.0", "id": 4, "method": method, "params": params}, registry(), INFO
    )
    assert reply["id"] == 4 and reply["error"]["code"] == protocol.INVALID_PARAMS


def test_null_parameters_are_omitted_parameters():
    reply = protocol.handle_message(
        {"jsonrpc": "2.0", "id": 4, "method": "ping", "params": None}, registry(), INFO
    )
    assert reply == {"jsonrpc": "2.0", "id": 4, "result": {}}


@pytest.mark.parametrize("name", [["echo"], {"echo": 1}, 3])
def test_a_tool_name_that_is_not_a_string_names_no_tool(name):
    reply = protocol.handle_message(
        {"jsonrpc": "2.0", "id": 5, "method": "tools/call", "params": {"name": name}},
        registry(),
        INFO,
    )
    assert reply["error"]["code"] == protocol.INVALID_PARAMS


PRIVATE_PATH = "/fixture-home/blender-profile/extensions/user_default/scenario/private.png"
INSTALLED_DIR = os.path.dirname(os.path.dirname(protocol.__file__))
UNEXPECTED = "fail failed unexpectedly; see the Blender console"

# Compiled into a module inside the extension package, as installed tool modules and the code
# they call are; the test module itself stands for bpy, the OS and libraries.
EXTENSION_SOURCE = """
def refuse(args):
    raise PermissionError("Python execution is disabled in Scenario preferences")

def reject(args):
    raise ValueError(
        "lane must be one of "
        "('image', 'video')"
    )

def unavailable(args):
    raise RuntimeError("The model catalog is still loading; call again in a few seconds")

def interrupted(args):
    error = RuntimeError("Tool execution was interrupted")
    raise error

def wrapped(args):
    try:
        open(args["path"])
    except OSError:
        raise RuntimeError("Could not read the capture; inspect it again") from None

def open_file(args):
    open(args["path"])

def parse(args):
    return int(args["path"])

def lookup(args):
    return {}[args["path"]]

def reraise(args):
    try:
        open(args["path"])
    except OSError:
        raise

def reraise_named(args):
    try:
        open(args["path"])
    except OSError as error:
        raise error

def name_file(args):
    raise PermissionError(13, "Permission denied", args["path"])
"""
EXTENSION = {"__name__": protocol.__name__.rsplit(".", 1)[0] + ".fixture_handlers"}
exec(compile(EXTENSION_SOURCE, "<extension-fixture>", "exec"), EXTENSION)


class LibraryValueError(ValueError):
    """A dependency's ValueError subclass, whose message the extension did not write."""


def _call(handler, *, executor=None):
    reg = protocol.Registry()
    reg.add(protocol.ToolSpec("fail", "Fails", {"type": "object"}, handler))
    response = protocol.handle_message(
        {
            "jsonrpc": "2.0",
            "id": 20,
            "method": "tools/call",
            "params": {"name": "fail", "arguments": {"path": PRIVATE_PATH}},
        },
        reg,
        INFO,
        executor=executor,
    )
    assert response["result"]["isError"] is True
    [content] = response["result"]["content"]
    assert content["type"] == "text"
    text = content["text"]
    assert "Traceback" not in text and 'File "' not in text and "\n" not in text
    assert INSTALLED_DIR not in text and PRIVATE_PATH not in text
    return text


def _logged(caplog, level):
    [record] = [r for r in caplog.records if r.name == "blender_master.mcp"]
    assert record.levelno == level and record.exc_info is not None
    assert "Traceback" in caplog.text
    return record


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("refuse", "PermissionError: Python execution is disabled in Scenario preferences"),
        ("reject", "ValueError: lane must be one of ('image', 'video')"),
        (
            "unavailable",
            "RuntimeError: The model catalog is still loading; call again in a few seconds",
        ),
        ("interrupted", "RuntimeError: Tool execution was interrupted"),
        ("wrapped", "RuntimeError: Could not read the capture; inspect it again"),
    ],
)
def test_messages_raised_by_extension_code_are_returned_without_traceback(name, expected, caplog):
    caplog.set_level(logging.DEBUG, logger="blender_master.mcp")
    assert _call(EXTENSION[name]) == expected
    _logged(caplog, logging.DEBUG)


@pytest.mark.parametrize(
    "error",
    [
        ScenarioError(0, "The estimate context changed; estimate again"),
        QuoteError("The quote no longer matches the request"),
        StoreError("Could not initialize job storage"),
    ],
    ids=lambda error: type(error).__name__,
)
def test_extension_error_classes_keep_their_message_wherever_raised(error, caplog):
    caplog.set_level(logging.DEBUG, logger="blender_master.mcp")
    assert _call(lambda args: _raise(error)) == f"{type(error).__name__}: {error}"
    assert _logged(caplog, logging.DEBUG).exc_info[1] is error


def test_a_failure_without_an_http_status_reaches_the_client_as_written():
    refusal = ScenarioError(0, "The estimate context changed; estimate again")
    assert _call(lambda args: _raise(refusal)) == (
        "ScenarioError: The estimate context changed; estimate again"
    )
    denied = ScenarioError(403, "Access denied")
    assert _call(lambda args: _raise(denied)) == "ScenarioError: 403 Access denied"


@pytest.mark.parametrize(
    ("name", "kind"),
    [
        ("open_file", "FileNotFoundError"),
        ("parse", "ValueError"),
        ("lookup", "KeyError"),
        ("reraise", "FileNotFoundError"),
        ("reraise_named", "FileNotFoundError"),
        ("name_file", "PermissionError"),
    ],
)
def test_failures_from_calls_in_extension_code_return_fixed_text(name, kind, caplog):
    caplog.set_level(logging.DEBUG, logger="blender_master.mcp")
    assert _call(EXTENSION[name]) == f"{kind}: {UNEXPECTED}"
    _logged(caplog, logging.ERROR)
    assert PRIVATE_PATH in caplog.text


@pytest.mark.parametrize(
    "error",
    [
        FileNotFoundError(2, "No such file or directory", PRIVATE_PATH),
        OSError(f"cannot write {PRIVATE_PATH}"),
        RuntimeError(f"Error: Cannot read '{PRIVATE_PATH}'"),
        ValueError(f"invalid literal {PRIVATE_PATH!r}"),
        LibraryValueError(f"invalid response field at {PRIVATE_PATH}"),
        TypeError(f"unsupported value {PRIVATE_PATH}"),
    ],
    ids=lambda error: type(error).__name__,
)
def test_failures_raised_outside_the_extension_return_fixed_text(error, caplog):
    caplog.set_level(logging.DEBUG, logger="blender_master.mcp")
    assert _call(lambda args: _raise(error)) == f"{type(error).__name__}: {UNEXPECTED}"
    assert _logged(caplog, logging.ERROR).exc_info[1] is error
    assert PRIVATE_PATH in caplog.text


def test_executor_and_deferred_failures_use_the_same_rule():
    def executor(handler, arguments):
        return handler(arguments)

    assert _call(EXTENSION["open_file"], executor=executor) == f"FileNotFoundError: {UNEXPECTED}"
    assert _call(EXTENSION["refuse"], executor=executor).startswith("PermissionError: Python")

    def deferred(finish):
        return lambda args: protocol.DeferredTool(run=lambda: {"path": PRIVATE_PATH}, finish=finish)

    assert _call(deferred(EXTENSION["lookup"])) == f"KeyError: {UNEXPECTED}"
    assert _call(deferred(EXTENSION["reject"])).startswith("ValueError: lane must be")


class Observer:
    """Records what handle_message reports; never sees arguments or results."""

    def __init__(self):
        self.seen = []

    def client_connected(self, client_info):
        self.seen.append(("client", client_info))

    def tool_called(self, name, outcome, duration_ms):
        self.seen.append(("tool", name, outcome, duration_ms))


def _observed(name, arguments=None, *, reg=None, observer=None, executor=None):
    observer = observer or Observer()
    response = protocol.handle_message(
        {
            "jsonrpc": "2.0",
            "id": 30,
            "method": "tools/call",
            "params": {"name": name, "arguments": arguments},
        },
        reg or registry(),
        INFO,
        executor=executor,
        observer=observer,
    )
    return response, getattr(observer, "seen", None)


def test_observer_sees_each_registered_tool_call_outcome_and_duration(monkeypatch):
    ticks = iter([10.0, 10.25, 20.0, 20.004, 30.0, 30.0])
    monkeypatch.setattr(protocol, "time", type("Clock", (), {"monotonic": lambda: next(ticks)}))
    response, seen = _observed("echo", {"text": "secret prompt"})
    assert response["result"].get("isError") is not True
    assert seen == [("tool", "echo", "ok", 250)]
    response, seen = _observed("boom")
    assert response["result"]["isError"] is True
    assert seen == [("tool", "boom", "error", 4)]
    response, seen = _observed("echo", {})  # a missing argument fails before the handler
    assert response["result"]["isError"] is True and seen == [("tool", "echo", "error", 0)]


def test_observer_sees_timeouts_and_deferred_tools_but_not_unknown_tools():
    def busy(handler, arguments):
        raise protocol.ToolTimeout("main thread busy")

    response, seen = _observed("echo", {"text": "hi"}, executor=busy)
    assert response["error"]["code"] == protocol.TOOL_TIMEOUT
    assert [entry[:3] for entry in seen] == [("tool", "echo", "timeout")]
    reg = registry()
    reg.add(
        protocol.ToolSpec(
            "later",
            "Deferred",
            {"type": "object"},
            lambda args: protocol.DeferredTool(run=lambda: 2, finish=lambda value: value * 2),
        )
    )
    response, seen = _observed("later", reg=reg)
    assert json.loads(response["result"]["content"][0]["text"]) == 4
    assert [entry[:3] for entry in seen] == [("tool", "later", "ok")]
    assert isinstance(seen[0][3], int) and seen[0][3] >= 0
    response, seen = _observed("nope")
    assert response["error"]["code"] == protocol.INVALID_PARAMS and seen == []


def test_observer_sees_the_initialize_client_info_only():
    observer = Observer()
    info = {"name": "claude-code", "version": "2.1.0"}
    for method, params in (
        ("initialize", {"protocolVersion": "2025-06-18", "clientInfo": info}),
        ("initialize", {}),
        ("tools/list", {}),
        ("ping", {}),
    ):
        protocol.handle_message(
            {"jsonrpc": "2.0", "id": 31, "method": method, "params": params},
            registry(),
            INFO,
            observer=observer,
        )
    assert observer.seen == [("client", info), ("client", None)]


def test_a_failing_observer_never_changes_the_response():
    class Broken:
        def client_connected(self, client_info):
            raise RuntimeError("observer")

        def tool_called(self, name, outcome, duration_ms):
            raise RuntimeError("observer")

    plain = protocol.handle_message(
        {
            "jsonrpc": "2.0",
            "id": 32,
            "method": "tools/call",
            "params": {"name": "echo", "arguments": {"text": "hi"}},
        },
        registry(),
        INFO,
    )
    response, _ = _observed("echo", {"text": "hi"}, observer=Broken())
    assert response == {**plain, "id": 30}
    started = protocol.handle_message(
        {
            "jsonrpc": "2.0",
            "id": 33,
            "method": "initialize",
            "params": {"clientInfo": {"name": "x"}},
        },
        registry(),
        INFO,
        observer=Broken(),
    )
    assert started["result"]["serverInfo"] == INFO


def test_server_passes_its_observer_to_every_message():
    from blender_master.mcp.server import McpServer

    observer = Observer()
    reg = protocol.Registry()
    reg.add(protocol.ToolSpec("lookup", "Off-thread", {"type": "object"}, dict, offthread=True))
    server = McpServer("127.0.0.1", 0, reg, INFO, timeout=5, observer=observer)
    server.handle(
        {
            "jsonrpc": "2.0",
            "id": 34,
            "method": "initialize",
            "params": {"clientInfo": {"name": "c"}},
        }
    )
    response = server.handle(
        {
            "jsonrpc": "2.0",
            "id": 35,
            "method": "tools/call",
            "params": {"name": "lookup", "arguments": {}},
        }
    )
    assert response["result"].get("isError") is not True
    assert observer.seen[0] == ("client", {"name": "c"})
    assert observer.seen[1][:3] == ("tool", "lookup", "ok")
