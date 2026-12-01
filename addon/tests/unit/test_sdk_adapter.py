# SPDX-FileCopyrightText: 2026 Scenario Inc.
# SPDX-License-Identifier: GPL-3.0-or-later
"""Exercise the real SDK and adopted form rules without network or spending."""

import copy
import json
import os
import pickle
import socket
from decimal import Decimal

import httpx
import pytest

from blender_master import __version__
from blender_master.core.api.sdk_adapter import (
    CONNECT_TIMEOUT,
    ESTIMATE_STARTED_JOB,
    LOOP_NODE_FIELDS,
    MODEL_BULK_LIMIT,
    NON_LOOP_NODE_TYPES,
    READ_RETRIES,
    AdapterError,
    AdapterStatusError,
    AdapterUnavailable,
    Credentials,
    EstimateStartedJob,
    SDKAdapter,
    model_identifiers,
    workflow_loop_steps,
)
from blender_master.core.ui.costs import workflow_quote_notice

URL = "https://service.example.invalid/v1"
MODEL = {
    "id": "fixture-model",
    "type": "custom",
    "inputs": [
        {"name": "prompt", "type": "string", "required": True},
        {"name": "strength", "type": "number", "min": 0.1, "max": 1.0, "default": 0.5},
        {"name": "enabled", "type": "boolean", "default": False},
        {"name": "references", "type": "file_array"},
    ],
}
QUOTE = b'{"creativeUnitsCost":0.10000000000000001,"costDetails":{"model":0.10000000000000001}}'


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    def deny(*args, **kwargs):
        pytest.fail("Adapter contracts must not access the network")

    monkeypatch.setattr(socket.socket, "connect", deny)
    monkeypatch.setattr(socket.socket, "connect_ex", deny)
    monkeypatch.setattr(socket, "create_connection", deny)


@pytest.fixture
def adapter():
    clients = []

    def create(handler=None, **options):
        settings = {
            "credentials": Credentials("selected-key", "selected-secret"),
            "base_url": URL,
            "online": lambda: True,
            "transport": httpx.MockTransport(
                handler or (lambda r: httpx.Response(200, content=QUOTE))
            ),
        }
        settings.update(options)
        client = SDKAdapter(**settings)
        clients.append(client)
        return client

    yield create
    for client in clients:
        client.close()


class _TokenSource:
    """A stand-in for core.api.oauth.TokenSession: one token per bearer() call."""

    def __init__(self, *tokens):
        self.tokens = list(tokens)
        self.bearer_calls = 0

    def peek(self):
        return self.tokens[0]

    def bearer(self):
        self.bearer_calls += 1
        token = self.tokens[0]
        if isinstance(token, Exception):
            raise token
        if len(self.tokens) > 1:
            self.tokens.pop(0)
        return token


@pytest.mark.parametrize("bearer", [False, True, "source"])
def test_account_and_headers_are_isolated_without_changing_environment(
    adapter, monkeypatch, bearer
):
    ambient = {
        "SCENARIO_API_KEY": "ambient-key",
        "SCENARIO_API_SECRET": "ambient-secret",
        "SCENARIO_SDK_API_KEY": "ambient-key",
        "SCENARIO_SDK_API_SECRET": "ambient-secret",
        "SCENARIO_SDK_JWT": "ambient-jwt",
        "SCENARIO_BASE_URL": "https://wrong.example.invalid",
        "SCENARIO_CUSTOM_HEADERS": "Authorization: Bearer wrong\nauthorization: Bearer wrong-case\nHost: wrong.example.invalid\nX-Project-Id: wrong\nX-Private: ambient",
        "HTTP_PROXY": "http://wrong.example.invalid",
        "HTTPS_PROXY": "http://wrong.example.invalid",
    }
    for name, value in ambient.items():
        monkeypatch.setenv(name, value)
    requests = []

    def handler(request):
        requests.append(request)
        return httpx.Response(200, json={"job": {"id": "fixture-job"}})

    if bearer == "source":
        credentials = Credentials(token_source=_TokenSource("selected-token", "rotated-token"))
    elif bearer:
        credentials = Credentials(bearer_token="selected-token")
    else:
        credentials = Credentials("selected-key", "selected-secret")
    client = adapter(handler, credentials=credentials, project_id="selected-project")
    client.job("fixture-job")
    request = requests[0]
    assert request.url.host == "service.example.invalid"
    assert request.headers["Host"] == "service.example.invalid"
    if bearer == "source":
        assert request.headers["Authorization"] == "Bearer selected-token"
        # Read per request: a refresh between two calls reaches the second one.
        client.job("fixture-job")
        assert requests[1].headers["Authorization"] == "Bearer rotated-token"
        assert credentials.token_source.bearer_calls == 2
    else:
        assert request.headers["Authorization"] == credentials.authorization()
    assert request.headers["User-Agent"] == f"ScenarioBlender/{__version__}"
    assert len(request.headers.get_list("Authorization")) == 1
    assert "X-Private" not in request.headers and "X-Project-Id" not in request.headers
    assert dict(request.url.params) == {"projectId": "selected-project"}
    assert {name: os.environ[name] for name in ambient} == ambient
    assert "selected" not in repr(credentials)


@pytest.mark.parametrize("project", [None, "fixture-project"])
@pytest.mark.parametrize("operation", ["model", "workflow"])
def test_estimate_preserves_scope_values_exact_quote_and_input(adapter, project, operation):
    requests = []

    def handler(request):
        requests.append(request)
        return httpx.Response(200, content=QUOTE)

    client = adapter(handler, project_id=project)
    model = copy.deepcopy(MODEL)
    parameters = {"prompt": "café", "references": []}
    if operation == "model":
        estimate = client.estimate_model(model, parameters)
        method, path = "POST", "/v1/generate/custom/fixture-model"
    else:
        estimate = client.estimate_workflow(
            {"id": "fixture-workflow", "inputs": model["inputs"]}, parameters
        )
        method, path = "PUT", "/v1/workflows/fixture-workflow/run"
    request = requests[0]
    assert len(requests) == 1
    assert (request.method, request.url.path) == (method, path)
    assert dict(request.url.params) == {
        "dryRun": "true",
        **({"projectId": project} if project else {}),
    }
    assert json.loads(request.content) == {"prompt": "café", "strength": 0.5, "enabled": False}
    assert "dryRun" not in json.loads(request.content)
    assert estimate.cost == Decimal("0.10000000000000001")
    assert estimate.details["costDetails"]["model"] == estimate.cost
    assert estimate.response_json == QUOTE
    assert client.owns_estimate(estimate)
    assert not adapter(project_id=project).owns_estimate(estimate)
    estimate.payload["prompt"] = "changed"
    assert estimate.payload["prompt"] == "café"
    assert model == MODEL and parameters == {"prompt": "café", "references": []}


@pytest.mark.parametrize(
    "method,wrapper",
    [("model", "model"), ("workflow", "workflow"), ("asset", "asset"), ("job", "job")],
)
def test_reads_preserve_extended_records(adapter, method, wrapper):
    seen = []
    record = {"id": "fixture-record", "futureField": {"keep": True}, "scale": 0.5}

    def handler(request):
        seen.append(request)
        return httpx.Response(200, json={wrapper: record})

    client = adapter(handler)
    assert getattr(client, method)("fixture-record") == record
    assert seen[0].url.path == f"/v1/{wrapper}s/fixture-record"
    assert "projectId" not in seen[0].url.params
    assert "originalAssets" not in seen[0].url.params


@pytest.mark.parametrize("project", [None, "selected-project"])
def test_asset_reads_request_untransformed_originals_only_when_asked(adapter, project):
    seen = []
    record = {"id": "fixture-record", "url": "https://storage.example.invalid/a"}

    def handler(request):
        seen.append(request)
        return httpx.Response(200, json={"asset": record})

    client = adapter(handler, project_id=project)
    assert client.asset("fixture-record", original_assets=True) == record
    assert client.asset("fixture-record", original_assets=False) == record
    assert client.asset("fixture-record") == record
    scope = {} if project is None else {"projectId": project}
    assert [(r.method, r.url.path) for r in seen] == [("GET", "/v1/assets/fixture-record")] * 3
    assert [dict(r.url.params) for r in seen] == [{"originalAssets": "true", **scope}, scope, scope]


@pytest.mark.parametrize("value", [None, 1, "true"])
def test_asset_original_flag_must_be_boolean_before_network(adapter, value):
    client = adapter(lambda request: pytest.fail("Invalid options must not reach transport"))
    with pytest.raises(ValueError):
        client.asset("fixture-record", original_assets=value)


def test_retrieved_numeric_schema_can_be_used_for_an_estimate(adapter):
    def handler(request):
        return (
            httpx.Response(200, json={"model": MODEL})
            if request.method == "GET"
            else httpx.Response(200, content=QUOTE)
        )

    client = adapter(handler)
    assert (
        client.estimate_model(client.model("fixture-model"), {"prompt": "test"}).payload["strength"]
        == 0.5
    )


@pytest.mark.parametrize("resource", ["models", "workflows"])
def test_catalog_exhausts_pages_and_deduplicates_without_losing_fields(adapter, resource):
    requests = []

    def handler(request):
        requests.append(request)
        first = {"id": "first", "unknown": True}
        page = (
            {resource: [first, {"id": "second"}]}
            if len(requests) == 2
            else {resource: [first], "nextPaginationToken": "cursor+one"}
        )
        return httpx.Response(200, json=page)

    client = adapter(handler, project_id="fixture-project")
    assert getattr(client, resource)(privacy="public") == [
        {"id": "first", "unknown": True},
        {"id": "second"},
    ]
    assert len(requests) == 2
    assert all(r.url.params["projectId"] == "fixture-project" for r in requests)
    assert requests[1].url.params["paginationToken"] == "cursor+one"
    assert requests[0].url.params["privacy"] == "public"


@pytest.mark.parametrize("mode", ["loop", "limit", "bad-list", "bad-id"])
def test_catalog_never_returns_a_silent_partial_result(adapter, mode):
    calls = []

    def handler(request):
        calls.append(request)
        rows = (
            "bad" if mode == "bad-list" else [{"id": None}] if mode == "bad-id" else [{"id": "one"}]
        )
        return httpx.Response(200, json={"models": rows, "nextPaginationToken": "loop"})

    with pytest.raises(AdapterError):
        adapter(handler).models(max_pages=1 if mode == "limit" else 5)
    assert len(calls) <= 2


def test_online_permission_is_rechecked_between_pages_and_for_estimates(adapter):
    permission = [True]
    calls = []

    def handler(request):
        calls.append(request)
        permission[0] = False
        return httpx.Response(200, json={"models": [], "nextPaginationToken": "next"})

    client = adapter(handler, online=lambda: permission[0])
    with pytest.raises(AdapterError, match="Online access"):
        client.models()
    with pytest.raises(AdapterError, match="Online access"):
        client.estimate_model(MODEL, {"prompt": "test"})
    assert len(calls) == 1


@pytest.mark.parametrize(("timeout", "connect"), [(45.0, CONNECT_TIMEOUT), (2.0, 2.0)])
def test_connecting_takes_at_most_the_connect_timeout_of_every_request(adapter, timeout, connect):
    # A new connection tries each DNS address for this long: one that never accepts
    # must not cost the whole request timeout.
    seen = []

    def handler(request):
        seen.append(request.extensions["timeout"])
        if request.method == "GET":
            return httpx.Response(200, json={"model": MODEL})
        return httpx.Response(200, content=QUOTE)

    client = adapter(handler, timeout=timeout)
    client.estimate_model(MODEL, {"prompt": "test"})
    client.model("fixture-model")
    expected = {"connect": connect, "read": timeout, "write": timeout, "pool": timeout}
    assert CONNECT_TIMEOUT == 5.0
    assert seen == [expected, expected]


@pytest.mark.parametrize("failure", [307, 429, 500, "timeout"])
def test_errors_are_sanitized_redirects_blocked_and_no_retries(adapter, failure):
    calls = []

    def handler(request):
        calls.append(request)
        if failure == "timeout":
            raise httpx.ReadTimeout("selected-secret signed-url", request=request)
        return httpx.Response(
            failure,
            json={"error": "selected-secret signed-url"},
            headers={"Location": "https://elsewhere.example.invalid", "Retry-After": "0"},
        )

    with pytest.raises(AdapterError) as error:
        adapter(handler).estimate_model(MODEL, {"prompt": "test"})
    assert "selected-secret" not in str(error.value)
    assert "signed-url" not in str(error.value)
    assert len(calls) == 1
    # Only a service reply carries a status; a lost response does not.
    assert isinstance(error.value, AdapterStatusError) is (failure != "timeout")
    if failure != "timeout":
        assert error.value.status_code == failure
        generic = f"Scenario request failed (HTTP {failure})"
        assert str(error.value) == (LIMITED if failure == 429 else generic)


PRIVATE_PROJECT = "private-project-7f3a"
REJECTED = "Key or secret rejected (HTTP 401). Check the selected API key and secret."
DENIED = "Access denied (HTTP 403). Check the selected API key and secret."
DENIED_PROJECT = (
    "Access denied (HTTP 403). Check the selected API key and secret, and that the "
    "Project ID belongs to this key, or clear it to use the key's default scope."
)
LIMITED = "Too many requests (HTTP 429). Try again shortly."
SIDEBAR_CHARS = 36  # blender_master.blender.panels wraps sidebar status text at this width


@pytest.mark.parametrize(
    "status,project,expected",
    [
        (401, None, REJECTED),
        (401, PRIVATE_PROJECT, REJECTED),
        (403, None, DENIED),
        (403, PRIVATE_PROJECT, DENIED_PROJECT),
        (429, None, LIMITED),
        (429, PRIVATE_PROJECT, LIMITED),
        (404, PRIVATE_PROJECT, "Scenario request failed (HTTP 404)"),
        (500, None, "Scenario request failed (HTTP 500)"),
    ],
)
def test_status_errors_are_actionable_without_private_details(adapter, status, project, expected):
    calls = []

    def handler(request):
        calls.append(request)
        return httpx.Response(
            status,
            json={"error": "selected-secret do-not-expose", "projectId": PRIVATE_PROJECT},
            headers={"Location": "https://elsewhere.example.invalid", "Retry-After": "0"},
        )

    credentials = Credentials("selected-key", "selected-secret")
    client = adapter(handler, credentials=credentials, project_id=project)
    with pytest.raises(AdapterStatusError) as error:
        client.model_page(page_size=1)
    message = str(error.value)
    assert message == expected
    assert error.value.status_code == status
    # The status sentence fits the first wrapped sidebar line; guidance never names a
    # credential source, since saved and environment keys share these messages.
    assert len(message.split(". ", 1)[0]) + 1 <= SIDEBAR_CHARS
    assert "Preferences" not in message
    assert error.value.__cause__ is None and error.value.__suppress_context__

    private = (
        "selected-key",
        "selected-secret",
        credentials.authorization().split()[1],
        PRIVATE_PROJECT,
        "do-not-expose",
        "example.invalid",
        "/v1/models",
    )
    assert not [value for value in private if value in message]
    assert {dict(call.url.params).get("projectId") for call in calls} == {project}
    # A model page is an allow-listed read: the SDK retries only 429 and 5xx.
    assert len(calls) == (1 + READ_RETRIES if status in (429, 500) else 1)


SIGNED_IN_REJECTED = "Sign-in rejected (HTTP 401). Sign out of Scenario and sign in again."
SIGNED_IN_DENIED = (
    "Access denied (HTTP 403). Choose another team and project, or sign out of "
    "Scenario and sign in again."
)


@pytest.mark.parametrize(
    "status,project,expected",
    [
        (401, None, SIGNED_IN_REJECTED),
        (401, PRIVATE_PROJECT, SIGNED_IN_REJECTED),
        (403, None, SIGNED_IN_DENIED),
        (403, PRIVATE_PROJECT, SIGNED_IN_DENIED),
        (429, PRIVATE_PROJECT, LIMITED),
    ],
)
def test_a_browser_account_is_never_told_to_check_a_key(adapter, status, project, expected):
    client = adapter(
        lambda request: httpx.Response(status, json={"error": "do-not-expose"}),
        credentials=Credentials(token_source=_TokenSource("selected-token")),
        project_id=project,
    )
    with pytest.raises(AdapterStatusError) as error:
        client.model_page(page_size=1)
    message = str(error.value)
    assert message == expected
    assert "key" not in message.lower()
    assert len(message.split(". ", 1)[0]) + 1 <= SIDEBAR_CHARS


def test_unscoped_discovery_never_blames_the_project_override(adapter):
    client = adapter(lambda request: httpx.Response(403), project_id=PRIVATE_PROJECT)
    with pytest.raises(AdapterError) as error:
        client.teams()
    assert str(error.value) == DENIED


@pytest.mark.parametrize(
    "status,message",
    [(409, "Scenario request failed (HTTP 409)"), (403, DENIED_PROJECT), (429, LIMITED)],
)
def test_status_errors_keep_status_and_text_through_copy_and_pickle(status, message):
    # A 403's text depends on whether the request carried a project, not only the status.
    error = AdapterStatusError(status, message)
    for clone in (copy.copy(error), copy.deepcopy(error), pickle.loads(pickle.dumps(error))):
        assert type(clone) is AdapterStatusError
        assert clone.status_code == status
        assert str(clone) == message


@pytest.mark.parametrize("cost", [None, True, -1, "1.23", float("nan"), float("inf")])
def test_estimate_requires_a_valid_server_cost(adapter, cost):
    with pytest.raises(AdapterError):
        adapter(
            lambda r: httpx.Response(200, content=json.dumps({"creativeUnitsCost": cost}).encode())
        ).estimate_model(MODEL, {"prompt": "test"})


@pytest.mark.parametrize(
    "body",
    [
        {"creativeUnitsCost": 2, "job": {"jobId": "job_started", "status": "queued"}},
        {"creativeUnitsCost": 2, "jobId": "job_started"},
        {"job": {"jobId": "job_started"}},
    ],
)
@pytest.mark.parametrize("operation", ["model", "prompt"])
def test_an_estimate_that_carries_a_job_is_refused_and_names_it(adapter, body, operation):
    # A dry run must never start work; if it ever does, no Estimate is issued.
    ESTIMATE_STARTED_JOB.clear()
    client = adapter(lambda r: httpx.Response(200, json=body))
    with pytest.raises(EstimateStartedJob) as caught:
        if operation == "model":
            client.estimate_model(MODEL, {"prompt": "test"})
        else:
            client.estimate_prompt({"mode": "completion", "prompt": "test"})
    assert caught.value.job_id == "job_started"
    # Recorded where it is detected, so any caller can stop automatic pricing.
    assert ESTIMATE_STARTED_JOB.is_set()
    ESTIMATE_STARTED_JOB.clear()
    for clone in (copy.copy(caught.value), pickle.loads(pickle.dumps(caught.value))):
        assert type(clone) is EstimateStartedJob
        assert clone.job_id == "job_started"
        assert str(clone) == str(caught.value)


@pytest.mark.parametrize("job", [{}, {"jobId": ""}, {"jobId": "bad id\n"}, "job_started", None])
def test_an_estimate_with_an_unreadable_job_is_still_refused(adapter, job):
    client = adapter(lambda r: httpx.Response(200, json={"creativeUnitsCost": 2, "job": job}))
    try:
        with pytest.raises(EstimateStartedJob) as caught:
            client.estimate_model(MODEL, {"prompt": "test"})
        assert caught.value.job_id is None
        assert ESTIMATE_STARTED_JOB.is_set()
    finally:
        ESTIMATE_STARTED_JOB.clear()


def test_zero_cost_is_valid(adapter):
    result = adapter(lambda r: httpx.Response(200, json={"creativeUnitsCost": 0})).estimate_model(
        MODEL, {"prompt": "test"}
    )
    assert result.cost == Decimal(0)


def test_canonical_conditional_rules_survive_adopted_form_validation(adapter):
    client = adapter()
    model = {
        "id": "conditional",
        "type": "custom",
        "inputs": [
            {"name": "prompt", "type": "string", "prompt": True},
            {
                "name": "image",
                "type": "file",
                "required": True,
                "description": "Required if no prompt is provided",
            },
            {"name": "mask", "type": "file", "required": {"ifDefined": {"image": {}}}},
        ],
    }
    assert client.estimate_model(model, {"prompt": "test"}).payload == {"prompt": "test"}
    with pytest.raises(ValueError, match="Provide one"):
        client.estimate_model(model, {})
    with pytest.raises(ValueError, match="mask.*required"):
        client.estimate_model(model, {"image": "fixture-image"})
    assert client.estimate_model(model, {"image": "image", "mask": "mask"}).payload == {
        "image": "image",
        "mask": "mask",
    }


def test_explicit_either_or_rules_are_retained(adapter):
    model = {
        "id": "either-or",
        "type": "custom",
        "inputs": [
            {"name": "image", "type": "file", "required": {"ifNotDefined": {"mesh": {}}}},
            {"name": "mesh", "type": "file"},
        ],
    }
    with pytest.raises(ValueError, match="Provide one"):
        adapter().estimate_model(model, {})
    assert adapter().estimate_model(model, {"mesh": "fixture-mesh"}).payload == {
        "mesh": "fixture-mesh"
    }


@pytest.mark.parametrize(
    "changes",
    [
        {"type": "flux.1-lora"},
        {"parentModelId": "base"},
        {"runs_as": "composition"},
        {"id": "../other"},
        {"inputs": None, "parameters": None},
    ],
)
def test_unverified_routing_and_invalid_records_never_reach_transport(adapter, changes):
    def unexpected(request):
        pytest.fail("Invalid input reached the service")

    with pytest.raises(ValueError):
        adapter(unexpected).estimate_model({**MODEL, **changes}, {"prompt": "test"})


@pytest.mark.parametrize(
    "credentials",
    [
        Credentials(),
        Credentials("key"),
        Credentials("key", "secret", "token"),
        Credentials(bearer_token="bad\ntoken"),
        Credentials(bearer_token="token", token_source=_TokenSource("other")),
        Credentials("key", "secret", token_source=_TokenSource("token")),
        Credentials(token_source=_TokenSource("bad token")),
    ],
)
def test_invalid_credentials_fail_before_client_creation(adapter, credentials):
    with pytest.raises(ValueError):
        adapter(credentials=credentials)


def test_an_ended_browser_session_refuses_before_sending(adapter):
    from blender_master.core.api.oauth import SignedOut

    source = _TokenSource("selected-token")
    client = adapter(
        lambda request: pytest.fail("A refused token must not reach transport"),
        credentials=Credentials(token_source=source),
    )
    source.tokens = [SignedOut("The Scenario session has ended; sign in again")]
    with pytest.raises(AdapterError, match="session has ended") as excinfo:
        client.job("fixture-job")
    assert not isinstance(excinfo.value, AdapterStatusError)
    with pytest.raises(AdapterError, match="session has ended"):
        client.create_collection("name")


def test_closed_clients_and_blank_projects_are_rejected(adapter):
    with pytest.raises(ValueError):
        adapter(project_id="")
    client = adapter()
    client.close()
    with pytest.raises(AdapterError, match="closed"):
        client.job("fixture-job")


@pytest.mark.parametrize("project", [None, "selected-project"])
@pytest.mark.parametrize("hide_results", [None, True, False])
def test_job_discovery_keeps_filters_scope_and_extended_records(adapter, project, hide_results):
    calls = []
    first = {"jobId": "job-first", "status": "future-state", "metadata": {"future": True}}
    second = {"jobId": "job-second", "jobType": "workflow"}

    def handler(request):
        calls.append(request)
        assert len(calls) <= 2
        return httpx.Response(
            200,
            json={
                "jobs": [first] if len(calls) == 1 else [first, second],
                "nextPaginationToken": "opaque+/= cursor" if len(calls) == 1 else None,
            },
        )

    client = adapter(handler, project_id=project)
    assert client.jobs(
        author_id="author",
        workflow_id="workflow",
        job_type="workflow",
        status="success",
        page_size=2,
        max_pages=2,
        **({} if hide_results is None else {"hide_results": hide_results}),
    ) == [first, second]
    assert len(calls) == 2
    for index, request in enumerate(calls):
        assert (request.method, request.url.path) == ("GET", "/v1/jobs")
        assert request.content == b""
        query = {
            "authorId": "author",
            "workflowId": "workflow",
            "type": "workflow",
            "status": "success",
            "pageSize": "2",
            "hideResults": "false" if hide_results is False else "true",
        }
        if project:
            query["projectId"] = project
        if index:
            query["paginationToken"] = "opaque+/= cursor"
        assert dict(request.url.params) == query


@pytest.mark.parametrize(
    "page",
    [
        None,
        {},
        {"jobs": None},
        {"jobs": [None]},
        {"jobs": [{"id": "wrong-key"}]},
        {"jobs": [{"jobId": " "}]},
        {"jobs": [{"jobId": " job-1"}]},
        {"jobs": [{"jobId": "job-1 "}]},
        {"jobs": [{"jobId": "bad/id"}]},
        {"jobs": [{"jobId": "bad?id"}]},
        {"jobs": [{"jobId": 3}]},
    ],
)
def test_job_discovery_rejects_malformed_pages(adapter, page):
    with pytest.raises(AdapterError):
        adapter(lambda r: httpx.Response(200, json=page)).jobs()


@pytest.mark.parametrize("mode", ["loop", "limit", "bad-cursor", "conflict", "http-error"])
def test_job_discovery_never_returns_partial_or_conflicting_history(adapter, mode):
    calls = []

    def handler(request):
        calls.append(request)
        assert len(calls) <= 2 + READ_RETRIES
        if mode == "http-error" and len(calls) >= 2:
            return httpx.Response(503, json={"private": "do-not-expose"})
        row = {"jobId": "job-one", "status": "pending"}
        if mode == "conflict" and len(calls) == 2:
            row["status"] = "success"
        return httpx.Response(
            200,
            json={
                "jobs": [row],
                "nextPaginationToken": 123 if mode == "bad-cursor" else "cursor",
            },
        )

    with pytest.raises(AdapterError) as error:
        adapter(handler).jobs(max_pages=1 if mode == "limit" else 4)
    assert "do-not-expose" not in str(error.value)
    # Only the failing second page is retried, never the whole history.
    assert len(calls) == 2 + READ_RETRIES if mode == "http-error" else len(calls) <= 2


def test_job_discovery_follows_empty_page_cursor_but_stops_when_exhausted(adapter):
    calls = []

    def handler(request):
        calls.append(request)
        assert len(calls) <= 2
        return httpx.Response(
            200,
            json={
                "jobs": [],
                "nextPaginationToken": "next" if len(calls) == 1 else "",
            },
        )

    assert adapter(handler).jobs() == []
    assert len(calls) == 2


def test_job_discovery_sends_several_types_comma_separated(adapter):
    calls = []

    def handler(request):
        calls.append(request)
        return httpx.Response(200, json={"jobs": [{"jobId": "one"}]})

    assert adapter(handler).jobs(job_types=["custom", "inference", "custom"]) == [{"jobId": "one"}]
    assert dict(calls[0].url.params)["types"] == "custom,inference"
    assert "type" not in dict(calls[0].url.params)


@pytest.mark.parametrize("project", [None, "selected-project"])
def test_recent_jobs_reads_a_bounded_newest_window_without_failing_at_the_limit(adapter, project):
    calls = []

    def handler(request):
        calls.append(request)
        index = len(calls)
        return httpx.Response(
            200, json={"jobs": [{"jobId": f"job-{index}"}], "nextPaginationToken": f"next-{index}"}
        )

    rows, complete = adapter(handler, project_id=project).recent_jobs(
        job_types=("generate-prompt", "image-prompt-editing"), page_size=50, max_pages=2
    )
    assert (rows, complete) == ([{"jobId": "job-1"}, {"jobId": "job-2"}], False)
    assert len(calls) == 2
    query = dict(calls[1].url.params)
    assert query["types"] == "generate-prompt,image-prompt-editing"
    assert query["pageSize"] == "50" and query["paginationToken"] == "next-1"
    assert query.get("projectId") == project
    assert "type" not in query and "workflowId" not in query


def test_recent_jobs_reports_a_complete_window_and_filters_by_workflow(adapter):
    calls = []

    def handler(request):
        calls.append(request)
        return httpx.Response(200, json={"jobs": [{"jobId": "run"}], "nextPaginationToken": ""})

    assert adapter(handler).recent_jobs(workflow_id="workflow_one") == ([{"jobId": "run"}], True)
    query = dict(calls[0].url.params)
    assert query["workflowId"] == "workflow_one" and query["pageSize"] == "100"
    assert "types" not in query


@pytest.mark.parametrize(
    "options",
    [
        {"job_types": []},
        {"job_types": "custom"},
        {"job_types": ["custom", "made-up"]},
        {
            "job_types": [
                "custom",
                "inference",
                "workflow",
                "translate",
                "generate-prompt",
                "image-prompt-editing",
                "upload",
                "texture",
                "splat",
            ]
        },
        {"job_types": ["custom"], "workflow_id": "bad/id"},
        {"max_pages": 6},
        {"max_pages": 0},
        {"page_size": 101},
        {},
    ],
)
def test_recent_jobs_validates_its_bounded_filters_before_network(adapter, options):
    def unexpected(request):
        pytest.fail("Invalid options must not send a request")

    with pytest.raises(ValueError):
        adapter(unexpected).recent_jobs(**options)


@pytest.mark.parametrize(
    "options",
    [
        {"job_types": ["custom"], "job_type": "custom"},
        {"job_types": ["unknown-type"]},
        {"job_types": []},
    ],
)
def test_job_discovery_validates_type_lists_before_network(adapter, options):
    def unexpected(request):
        pytest.fail("Invalid options must not send a request")

    with pytest.raises(ValueError):
        adapter(unexpected).jobs(**options)


def test_recent_jobs_rechecks_online_permission_before_each_page(adapter):
    online = [True]
    calls = []

    def handler(request):
        calls.append(request)
        online[0] = False
        return httpx.Response(200, json={"jobs": [{"jobId": "one"}], "nextPaginationToken": "next"})

    with pytest.raises(AdapterError, match="Online access"):
        adapter(handler, online=lambda: online[0]).recent_jobs(job_types=["translate"])
    assert len(calls) == 1


def test_job_discovery_rechecks_online_permission_before_each_page(adapter):
    online = [True]
    calls = []

    def handler(request):
        calls.append(request)
        online[0] = False
        return httpx.Response(200, json={"jobs": [{"jobId": "one"}], "nextPaginationToken": "next"})

    with pytest.raises(AdapterError, match="Online access"):
        adapter(handler, online=lambda: online[0]).jobs()
    assert len(calls) == 1


@pytest.mark.parametrize(
    "options",
    [
        {"hide_results": "false"},
        {"hide_results": 0},
        {"page_size": 0},
        {"page_size": 101},
        {"page_size": True},
        {"page_size": 1.5},
        {"max_pages": 0},
        {"max_pages": False},
        {"max_pages": 1.5},
        {"status": "unknown"},
        {"status": []},
        {"author_id": "bad/id"},
        {"workflow_id": ""},
        {"job_type": "bad?type"},
    ],
)
def test_job_discovery_validates_options_before_network(adapter, options):
    def unexpected(request):
        pytest.fail("Invalid options must not send a request")

    with pytest.raises(ValueError):
        adapter(unexpected).jobs(**options)


def test_job_discovery_rejects_a_closed_client(adapter):
    client = adapter()
    client.close()
    with pytest.raises(AdapterError, match="closed"):
        client.jobs()


@pytest.mark.parametrize("privacy", ["public", "private"])
def test_model_page_preserves_wrapper_and_exact_cursor_without_auto_pagination(adapter, privacy):
    requests = []
    page = {
        "models": [{"id": "one", "unknown": True}],
        "nextPaginationToken": "next",
        "extension": [1],
    }

    def handle(request):
        requests.append(request)
        return httpx.Response(200, json=page)

    client = adapter(handle, project_id="fixture-project")
    assert (
        client.model_page(privacy=privacy, page_size=5, pagination_token="opaque+/= cursor") == page
    )
    assert len(requests) == 1
    expected = {
        "privacy": privacy,
        "pageSize": "5",
        "projectId": "fixture-project",
        "paginationToken": "opaque+/= cursor",
    }
    if privacy == "private":
        expected["status"] = "trained"
    assert dict(requests[0].url.params) == expected


@pytest.mark.parametrize(
    "options",
    [
        {"privacy": "unlisted"},
        {"page_size": 0},
        {"page_size": 501},
        {"page_size": True},
        {"page_size": 2.5},
        {"pagination_token": ""},
        {"pagination_token": 1},
    ],
)
def test_model_page_rejects_invalid_options_before_dispatch(adapter, options):
    client = adapter(lambda request: pytest.fail("invalid options must not dispatch"))
    with pytest.raises(ValueError):
        client.model_page(**options)


@pytest.mark.parametrize(
    "page",
    [
        {},
        {"models": None},
        {"models": [None]},
        {"models": [{"id": ""}]},
        {"models": [], "nextPaginationToken": 1},
    ],
)
def test_model_page_rejects_malformed_records_and_cursor(adapter, page):
    client = adapter(lambda request: httpx.Response(200, json=page))
    with pytest.raises(AdapterError):
        client.model_page()


@pytest.mark.parametrize("project", [None, "project"])
def test_prompt_quote_uses_exact_sdk_body_and_selected_scope(adapter, project):
    requests = []
    client = adapter(
        lambda request: requests.append(request) or httpx.Response(269, content=QUOTE),
        project_id=project,
    )
    parameters = {
        "mode": "contextual-v2",
        "prompt": "café",
        "modelId": "model",
        "images": ["asset-one"],
    }
    quote = client.estimate_prompt(parameters)
    parameters["images"].append("asset-two")
    assert quote.operation == quote.target_id == "prompt"
    assert quote.cost == Decimal("0.10000000000000001")
    assert quote.response_json == QUOTE
    assert quote.payload == {
        "mode": "contextual-v2",
        "prompt": "café",
        "modelId": "model",
        "images": ["asset-one"],
        "numResults": 1,
    }
    assert json.loads(requests[0].content) == quote.payload
    assert requests[0].method == "POST"
    assert requests[0].url.path == "/v1/generate/prompt"
    assert dict(requests[0].url.params) == {
        "dryRun": "true",
        **({"projectId": project} if project else {}),
    }
    assert client.owns_estimate(quote)
    assert not adapter(project_id=project).owns_estimate(quote)


@pytest.mark.parametrize(
    "change",
    [
        {"mode": []},
        {"mode": "unknown"},
        {"numResults": True},
        {"numResults": 0},
        {"numResults": 6},
        {"numResults": 1.5},
        {"prompt": None},
        {"modelId": "../bad"},
        {"images": "asset"},
        {"images": [None]},
        {"images": [" "]},
        {"images": ["asset"] * 6},
        {"dryRun": "false"},
        {"projectId": "other"},
        {"extra_body": {}},
    ],
)
def test_invalid_prompt_payload_never_reaches_transport(adapter, change):
    def deny(request):
        pytest.fail("Invalid prompt request reached transport")

    with pytest.raises(ValueError):
        adapter(deny).estimate_prompt({"mode": "contextual", **change})


def test_contextual_v2_reference_limit_is_fifteen(adapter):
    client = adapter()
    assert (
        len(
            client.estimate_prompt({"mode": "contextual-v2", "images": ["asset"] * 15}).payload[
                "images"
            ]
        )
        == 15
    )
    with pytest.raises(ValueError):
        client.estimate_prompt({"mode": "contextual-v2", "images": ["asset"] * 16})


@pytest.mark.parametrize("project", [None, "project"])
def test_translate_exact_quote_and_single_dispatch(adapter, project):
    calls = []

    def respond(request):
        calls.append(request)
        return (
            httpx.Response(269, content=QUOTE)
            if request.url.params.get("dryRun")
            else httpx.Response(200, json={"job": {"jobId": "translated"}})
        )

    client = adapter(respond, project_id=project)
    quote = client.estimate_translate({"prompt": "théière"})
    assert quote.cost == Decimal("0.10000000000000001")
    assert quote.operation == quote.target_id == "translate"
    claims = []
    client.submit_estimate(quote, before_send=lambda: claims.append(True))
    assert claims == [True]
    assert all(request.url.path == "/v1/generate/translate" for request in calls)
    assert json.loads(calls[0].content) == json.loads(calls[1].content) == {"prompt": "théière"}
    assert dict(calls[1].url.params) == ({"projectId": project} if project else {})
    with pytest.raises(ValueError):
        client.submit_estimate(quote, before_send=lambda: claims.append(True))
    assert len(calls) == 2


@pytest.mark.parametrize(
    "body", [{}, {"prompt": " "}, {"prompt": None}, {"prompt": "ok", "projectId": "other"}]
)
def test_translate_invalid_input_never_requests(adapter, body):
    with pytest.raises(ValueError):
        adapter(lambda request: pytest.fail("Unexpected service call")).estimate_translate(body)


@pytest.mark.parametrize("project", [None, "selected-project"])
def test_private_trained_catalog_keeps_filter_scope_and_cursor_on_every_page(adapter, project):
    calls = []
    lora = {"id": "lora", "type": "flux.1-lora", "uiConfig": {"future": True}}

    def handler(request):
        calls.append(request)
        if len(calls) == 1:
            return httpx.Response(
                200, json={"models": [lora, {"id": "mix"}], "nextPaginationToken": "page+2"}
            )
        return httpx.Response(200, json={"models": [lora, {"id": "custom"}]})

    rows = adapter(handler, project_id=project).models(privacy="private")
    assert rows == [lora, {"id": "mix"}, {"id": "custom"}]
    assert len(calls) == 2
    for call in calls:
        assert call.method == "GET" and call.url.path == "/v1/models"
        params = dict(call.url.params)
        params.pop("paginationToken", None)
        assert params == {
            "privacy": "private",
            "status": "trained",
            "pageSize": "100",
            **({"projectId": project} if project else {}),
        }
    assert "paginationToken" not in calls[0].url.params
    assert calls[1].url.params["paginationToken"] == "page+2"


@pytest.mark.parametrize("mode", ["loop", "limit", "offline"])
def test_private_trained_catalog_never_returns_a_partial_list(adapter, mode):
    calls = []
    permission = [True]

    def handler(request):
        calls.append(request)
        if mode == "offline":
            permission[0] = False
        token = "same" if mode == "loop" else f"page-{len(calls)}"
        return httpx.Response(200, json={"models": [{"id": "one"}], "nextPaginationToken": token})

    client = adapter(handler, online=lambda: permission[0])
    with pytest.raises(AdapterError):
        client.models(privacy="private", max_pages=3 if mode == "limit" else 5)
    assert len(calls) == {"loop": 2, "limit": 3, "offline": 1}[mode]


@pytest.mark.parametrize("project", [None, "selected-project"])
def test_bulk_model_reads_chunk_ids_in_body_with_scope_and_request_order(adapter, project):
    calls = []
    requested = [f"model-{index:03d}" for index in range(120)]

    def handler(request):
        calls.append(request)
        ids = json.loads(request.content)["modelIds"]
        rows = [
            {"id": model_id, "uiConfig": {"lorasComponent": {"modelInput": "loras"}}}
            for model_id in reversed(ids)
            if model_id != "model-007"
        ]
        return httpx.Response(200, json={"models": rows + rows[:1], "future": True})

    found = adapter(handler, project_id=project).models_bulk(requested + ["model-000"])
    assert list(found) == [model_id for model_id in requested if model_id != "model-007"]
    assert found["model-001"]["uiConfig"]["lorasComponent"] == {"modelInput": "loras"}
    assert [len(json.loads(call.content)["modelIds"]) for call in calls] == [50, 50, 20]
    for call in calls:
        assert (call.method, call.url.path) == ("POST", "/v1/models/get-bulk")
        assert dict(call.url.params) == ({"projectId": project} if project else {})
        assert set(json.loads(call.content)) == {"modelIds"}
    assert [json.loads(call.content)["modelIds"] for call in calls] == [
        requested[:50],
        requested[50:100],
        requested[100:],
    ]


def test_bulk_model_reads_without_ids_make_no_request(adapter):
    assert adapter(lambda request: pytest.fail("Unexpected service call")).models_bulk([]) == {}


@pytest.mark.parametrize(
    "page",
    [
        {},
        {"models": None},
        {"models": [None]},
        {"models": [{"id": ""}]},
        {"models": [{"id": "../wanted"}]},
        {"models": [{"id": "other"}]},
        {"models": [{"id": "wanted", "type": "custom"}, {"id": "wanted", "type": "flux.1-lora"}]},
    ],
)
def test_bulk_model_reads_reject_invalid_unrequested_or_conflicting_records(adapter, page):
    calls = []
    client = adapter(lambda request: calls.append(request) or httpx.Response(200, json=page))
    with pytest.raises(AdapterError) as error:
        client.models_bulk(["wanted", "second"])
    assert "wanted" not in str(error.value) and "other" not in str(error.value)
    assert len(calls) == 1


@pytest.mark.parametrize(
    "identifiers,options",
    [
        ("model", {}),
        (b"model", {}),
        ({"model"}, {}),
        (None, {}),
        ([""], {}),
        (["../other"], {}),
        (["padded "], {}),
        ([None], {}),
        ([f"model-{index}" for index in range(MODEL_BULK_LIMIT + 1)], {}),
        (["model"], {"chunk": 0}),
        (["model"], {"chunk": 51}),
        (["model"], {"chunk": True}),
        (["model"], {"chunk": 2.0}),
    ],
)
def test_bulk_model_reads_validate_input_before_network(adapter, identifiers, options):
    client = adapter(lambda request: pytest.fail("Invalid input reached the service"))
    with pytest.raises(ValueError):
        client.models_bulk(identifiers, **options)


def test_model_identifiers_share_the_adapter_rules_without_a_client():
    # SDKCatalog.get_many applies these rules before it owns a shared read.
    assert model_identifiers(("b", "a", "b")) == ["b", "a"]
    assert model_identifiers([]) == []
    for invalid in ("a", b"a", {"a"}, None, ["a", "b/c"], ["a", ""], ["a", ["b"]], [{}]):
        with pytest.raises(ValueError):
            model_identifiers(invalid)


def test_bulk_model_reads_accept_the_limit_and_recheck_permission_per_chunk(adapter):
    permission = [True]
    calls = []

    def handler(request):
        calls.append(request)
        permission[0] = False
        ids = json.loads(request.content)["modelIds"]
        return httpx.Response(200, json={"models": [{"id": value} for value in ids]})

    client = adapter(handler, online=lambda: permission[0])
    limit = [f"model-{index}" for index in range(MODEL_BULK_LIMIT)]
    with pytest.raises(AdapterError, match="Online access"):
        client.models_bulk(limit)
    assert len(calls) == 1
    permission[0] = True
    assert len(adapter(handler).models_bulk(limit, chunk=MODEL_BULK_LIMIT // 4)) == len(limit)
    client.close()
    with pytest.raises(AdapterError, match="closed"):
        client.models_bulk(["model"])


@pytest.mark.parametrize("failure", [403, 404, 429, 500, "timeout"])
def test_bulk_model_failures_are_sanitized_and_retried_only_when_transient(adapter, failure):
    calls = []

    def handler(request):
        calls.append(request)
        if failure == "timeout":
            raise httpx.ReadTimeout("selected-secret private-model", request=request)
        return httpx.Response(
            failure,
            json={"error": "selected-secret private-model"},
            headers={"Retry-After": "0"},
        )

    with pytest.raises(AdapterError) as error:
        adapter(handler).models_bulk(["private-model", "other-model"])
    assert not isinstance(error.value, AdapterUnavailable)
    assert "selected-secret" not in str(error.value)
    assert "private-model" not in str(error.value)
    # A bulk read changes nothing, so the SDK retries a transient failure.
    assert len(calls) == (1 if failure in (403, 404) else 1 + READ_RETRIES)


@pytest.mark.parametrize("status", [403, 404])
@pytest.mark.parametrize("project", [None, "selected-project"])
def test_inaccessible_model_reads_are_unavailable_with_safe_text(adapter, status, project):
    calls = []

    def handler(request):
        calls.append(request)
        return httpx.Response(status, json={"message": "private-model belongs to team-x"})

    with pytest.raises(AdapterUnavailable) as error:
        adapter(handler, project_id=project).model("private-model")
    assert error.value.status == status
    assert f"HTTP {status}" in str(error.value)
    assert "private-model" not in str(error.value) and "team-x" not in str(error.value)
    assert isinstance(error.value, AdapterError)
    assert len(calls) == 1
    assert dict(calls[0].url.params) == ({"projectId": project} if project else {})


@pytest.mark.parametrize("status", [401, 429, 500])
def test_other_model_read_failures_keep_generic_errors(adapter, status):
    client = adapter(lambda request: httpx.Response(status, json={"message": "private"}))
    with pytest.raises(AdapterError, match=f"HTTP {status}") as error:
        client.model("fixture-model")
    assert not isinstance(error.value, AdapterUnavailable)
    for method in ("workflow", "asset", "job"):
        denied = adapter(lambda request: httpx.Response(404, json={"message": "private"}))
        with pytest.raises(AdapterError, match="HTTP 404") as other:
            getattr(denied, method)("fixture-record")
        assert not isinstance(other.value, AdapterUnavailable)


@pytest.mark.parametrize("project", [None, "fixture-project"])
def test_bulk_assets_read_known_records_in_scope(adapter, project):
    requests = []
    rows = [
        {"id": "asset-one", "thumbnail": {"assetId": "thumb", "url": "https://cdn.example/t"}},
        {"id": "asset-two", "futureField": True},
    ]

    def respond(request):
        requests.append(request)
        return httpx.Response(200, json={"assets": rows})

    client = adapter(respond, project_id=project)
    records = client.bulk_assets(["asset-one", "asset-two", "asset-three"])
    assert records == {"asset-one": rows[0], "asset-two": rows[1]}
    assert len(requests) == 1
    request = requests[0]
    assert (request.method, request.url.path) == ("POST", "/v1/assets/get-bulk")
    assert json.loads(request.content) == {"assetIds": ["asset-one", "asset-two", "asset-three"]}
    assert dict(request.url.params) == ({"projectId": project} if project else {})


@pytest.mark.parametrize(
    "rows",
    [
        None,
        [{"id": "asset-other"}],
        [{"id": "asset-one", "a": 1}, {"id": "asset-one", "a": 2}],
        [{"id": "asset-one"}, {"id": "asset-one"}, {"id": "asset-one"}],
        ["asset-one"],
    ],
)
def test_bulk_assets_reject_unrequested_conflicting_or_malformed_rows(adapter, rows):
    client = adapter(lambda request: httpx.Response(200, json={"assets": rows}))
    with pytest.raises(AdapterError):
        client.bulk_assets(["asset-one", "asset-two"])


@pytest.mark.parametrize(
    "identifiers",
    [[], ["same", "same"], ["bad/id"], [f"asset-{index}" for index in range(101)]],
)
def test_bulk_assets_validate_before_dispatch(adapter, identifiers):
    client = adapter(lambda request: pytest.fail("Invalid bulk reads must not be sent"))
    with pytest.raises(ValueError):
        client.bulk_assets(identifiers)


def test_bulk_assets_and_permission_checks_respect_online_access(adapter):
    online = [False]
    client = adapter(
        lambda request: httpx.Response(200, json={"assets": []}), online=lambda: online[0]
    )
    assert client.network_allowed() is False
    with pytest.raises(AdapterError, match="Online access"):
        client.bulk_assets(["asset-one"])
    online[0] = True
    assert client.network_allowed() is True
    assert client.bulk_assets(["asset-one"]) == {}
    client.close()
    assert client.network_allowed() is False


@pytest.mark.parametrize("failure", [429, 500, 503, 504, "timeout"])
def test_bulk_assets_retry_transient_failures_boundedly_and_sanitize_them(adapter, failure):
    calls = []

    def handler(request):
        calls.append(request)
        if failure == "timeout":
            raise httpx.ReadTimeout("selected-secret signed-url", request=request)
        return httpx.Response(
            failure,
            json={"error": "selected-secret signed-url"},
            headers={"Retry-After": "0"},
        )

    with pytest.raises(AdapterError) as error:
        adapter(handler).bulk_assets(["asset-one", "asset-two"])
    assert "selected-secret" not in str(error.value)
    assert "signed-url" not in str(error.value)
    # A bulk read is allow-listed: the SDK retries it READ_RETRIES times, no more.
    assert len(calls) == 1 + READ_RETRIES


# SDK 2.2.0 WorkflowFlow.type values other than for-each and workflow, plus the
# user-selection node observed in live workflow job flows.
NON_LOOP_TYPES = (
    "custom-model",
    "generate-prompt",
    "list",
    "logic",
    "model",
    "remove-background",
    "transform",
    "user-approval",
    "user-selection",
)


@pytest.mark.parametrize(
    "flow,expected",
    [
        ([{"id": "step", "type": "custom-model"}], 0),
        ([{"id": f"node-{kind}", "type": kind} for kind in NON_LOOP_TYPES], 0),
        (
            [
                {"id": "loop-a", "type": "for-each", "loopBodyNodeIds": ["step"]},
                {"id": "step", "type": "custom-model"},
                {"id": "loop-b", "type": "for-each", "count": 3},
            ],
            2,
        ),
        # Any loop field marks a loop node, whatever its declared type.
        ([{"id": "a", "type": "custom-model", "loopBodyNodeIds": ["b"]}], 1),
        ([{"type": "custom-model", "loopNodeId": "x", "iterationIndex": 0}], 1),
        ([{"id": "a", "type": "transform", "count": 3}], 1),
        ([{"id": "a", "type": "logic", "iterationIndex": None}], 1),
        # Unknown coverage: a missing or malformed flow, a nested workflow whose
        # own definition this quote does not read, or any node whose type is
        # missing, malformed or not a known non-loop type.
        (None, None),
        # An empty flow proves nothing unless the record says hasFlow false.
        ([], None),
        ("not a list", None),
        ({"node": {"type": "custom-model"}}, None),
        ([None], None),
        ([{"id": "nested", "type": "workflow"}], None),
        # A workflowId on a known type may still run a nested workflow.
        ([{"id": "a", "type": "custom-model", "workflowId": "nested"}], None),
        ([{"id": "a", "type": "logic", "workflowId": None}], None),
        ([{"id": "a"}], None),
        ([{"id": "a", "type": 5}], None),
        ([{"id": "a", "type": ""}], None),
        ([{"id": "a", "type": None}], None),
        ([{"id": "a", "type": ["for-each"]}], None),
        ([{"type": "ForEach"}], None),
        ([{"id": "a", "type": "future-node"}], None),
        ([{"id": "loop", "type": "for-each"}, {"id": "a", "type": "future-node"}], None),
        ([{"id": "a", "type": "custom-model"}, {"id": "b"}], None),
    ],
)
def test_workflow_estimate_reports_loop_steps_from_definition(adapter, flow, expected):
    client = adapter()
    workflow = {"id": "fixture-workflow", "inputs": MODEL["inputs"]}
    if flow is not None:
        workflow["flow"] = flow
    before = copy.deepcopy(workflow)
    estimate = client.estimate_workflow(workflow, {"prompt": "x"})
    assert estimate.loop_steps == expected
    # Only a definition proven to have no loop omits the one-pass warning.
    assert workflow_quote_notice(estimate.loop_steps)["quote_may_understate"] is (expected != 0)
    assert estimate.cost == Decimal("0.10000000000000001")
    assert workflow == before
    assert client.estimate_model(copy.deepcopy(MODEL), {"prompt": "x"}).loop_steps == 0


@pytest.mark.parametrize("workflow", [None, "fixture-workflow", ["flow"], {}])
def test_workflow_loop_steps_is_unknown_without_a_definition(workflow):
    assert workflow_loop_steps(workflow) is None


@pytest.mark.parametrize(
    "has_flow,expected",
    [
        (True, None),
        (False, 0),
        # Only an explicit boolean false proves the flow is empty.
        (None, None),
        (0, None),
        ("false", None),
    ],
)
def test_empty_flow_is_loop_free_only_when_the_record_says_it_has_none(adapter, has_flow, expected):
    client = adapter()
    workflow = {
        "id": "fixture-workflow",
        "inputs": MODEL["inputs"],
        "flow": [],
        "hasFlow": has_flow,
    }
    estimate = client.estimate_workflow(workflow, {"prompt": "x"})
    assert estimate.loop_steps == expected
    assert workflow_quote_notice(estimate.loop_steps)["quote_may_understate"] is (expected != 0)
    # A populated flow is always read node by node, whatever hasFlow says.
    workflow["flow"] = [{"id": "a", "type": "for-each"}]
    assert workflow_loop_steps(workflow) == 1


def test_known_non_loop_node_types_match_the_pinned_sdk():
    """A node type added by an SDK upgrade needs review before it can omit the warning."""
    from typing import get_args

    from scenario_sdk.types.workflow_retrieve_response import WorkflowFlow

    fields = WorkflowFlow.model_fields
    sdk_types = set(get_args(fields["type"].annotation))
    assert sdk_types - {"for-each", "workflow"} == NON_LOOP_NODE_TYPES
    assert set(NON_LOOP_TYPES) == NON_LOOP_NODE_TYPES
    assert set(LOOP_NODE_FIELDS) <= {field.alias or name for name, field in fields.items()}
