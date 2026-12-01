# SPDX-FileCopyrightText: 2026 Scenario Inc.
# SPDX-License-Identifier: GPL-3.0-or-later
"""Verify SDK behavior that the Blender integration will depend on.

Studio adoption will replace its custom Scenario client with the official SDK.
These tests document and check the assumptions needed for that replacement:
project selection and dry-run flags reach the correct query parameters,
model-specific inputs and exact quote bytes survive unchanged, response fields
remain accessible, and disabling retries prevents a second submission attempt.
Upload lifecycle, job discovery, private trained model lists and bulk model
reads check scope, wrappers and cursors;
cancellation fixtures preserve acknowledgements and completion races. Collection
and tag writes check their JSON bodies, including DELETE, and single attempts.
Workflow step decisions check explicit actions, optional project scope, single
attempts and the missing generated user-selection method; workflow definitions
keep the step links a retrieved job's flow omits.
They also record the known bug where ambient Basic credentials override an
explicitly selected Bearer token; that assertion is an expected failure.

The real pinned SDK runs against a fake HTTP service (httpx.MockTransport).
Tests inspect its outgoing requests and how it parses synthetic responses.
Network connections are forbidden, so even submission tests spend no credits.

These are dependency checks: an SDK upgrade that changes these behaviors needs
review. The read retry section at the end also drives SDKAdapter: its
allow-listed job, asset, model and workflow reads retry through the SDK's
per-request option, and every write, paid call, price check and decision makes
one attempt. None of this proves that the live API accepts the requests or
establishes native Blender compatibility.
"""

import base64
import copy
import inspect
import json
import socket
import typing
from decimal import Decimal

import httpx
import pytest
from scenario_sdk import APIConnectionError, APIStatusError, APITimeoutError, Scenario, omit

BASE_URL = "https://api.example.invalid/v1"
PROJECT = "fixture-project"
SDK_ENV = (
    "SCENARIO_SDK_API_KEY",
    "SCENARIO_SDK_API_SECRET",
    "SCENARIO_SDK_JWT",
    "SCENARIO_BASE_URL",
    "SCENARIO_CUSTOM_HEADERS",
)


def test_asset_list_raw_wrapper_preserves_scope_filters_and_cursor(client_factory):
    calls = []

    def respond(request):
        calls.append(request)
        return httpx.Response(
            200, json={"assets": [{"id": "fixture-asset"}], "nextPaginationToken": "next"}
        )

    client = client_factory(respond)
    raw = client.assets.with_raw_response.list(
        project_id=PROJECT,
        page_size=7,
        pagination_token="cursor",
        collection_id="fixture-collection",
        privacy="public",
    )
    assert json.loads(raw.read())["assets"][0]["id"] == "fixture-asset"
    assert len(calls) == 1
    assert calls[0].method == "GET"
    assert dict(calls[0].url.params) == {
        "projectId": PROJECT,
        "pageSize": "7",
        "paginationToken": "cursor",
        "collectionId": "fixture-collection",
        "privacy": "public",
    }


def test_asset_search_raw_wrapper_keeps_offset_in_body(client_factory):
    calls = []

    def respond(request):
        calls.append(request)
        return httpx.Response(
            200, json={"hits": [{"id": "fixture-asset"}], "offset": 4, "estimatedTotalHits": 10}
        )

    client = client_factory(respond)
    raw = client.search.with_raw_response.asset_search(
        query="ceramic", public=False, limit=2, offset=4, project_id=PROJECT
    )
    assert json.loads(raw.read())["hits"][0]["id"] == "fixture-asset"
    assert len(calls) == 1
    assert calls[0].method == "POST"
    assert calls[0].url.path == "/v1/search/assets"
    assert dict(calls[0].url.params) == {"projectId": PROJECT}
    assert json.loads(calls[0].content) == {
        "query": "ceramic",
        "public": False,
        "limit": 2,
        "offset": 4,
    }


@pytest.fixture(autouse=True)
def offline_environment(monkeypatch):
    # Test isolation only. Production must not mutate process-wide credentials.
    for name in SDK_ENV:
        monkeypatch.delenv(name, raising=False)

    def deny_network(*args, **kwargs):
        pytest.fail("SDK contract tests must not open network connections")

    monkeypatch.setattr(socket.socket, "connect", deny_network)
    monkeypatch.setattr(socket.socket, "connect_ex", deny_network)
    monkeypatch.setattr(socket, "create_connection", deny_network)


@pytest.fixture
def client_factory():
    clients = []

    def create(handler, **options):
        settings = {
            "base_url": BASE_URL,
            "api_key": "fixture-key",
            "api_secret": "fixture-secret",
            "max_retries": 0,
            "timeout": 5.0,
            "http_client": httpx.Client(
                transport=httpx.MockTransport(handler),
                follow_redirects=False,
                trust_env=False,
            ),
        }
        settings.update(options)
        sdk = Scenario(**settings)
        clients.append(sdk)
        return sdk

    yield create
    for sdk in clients:
        sdk.close()


@pytest.mark.parametrize("operation", ["model", "workflow"])
@pytest.mark.parametrize("dry_run", ["true", "api", omit])
def test_generation_keeps_scope_and_dry_run_out_of_payload(client_factory, operation, dry_run):
    requests = []
    payload = {
        "prompt": "fixture prompt",
        "numImages": 2,
        "references": [{"assetId": "fixture-asset", "strength": 0.5}],
        "model_specific": {"preserveThisKey": True},
    }
    original = copy.deepcopy(payload)

    def respond(request):
        requests.append(request)
        return httpx.Response(200, json={"job": {"jobId": "fixture-job"}})

    sdk = client_factory(respond)
    if operation == "model":
        result = sdk.generate.run_model(
            "fixture-model", body=payload, dry_run=dry_run, project_id=PROJECT
        )
        method, path = "POST", "/v1/generate/custom/fixture-model"
    else:
        result = sdk.workflows.run(
            "fixture-workflow", body=payload, dry_run=dry_run, project_id=PROJECT
        )
        method, path = "PUT", "/v1/workflows/fixture-workflow/run"
    assert len(requests) == 1
    request = requests[0]
    assert (request.method, request.url.path) == (method, path)
    assert dict(request.url.params) == {
        "projectId": PROJECT,
        **({"dryRun": dry_run} if dry_run is not omit else {}),
    }
    assert json.loads(request.content) == original
    assert payload == original
    assert result.job.job_id == "fixture-job"
    assert result.to_dict()["job"]["jobId"] == "fixture-job"


def test_estimate_wrapper_preserves_exact_decimal_quote(client_factory):
    # Use the SDK's public response wrapper, not a low-level HTTP method.
    # JSON bytes retain precision that the generated float model cannot retain.
    quote = b'{"creativeUnitsCost":0.10000000000000001,"costDetails":{"generation":0.10000000000000001}}'
    sdk = client_factory(lambda request: httpx.Response(200, content=quote))
    response = sdk.generate.with_raw_response.run_model(
        "fixture-model", body={"prompt": "fixture"}, dry_run="true", project_id=PROJECT
    )
    estimate = json.loads(response.read(), parse_float=Decimal)
    assert estimate["creativeUnitsCost"] == Decimal("0.10000000000000001")
    assert estimate["costDetails"]["generation"] == estimate["creativeUnitsCost"]


@pytest.mark.parametrize(
    "resource,identifier,wrapper",
    [
        ("models", "fixture-model", "model"),
        ("assets", "fixture-asset", "asset"),
        ("jobs", "fixture-job", "job"),
        ("collections", "fixture-collection", "collection"),
    ],
)
def test_retrieve_keeps_scope_and_response_extensions(
    client_factory, resource, identifier, wrapper
):
    requests = []
    fixture = {wrapper: {"id": identifier, "futureField": {"retain": True}}}

    def respond(request):
        requests.append(request)
        return httpx.Response(200, json=fixture)

    sdk = client_factory(respond)
    result = getattr(sdk, resource).retrieve(identifier, project_id=PROJECT)
    assert len(requests) == 1
    request = requests[0]
    assert (request.method, request.url.path) == ("GET", f"/v1/{resource}/{identifier}")
    assert dict(request.url.params) == {"projectId": PROJECT}
    assert result.to_dict()[wrapper]["futureField"] == {"retain": True}


def test_job_retrieve_raw_wrapper_keeps_fractional_progress_and_active_status(client_factory):
    # Shared-job progress reads this same scoped retrieve (SDKAdapter.job); no new request.
    requests = []
    job = {
        "jobId": "fixture-job",
        "jobType": "custom",
        "status": "finalizing",
        "progress": 0.4217,
        "statusHistory": [
            {"status": "queued", "date": "2026-01-01T00:00:00.000Z"},
            {"status": "in-progress", "date": "2026-01-01T00:00:01.000Z"},
            {"status": "finalizing", "date": "2026-01-01T00:00:02.000Z"},
        ],
        "createdAt": "2026-01-01T00:00:00.000Z",
        "updatedAt": "2026-01-01T00:00:02.000Z",
        "metadata": {},
    }

    def respond(request):
        requests.append(request)
        return httpx.Response(200, json={"job": job})

    sdk = client_factory(respond)
    raw = sdk.jobs.with_raw_response.retrieve("fixture-job", project_id=PROJECT)
    assert json.loads(raw.read())["job"] == job
    parsed = raw.parse().job
    assert (parsed.progress, parsed.status) == (0.4217, "finalizing")
    assert [item.status for item in parsed.status_history] == [
        "queued",
        "in-progress",
        "finalizing",
    ]
    assert len(requests) == 1
    assert (requests[0].method, requests[0].url.path) == ("GET", "/v1/jobs/fixture-job")
    assert dict(requests[0].url.params) == {"projectId": PROJECT}


def test_cancel_uses_remote_action_and_keeps_acknowledged_status(client_factory):
    requests = []

    def respond(request):
        requests.append(request)
        # An action acknowledgement need not yet report a terminal status.
        return httpx.Response(200, json={"job": {"jobId": "fixture-job", "status": "in-progress"}})

    sdk = client_factory(respond)
    result = sdk.jobs.trigger_action("fixture-job", action="cancel", project_id=PROJECT)
    assert len(requests) == 1
    request = requests[0]
    assert (request.method, request.url.path) == ("POST", "/v1/jobs/fixture-job/action")
    assert dict(request.url.params) == {"projectId": PROJECT}
    assert json.loads(request.content) == {"action": "cancel"}
    assert result.job.status == "in-progress"


def test_cancel_documentation_limits_the_action_to_inference_jobs():
    """Review coordinator cancellation eligibility when this documented limit changes."""
    from typing import get_args

    from scenario_sdk.resources.jobs import JobsResource
    from scenario_sdk.types.job_retrieve_response import Job

    from blender_master.core.jobs.coordinator import CANCELLABLE_JOB_TYPES

    documentation = " ".join(JobsResource.trigger_action.__doc__.split())
    assert "Today only cancel on inference jobs is supported." in documentation
    job_types = set(get_args(Job.model_fields["job_type"].annotation))
    # custom (captured model generation) and workflow are distinct, undocumented types.
    assert {"custom", "inference", "workflow"} <= job_types
    assert CANCELLABLE_JOB_TYPES == ("inference",)


@pytest.mark.parametrize("status", [408, 409, 429, 500, 503])
@pytest.mark.parametrize("operation", ["model", "workflow"])
def test_submission_http_errors_never_retry(client_factory, status, operation):
    requests = []

    def respond(request):
        requests.append(request)
        return httpx.Response(
            status, json={"error": "fixture failure"}, headers={"Retry-After": "0"}
        )

    sdk = client_factory(respond)
    with pytest.raises(APIStatusError) as error:
        if operation == "model":
            sdk.generate.run_model("fixture-model", body={}, project_id=PROJECT)
        else:
            sdk.workflows.run("fixture-workflow", body={}, project_id=PROJECT)
    assert error.value.status_code == status
    assert len(requests) == 1


@pytest.mark.parametrize(
    "failure,expected",
    [
        (httpx.ReadTimeout, APITimeoutError),
        (httpx.ConnectError, APIConnectionError),
    ],
)
@pytest.mark.parametrize("operation", ["model", "workflow"])
def test_submission_transport_failure_never_retries(client_factory, failure, expected, operation):
    requests = []

    def fail(request):
        requests.append(request)
        raise failure("fixture lost response", request=request)

    sdk = client_factory(fail)
    with pytest.raises(expected):
        if operation == "model":
            sdk.generate.run_model("fixture-model", body={}, project_id=PROJECT)
        else:
            sdk.workflows.run("fixture-workflow", body={}, project_id=PROJECT)
    assert len(requests) == 1


def test_redirect_is_not_followed_by_explicit_transport(client_factory):
    requests = []

    def redirect(request):
        requests.append(request)
        return httpx.Response(307, headers={"Location": "https://storage.example.invalid/redirect"})

    sdk = client_factory(redirect)
    with pytest.raises(APIStatusError):
        sdk.generate.run_model("fixture-model", body={}, project_id=PROJECT)
    assert len(requests) == 1
    assert requests[0].url.host == "api.example.invalid"


def test_explicit_basic_credentials_override_ambient_basic(client_factory, monkeypatch):
    monkeypatch.setenv("SCENARIO_SDK_API_KEY", "ambient-key")
    monkeypatch.setenv("SCENARIO_SDK_API_SECRET", "ambient-secret")
    requests = []

    def respond(request):
        requests.append(request)
        return httpx.Response(200, json={"job": {"jobId": "fixture-job"}})

    sdk = client_factory(respond)
    sdk.jobs.retrieve("fixture-job", project_id=PROJECT)
    expected = base64.b64encode(b"fixture-key:fixture-secret").decode("ascii")
    assert requests[0].headers["Authorization"] == f"Basic {expected}"


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason="SDK 2.5.0 auth precedence: https://github.com/scenario-labs/scenario-sdk-python/issues/26",
)
def test_explicit_bearer_must_override_ambient_basic(client_factory, monkeypatch):
    monkeypatch.setenv("SCENARIO_SDK_API_KEY", "ambient-key")
    monkeypatch.setenv("SCENARIO_SDK_API_SECRET", "ambient-secret")
    requests = []

    def respond(request):
        requests.append(request)
        return httpx.Response(200, json={"job": {"jobId": "fixture-job"}})

    sdk = client_factory(respond, api_key=None, api_secret=None, bearer_auth="selected-oauth")
    sdk.jobs.retrieve("fixture-job", project_id=PROJECT)
    assert requests[0].headers["Authorization"] == "Bearer selected-oauth"


@pytest.fixture
def upload_record():
    return {
        "id": "fixture-upload",
        "authorId": "fixture-author",
        "ownerId": PROJECT,
        "createdAt": "2026-01-01T00:00:00Z",
        "updatedAt": "2026-01-01T00:00:00Z",
        "fileName": "reference.png",
        "kind": "image",
        "source": "multipart",
        "status": "pending",
        "parts": [
            {
                "number": number,
                "url": f"https://storage.example.invalid/part-{number}?signature=synthetic",
                "expires": "2026-01-01T01:00:00Z",
            }
            for number in (1, 2)
        ],
        "futureField": {"retain": True},
    }


def test_upload_create_preserves_parts_and_asset_options(client_factory, upload_record):
    requests = []
    options = {
        "collection_ids": ["fixture-collection"],
        "parent_id": "fixture-parent",
        "hide": False,
    }
    original = copy.deepcopy(options)

    def respond(request):
        requests.append(request)
        return httpx.Response(200, json={"upload": upload_record})

    sdk = client_factory(respond)
    result = sdk.uploads.create(
        project_id=PROJECT,
        kind="image",
        file_name="reference.png",
        content_type="image/png",
        file_size=4096,
        parts=2,
        asset_options=options,
    )
    # Creation returns transfer instructions; it must not PUT bytes to storage.
    assert len(requests) == 1
    request = requests[0]
    assert (request.method, request.url.path) == ("POST", "/v1/uploads")
    assert dict(request.url.params) == {"projectId": PROJECT}
    assert json.loads(request.content) == {
        "kind": "image",
        "fileName": "reference.png",
        "contentType": "image/png",
        "fileSize": 4096,
        "parts": 2,
        "assetOptions": {
            "collectionIds": ["fixture-collection"],
            "parentId": "fixture-parent",
            "hide": False,
        },
    }
    assert options == original
    assert result.upload.id == "fixture-upload"
    assert [part.number for part in result.upload.parts] == [1, 2]
    assert result.to_dict()["upload"] == upload_record


@pytest.mark.parametrize("operation", ["retrieve", "complete"])
@pytest.mark.parametrize("status", ["validating", "imported", "failed"])
def test_upload_poll_and_completion_keep_processing_state(
    client_factory, upload_record, operation, status
):
    requests = []
    upload_record.update(status=status, jobId="fixture-upload-job", entityId="fixture-asset")
    if status == "failed":
        upload_record["errorMessage"] = "fixture validation failure"

    def respond(request):
        requests.append(request)
        return httpx.Response(200, json={"upload": upload_record})

    sdk = client_factory(respond)
    if operation == "retrieve":
        result = sdk.uploads.retrieve("fixture-upload", project_id=PROJECT)
        method, path, body = "GET", "/v1/uploads/fixture-upload", b""
    else:
        # The generated Literal is "complete" although its docstring says
        # "upload-complete". This tests serialization, not live acceptance.
        result = sdk.uploads.trigger_action("fixture-upload", action="complete", project_id=PROJECT)
        method, path, body = "POST", "/v1/uploads/fixture-upload/action", b'{"action":"complete"}'
    assert len(requests) == 1
    request = requests[0]
    assert (request.method, request.url.path) == (method, path)
    assert dict(request.url.params) == {"projectId": PROJECT}
    assert request.content == body
    assert result.upload.status == status
    assert result.upload.job_id == "fixture-upload-job"
    assert result.upload.entity_id == "fixture-asset"
    assert result.to_dict()["upload"] == upload_record


@pytest.mark.parametrize("job_type", ["custom", "workflow"])
def test_job_pages_preserve_filters_and_reconciliation_fields(client_factory, job_type):
    requests = []
    metadata = {
        "input": {"prompt": "fixture"},
        "assetIds": ["fixture-asset"],
        "output": {"text": "fixture result"},
        "workflowId": "fixture-workflow",
        "workflowJobId": "fixture-parent-job",
        "futureField": {"retain": True},
    }

    def respond(request):
        requests.append(request)
        # Bound this fake service so a broken cursor cannot hang the test.
        assert len(requests) <= 2
        page_number = len(requests)
        return httpx.Response(
            200,
            json={
                "jobs": [
                    {
                        "jobId": f"fixture-job-{page_number}",
                        "jobType": job_type,
                        "status": "success",
                        "metadata": metadata,
                    }
                ],
                "nextPaginationToken": "cursor+/= fixture" if page_number == 1 else None,
            },
        )

    sdk = client_factory(respond)
    first = sdk.jobs.list(
        project_id=PROJECT,
        author_id="fixture-author",
        workflow_id="fixture-workflow",
        type=job_type,
        status="success",
        hide_results=False,
        page_size=1,
    )
    assert len(requests) == 1
    assert first.jobs[0].job_id == "fixture-job-1"
    assert first.next_pagination_token == "cursor+/= fixture"
    second = first.get_next_page()
    assert len(requests) == 2
    assert not second.has_next_page()
    for index, (request, page) in enumerate(zip(requests, (first, second), strict=True)):
        expected_query = {
            "projectId": PROJECT,
            "authorId": "fixture-author",
            "workflowId": "fixture-workflow",
            "type": job_type,
            "status": "success",
            "hideResults": "false",
            "pageSize": "1",
        }
        if index:
            expected_query["paginationToken"] = "cursor+/= fixture"
        assert (request.method, request.url.path) == ("GET", "/v1/jobs")
        assert dict(request.url.params) == expected_query
        assert request.content == b""
        job = page.jobs[0]
        assert job.job_id == f"fixture-job-{index + 1}"
        assert job.job_type == job_type
        assert job.to_dict()["metadata"] == metadata


def test_job_list_serializes_multiple_types_as_csv(client_factory):
    requests = []

    def respond(request):
        requests.append(request)
        return httpx.Response(200, json={"jobs": []})

    sdk = client_factory(respond)
    page = sdk.jobs.list(project_id=PROJECT, types=["custom", "workflow", "upload"])
    assert len(requests) == 1
    assert dict(requests[0].url.params) == {"projectId": PROJECT, "types": "custom,workflow,upload"}
    assert page.jobs == []
    assert not page.has_next_page()


# No paid submission can be matched to its job after a lost response: the API
# documents no idempotency key or client reference, the client sends no key and
# job listing has no request filter. Uncertain submissions therefore stay
# uncertain until the user links a verified job (scenario-labs/blender-plugin#494).
SUBMISSION_GAP = "https://github.com/scenario-labs/scenario-sdk-python-staging/issues/11"


@pytest.mark.parametrize("operation", ["model", "workflow", "prompt", "translate"])
def test_paid_submissions_carry_no_idempotency_key_or_client_reference(client_factory, operation):
    requests = []

    def respond(request):
        requests.append(request)
        return httpx.Response(200, json={"job": {"jobId": "fixture-job"}, "prompts": ["x"]})

    sdk = client_factory(respond)
    method = {
        "model": sdk.generate.run_model,
        "workflow": sdk.workflows.run,
        "prompt": sdk.generate.prompt,
        "translate": sdk.generate.translate,
    }[operation]
    if operation in {"model", "workflow"}:
        method("fixture-target", body={"prompt": "fixture"}, project_id=PROJECT)
    elif operation == "prompt":
        method(mode="completion", prompt="fixture", project_id=PROJECT)
    else:
        method(prompt="fixture", project_id=PROJECT)
    assert len(requests) == 1, SUBMISSION_GAP
    assert sdk._idempotency_header is None, SUBMISSION_GAP
    assert not any(
        "idempot" in name.lower() or "request-id" in name.lower() for name in requests[0].headers
    ), SUBMISSION_GAP
    parameters = set(inspect.signature(method).parameters)
    assert not {
        name
        for name in parameters
        if any(word in name for word in ("idempot", "reference", "client", "tag", "metadata"))
    }, SUBMISSION_GAP
    filters = set(inspect.signature(sdk.jobs.list).parameters)
    assert filters & {"client_reference", "request_id", "idempotency_key"} == set(), SUBMISSION_GAP


@pytest.mark.parametrize("status", ["in-progress", "canceled", "success"])
def test_cancel_acknowledgement_can_race_with_completion(client_factory, status):
    requests = []
    fixture = {
        "job": {
            "jobId": "fixture-job",
            "status": status,
            "metadata": {"assetIds": ["fixture-asset"]},
            "futureField": True,
        }
    }

    def respond(request):
        requests.append(request)
        return httpx.Response(200, json=fixture)

    sdk = client_factory(respond)
    result = sdk.jobs.trigger_action("fixture-job", action="cancel", project_id=PROJECT)
    assert len(requests) == 1
    assert result.to_dict() == fixture
    assert result.job.status == status


@pytest.mark.parametrize("project", [PROJECT, omit])
@pytest.mark.parametrize("action", ["approve", "reject"])
def test_workflow_approval_decision_targets_one_node(client_factory, project, action):
    requests = []

    def respond(request):
        requests.append(request)
        return httpx.Response(
            200, json={"job": {"jobId": "fixture-workflow-job", "status": "in-progress"}}
        )

    sdk = client_factory(respond)
    # A decision on one waiting node, not a general cancel-workflow operation.
    # The adapter omits projectId unless the connection has a project override.
    result = sdk.workflows.with_raw_response.user_approval(
        "fixture-workflow",
        project_id=project,
        node_id="fixture-node",
        workflow_job_id="fixture-workflow-job",
        action=action,
    )
    assert len(requests) == 1
    request = requests[0]
    assert (request.method, request.url.path) == (
        "PUT",
        "/v1/workflows/fixture-workflow/user-approval",
    )
    assert dict(request.url.params) == ({} if project is omit else {"projectId": PROJECT})
    assert json.loads(request.content) == {
        "nodeId": "fixture-node",
        "workflowJobId": "fixture-workflow-job",
        "action": action,
    }
    assert json.loads(result.read())["job"]["status"] == "in-progress"


@pytest.mark.parametrize("project", [PROJECT, omit])
@pytest.mark.parametrize("indices", [[2, 0], omit])
def test_workflow_selection_decision_targets_one_node(client_factory, project, indices):
    # Issue #33: 2.3.0 generates workflows.user_selection, replacing the
    # adapter fallback. Like approvals, projectId is typed required but the
    # adapter omits it unless the connection has a project override.
    requests = []
    payload = {"job": {"jobId": "fixture-workflow-job", "futureField": True}}

    def respond(request):
        requests.append(request)
        return httpx.Response(200, json=payload)

    sdk = client_factory(respond)
    action = "reject" if indices is omit else "select"
    response = sdk.workflows.with_raw_response.user_selection(
        "fixture-workflow",
        project_id=project,
        action=action,
        node_id="fixture-node",
        workflow_job_id="fixture-workflow-job",
        selected_indices=indices,
    )
    assert json.loads(response.read()) == payload
    assert len(requests) == 1
    request = requests[0]
    assert (request.method, request.url.path) == (
        "PUT",
        "/v1/workflows/fixture-workflow/user-selection",
    )
    assert dict(request.url.params) == ({} if project is omit else {"projectId": PROJECT})
    body = {"action": action, "nodeId": "fixture-node", "workflowJobId": "fixture-workflow-job"}
    if indices is not omit:
        # Selected indices keep their order: the node output preserves it.
        body["selectedIndices"] = indices
    assert json.loads(request.content) == body


@pytest.mark.parametrize("project", [PROJECT, omit])
def test_workflow_definition_raw_wrapper_keeps_step_links(client_factory, project):
    # Waiting-step projection reads the links a retrieved job's flow omits from
    # the definition: workflows.retrieve through SDKAdapter.workflow.
    requests = []
    flow = [
        {
            "id": "select1",
            "type": "user-selection",
            "inputs": [
                {
                    "name": "images",
                    "type": "file_array",
                    "min": 2,
                    "max": 2,
                    "ref": {"node": "workflow", "name": "images1"},
                }
            ],
        },
        {
            "id": "loop1",
            "type": "for-each",
            "loopBodyNodeIds": ["cutout1"],
            "inputs": [{"name": "image0", "type": "file_array", "ref": {"node": "select1"}}],
        },
        {
            "id": "cutout1",
            "type": "custom-model",
            "modelId": "fixture-model",
            "inputs": [
                {"name": "image", "type": "file", "ref": {"node": "loop1", "name": "image0"}}
            ],
        },
        {"id": "approval1", "type": "user-approval", "dependsOn": ["cutout1"]},
    ]
    payload = {
        "workflow": {
            "id": "fixture-workflow",
            "updatedAt": "2026-10-10T10:23:21.000Z",
            "flow": flow,
            "futureField": True,
        }
    }

    def respond(request):
        requests.append(request)
        return httpx.Response(200, json=payload)

    sdk = client_factory(respond)
    raw = sdk.workflows.with_raw_response.retrieve("fixture-workflow", project_id=project)
    assert json.loads(raw.read()) == payload
    assert len(requests) == 1
    assert (requests[0].method, requests[0].url.path) == ("GET", "/v1/workflows/fixture-workflow")
    assert dict(requests[0].url.params) == ({} if project is omit else {"projectId": PROJECT})
    # The projection reads the raw JSON wrapper, not the parsed model, so node
    # fields the typed flow model does not declare are kept too.
    from scenario_sdk.types.workflow_retrieve_response import WorkflowFlow

    types = typing.get_args(WorkflowFlow.model_fields["type"].annotation)
    assert {"user-selection", "for-each"} <= set(types)
    assert {"depends_on", "inputs", "loop_body_node_ids"} <= set(WorkflowFlow.model_fields)


@pytest.mark.parametrize("failure", ["timeout", 400, 409, 503])
@pytest.mark.parametrize("node", ["user-approval", "user-selection"])
def test_decisions_make_one_attempt_on_a_zero_retry_client(client_factory, node, failure):
    requests = []

    def fail(request):
        requests.append(request)
        if failure == "timeout":
            raise httpx.ReadTimeout("fixture lost response", request=request)
        return httpx.Response(
            failure, json={"error": "fixture failure"}, headers={"Retry-After": "0"}
        )

    # The adapter's client is configured with max_retries=0, as client_factory is.
    sdk = client_factory(fail)
    method = getattr(sdk.workflows.with_raw_response, node.replace("-", "_"))
    expected = APITimeoutError if failure == "timeout" else APIStatusError
    with pytest.raises(expected) as error:
        method(
            "fixture-workflow",
            project_id=omit,
            action="reject",
            node_id="n",
            workflow_job_id="j",
        )
    assert len(requests) == 1
    if failure != "timeout":
        assert error.value.status_code == failure


@pytest.mark.parametrize("operation", ["upload-create", "upload-complete", "cancel"])
@pytest.mark.parametrize("failure", ["timeout", 409, 429, 503])
def test_upload_and_cancel_failures_do_not_replay_mutations(client_factory, operation, failure):
    requests = []

    def fail(request):
        requests.append(request)
        if failure == "timeout":
            raise httpx.ReadTimeout("fixture lost response", request=request)
        return httpx.Response(
            failure, json={"error": "fixture failure"}, headers={"Retry-After": "0"}
        )

    sdk = client_factory(fail)
    expected = APITimeoutError if failure == "timeout" else APIStatusError
    with pytest.raises(expected):
        if operation == "upload-create":
            sdk.uploads.create(
                project_id=PROJECT,
                kind="image",
                file_name="reference.png",
                content_type="image/png",
                file_size=4096,
                parts=1,
            )
        elif operation == "upload-complete":
            sdk.uploads.trigger_action("fixture-upload", action="complete", project_id=PROJECT)
        else:
            sdk.jobs.trigger_action("fixture-job", action="cancel", project_id=PROJECT)
    assert len(requests) == 1


@pytest.mark.parametrize("resource", ["teams", "projects"])
def test_discovery_raw_list_contract(client_factory, resource):
    # Issue #29: 2.3.0 generates teams.list and projects.list. Their raw
    # wrappers send one GET carrying only the explicit team, as discovery needs.
    requests = []
    payload = {resource: [{"id": "fixture-id", "futureField": True}]}

    def respond(request):
        requests.append(request)
        return httpx.Response(200, json=payload)

    sdk = client_factory(respond)
    params = {} if resource == "teams" else {"teamId": "fixture-team"}
    if resource == "teams":
        response = sdk.teams.with_raw_response.list()
    else:
        response = sdk.projects.with_raw_response.list(team_id="fixture-team")
    assert json.loads(response.read()) == payload
    assert len(requests) == 1
    assert requests[0].url.path == f"/v1/{resource}"
    assert dict(requests[0].url.params) == params


@pytest.mark.parametrize("dry_run", ["true", omit])
def test_prompt_public_raw_response_preserves_aliases_scope_and_quote(client_factory, dry_run):
    requests = []
    raw = (
        b'{"creativeUnitsCost":0.10000000000000001}'
        if dry_run == "true"
        else b'{"job":{"jobId":"prompt-job"},"prompts":["fixture"]}'
    )
    sdk = client_factory(
        lambda request: (
            requests.append(request)
            or httpx.Response(269 if dry_run == "true" else 200, content=raw)
        )
    )
    result = sdk.generate.with_raw_response.prompt(
        mode="contextual-v2",
        model_id="model",
        num_results=1,
        images=["asset"],
        prompt="fixture",
        project_id=PROJECT,
        dry_run=dry_run,
    )
    assert result.read() == raw
    assert requests[0].url.path == "/v1/generate/prompt"
    assert requests[0].method == "POST"
    assert dict(requests[0].url.params) == {
        "projectId": PROJECT,
        **({"dryRun": "true"} if dry_run == "true" else {}),
    }
    assert json.loads(requests[0].content) == {
        "mode": "contextual-v2",
        "modelId": "model",
        "numResults": 1,
        "images": ["asset"],
        "prompt": "fixture",
    }


@pytest.mark.parametrize("dry_run", ["true", omit])
def test_translate_keeps_scope_and_dry_run_in_query(client_factory, dry_run):
    calls = []
    sdk = client_factory(
        lambda request: (
            calls.append(request)
            or httpx.Response(
                200, json={"job": {"jobId": "translated"}, "translation": "copper teapot"}
            )
        )
    )
    raw = sdk.generate.with_raw_response.translate(
        prompt="théière", dry_run=dry_run, project_id=PROJECT
    )
    assert json.loads(raw.read())["translation"] == "copper teapot"
    assert calls[0].url.path == "/v1/generate/translate"
    assert dict(calls[0].url.params) == {
        "projectId": PROJECT,
        **({"dryRun": "true"} if dry_run == "true" else {}),
    }
    assert json.loads(calls[0].content) == {"prompt": "théière"}


@pytest.mark.parametrize("project", [None, PROJECT])
def test_asset_original_assets_is_one_boolean_query_flag(client_factory, project):
    # SDK 2.2.0 assets.retrieve(original_assets=True): "returns the original
    # asset without transformation". The adapter sends it only for downloads.
    requests = []

    def respond(request):
        requests.append(request)
        return httpx.Response(200, json={"asset": {"id": "fixture-panorama"}})

    sdk = client_factory(respond)
    scope = {} if project is None else {"project_id": project}
    sdk.assets.with_raw_response.retrieve("fixture-panorama", original_assets=True, **scope)
    sdk.assets.with_raw_response.retrieve("fixture-panorama", original_assets=False, **scope)
    assert [(r.method, r.url.path, r.content) for r in requests] == [
        ("GET", "/v1/assets/fixture-panorama", b"")
    ] * 2
    projected = {} if project is None else {"projectId": project}
    assert [dict(r.url.params) for r in requests] == [
        {"originalAssets": "true", **projected},
        {"originalAssets": "false", **projected},
    ]


def test_asset_raw_response_preserves_texture_role_separately_from_mime(client_factory):
    fixture = {
        "asset": {
            "id": "fixture-texture",
            "mimeType": "image/png",
            "metadata": {"type": "texture-normal", "kind": "image"},
            "properties": {"size": 123},
        }
    }
    requests = []

    def respond(request):
        requests.append(request)
        return httpx.Response(200, json=fixture)

    sdk = client_factory(respond)
    response = sdk.assets.with_raw_response.retrieve("fixture-texture", project_id=PROJECT)
    assert json.loads(response.read()) == fixture
    assert len(requests) == 1
    assert (requests[0].method, requests[0].url.path) == ("GET", "/v1/assets/fixture-texture")
    assert dict(requests[0].url.params) == {"projectId": PROJECT}


@pytest.mark.parametrize("original", ["image/aces", "image/x-exr"])
def test_asset_raw_response_preserves_declared_hdr_original_and_skybox_type(
    client_factory, original
):
    fixture = {
        "asset": {
            "id": "fixture-hdri",
            "status": "success",
            "kind": "image-hdr",
            "mimeType": "image/jpeg",
            "metadata": {"type": "skybox-hdri", "kind": "image-hdr"},
            "properties": {"size": 123},
            "url": "https://cdn.example.invalid/preview?signed=fixture",
            "originalFileUrl": "https://cdn.example.invalid/original?signed=fixture",
            "originalMimeType": original,
        }
    }
    requests = []

    def respond(request):
        requests.append(request)
        return httpx.Response(200, json=fixture)

    sdk = client_factory(respond)
    response = sdk.assets.with_raw_response.retrieve("fixture-hdri", project_id=PROJECT)
    assert json.loads(response.read()) == fixture
    typed = response.parse().asset
    assert (typed.mime_type, typed.original_mime_type) == ("image/jpeg", original)
    assert typed.original_file_url == fixture["asset"]["originalFileUrl"]
    assert typed.metadata.type == "skybox-hdri"
    assert len(requests) == 1
    assert (requests[0].method, requests[0].url.path) == ("GET", "/v1/assets/fixture-hdri")
    assert dict(requests[0].url.params) == {"projectId": PROJECT}


def test_model_get_bulk_raw_wrapper_keeps_ids_in_body_and_scope_in_query(client_factory):
    # models.get_bulk is a generated SDK 2.2.0 method; no raw API fallback is needed.
    fixture = {
        "models": [
            {
                "id": "fixture-base",
                "privacy": "public",
                "type": "custom",
                "uiConfig": {
                    "lorasComponent": {
                        "label": "LoRAs",
                        "modelInput": "loras",
                        "scaleInput": "lorasScale",
                    }
                },
                "futureField": {"retain": True},
            }
        ],
        "futureWrapperField": 1,
    }
    raw = json.dumps(fixture).encode()
    requests = []

    def respond(request):
        requests.append(request)
        return httpx.Response(200, content=raw)

    sdk = client_factory(respond)
    response = sdk.models.with_raw_response.get_bulk(
        model_ids=["fixture-base", "fixture-lora"], project_id=PROJECT
    )
    assert response.read() == raw
    assert len(requests) == 1
    request = requests[0]
    assert (request.method, request.url.path) == ("POST", "/v1/models/get-bulk")
    assert dict(request.url.params) == {"projectId": PROJECT}
    assert json.loads(request.content) == {"modelIds": ["fixture-base", "fixture-lora"]}
    parsed = sdk.models.get_bulk(model_ids=["fixture-base"])
    component = parsed.models[0].ui_config.loras_component
    assert (component.api_model_input, component.scale_input) == ("loras", "lorasScale")
    assert "projectId" not in requests[1].url.params


def test_private_model_list_keeps_trained_filter_scope_and_cursor(client_factory):
    requests = []

    def respond(request):
        requests.append(request)
        return httpx.Response(
            200,
            json={
                "models": [{"id": "fixture-lora", "type": "flux.1-lora", "privacy": "private"}],
                "nextPaginationToken": "next+/=",
            },
        )

    sdk = client_factory(respond)
    response = sdk.models.with_raw_response.list(
        privacy="private",
        status="trained",
        page_size=100,
        pagination_token="cursor+/=",
        project_id=PROJECT,
    )
    assert json.loads(response.read())["nextPaginationToken"] == "next+/="
    assert len(requests) == 1
    assert (requests[0].method, requests[0].url.path) == ("GET", "/v1/models")
    assert dict(requests[0].url.params) == {
        "privacy": "private",
        "status": "trained",
        "pageSize": "100",
        "paginationToken": "cursor+/=",
        "projectId": PROJECT,
    }


@pytest.mark.parametrize("status", [403, 404])
def test_model_retrieve_denial_is_one_status_error(client_factory, status):
    # The adapter maps these statuses to AdapterUnavailable without retrying.
    requests = []

    def respond(request):
        requests.append(request)
        return httpx.Response(status, json={"message": "fixture denial"})

    sdk = client_factory(respond)
    with pytest.raises(APIStatusError) as error:
        sdk.models.with_raw_response.retrieve("fixture-model", project_id=PROJECT)
    assert error.value.status_code == status
    assert len(requests) == 1


def _collection_record(**changes):
    return {
        "id": "fixture-collection",
        "name": "Hero props",
        "assetCount": 2,
        "itemCount": 2,
        "modelCount": 0,
        "ownerId": PROJECT,
        "createdAt": "2026-01-01T00:00:00Z",
        "updatedAt": "2026-01-01T00:00:00Z",
        "futureField": {"retain": True},
        **changes,
    }


@pytest.mark.parametrize("operation,method", [("add", "PUT"), ("remove", "DELETE")])
def test_collection_membership_sends_asset_ids_as_json_body(client_factory, operation, method):
    # Removal relies on a JSON body on DELETE. This proves SDK serialization
    # only; whether the production edge preserves that body is a live check.
    requests = []
    fixture = {"collection": _collection_record()}

    def respond(request):
        requests.append(request)
        return httpx.Response(200, json=fixture)

    sdk = client_factory(respond)
    write = getattr(sdk.collections.with_raw_response.assets, operation)
    raw = write("fixture-collection", asset_ids=["fixture-a", "fixture-b"], project_id=PROJECT)
    assert json.loads(raw.read()) == fixture
    assert len(requests) == 1
    request = requests[0]
    assert (request.method, request.url.path) == (
        method,
        "/v1/collections/fixture-collection/assets",
    )
    assert dict(request.url.params) == {"projectId": PROJECT}
    assert request.headers["Content-Type"] == "application/json"
    assert json.loads(request.content) == {"assetIds": ["fixture-a", "fixture-b"]}


@pytest.mark.parametrize(
    "content,body",
    [
        (b'{"reason": "fixture reason"}', {"reason": "fixture reason"}),
        (b"fixture reason", "fixture reason"),
    ],
    ids=["json", "text"],
)
def test_collection_add_refusal_keeps_the_decoded_body_once(client_factory, content, body):
    # The adapter types one add refusal by its JSON reason. SDK 2.2.0 exposes
    # the decoded JSON (or the raw text) as APIStatusError.body, without retry.
    requests = []

    def refuse(request):
        requests.append(request)
        return httpx.Response(400, content=content, headers={"x-should-retry": "true"})

    sdk = client_factory(refuse)
    with pytest.raises(APIStatusError) as error:
        sdk.collections.with_raw_response.assets.add(
            "fixture-collection", asset_ids=["fixture-a"], project_id=PROJECT
        )
    assert error.value.status_code == 400
    assert error.value.body == body
    assert len(requests) == 1


def test_collection_create_sends_only_the_name_with_scope_in_query(client_factory):
    requests = []
    fixture = {"collection": _collection_record(assetCount=0, itemCount=0)}

    def respond(request):
        requests.append(request)
        return httpx.Response(200, json=fixture)

    sdk = client_factory(respond)
    raw = sdk.collections.with_raw_response.create(name="Hero props", project_id=PROJECT)
    assert json.loads(raw.read()) == fixture
    assert len(requests) == 1
    assert (requests[0].method, requests[0].url.path) == ("POST", "/v1/collections")
    assert dict(requests[0].url.params) == {"projectId": PROJECT}
    assert json.loads(requests[0].content) == {"name": "Hero props"}


def test_collection_pages_keep_scope_size_and_opaque_cursor(client_factory):
    requests = []

    def respond(request):
        requests.append(request)
        # Bound this fake service so a broken cursor cannot hang the test.
        assert len(requests) <= 3
        return httpx.Response(
            200,
            json={
                "collections": [_collection_record(id=f"fixture-collection-{len(requests)}")],
                "nextPaginationToken": "cursor+/= fixture" if len(requests) == 1 else None,
            },
        )

    sdk = client_factory(respond)
    first = sdk.collections.list(project_id=PROJECT, page_size=1)
    assert first.collections[0].id == "fixture-collection-1"
    assert first.to_dict()["collections"][0]["futureField"] == {"retain": True}
    second = first.get_next_page()
    assert not second.has_next_page()
    assert [request.method for request in requests] == ["GET", "GET"]
    assert all(request.url.path == "/v1/collections" for request in requests)
    assert dict(requests[0].url.params) == {"projectId": PROJECT, "pageSize": "1"}
    assert dict(requests[1].url.params) == {
        "projectId": PROJECT,
        "pageSize": "1",
        "paginationToken": "cursor+/= fixture",
    }
    raw = sdk.collections.with_raw_response.list(
        project_id=PROJECT, page_size=1, pagination_token="cursor+/= fixture"
    )
    assert json.loads(raw.read())["collections"][0]["id"] == "fixture-collection-3"
    assert dict(requests[2].url.params) == dict(requests[1].url.params)


@pytest.mark.parametrize(
    "changes,body",
    [
        ({"add": ["hero"]}, {"add": ["hero"], "strict": False}),
        ({"delete": ["draft"]}, {"delete": ["draft"], "strict": False}),
        (
            {"add": ["hero", "café"], "delete": ["draft"]},
            {"add": ["hero", "café"], "delete": ["draft"], "strict": False},
        ),
    ],
)
def test_asset_tags_send_explicit_non_strict_changes(client_factory, changes, body):
    requests = []
    # Non-strict updates may report empty lists for existing or absent tags.
    fixture = {"added": [], "deleted": [], "futureField": True}

    def respond(request):
        requests.append(request)
        return httpx.Response(200, json=fixture)

    sdk = client_factory(respond)
    raw = sdk.assets.with_raw_response.update_tags(
        "fixture-asset", project_id=PROJECT, strict=False, **changes
    )
    assert json.loads(raw.read()) == fixture
    assert len(requests) == 1
    assert (requests[0].method, requests[0].url.path) == ("PUT", "/v1/assets/fixture-asset/tags")
    assert dict(requests[0].url.params) == {"projectId": PROJECT}
    assert json.loads(requests[0].content) == body


def test_asset_bulk_read_keeps_ids_in_body_and_organization_fields(client_factory):
    requests = []
    fixture = {
        "assets": [
            {
                "id": "fixture-a",
                "tags": ["hero"],
                "collectionIds": ["fixture-collection"],
                "futureField": {"retain": True},
            }
        ]
    }

    def respond(request):
        requests.append(request)
        return httpx.Response(200, json=fixture)

    sdk = client_factory(respond)
    raw = sdk.assets.with_raw_response.get_bulk(
        asset_ids=["fixture-a", "fixture-missing"], project_id=PROJECT
    )
    # A synthetic partial response passes through the raw wrapper unchanged. How
    # the service answers a missing or inaccessible ID is not documented.
    assert json.loads(raw.read()) == fixture
    assert len(requests) == 1
    assert (requests[0].method, requests[0].url.path) == ("POST", "/v1/assets/get-bulk")
    assert dict(requests[0].url.params) == {"projectId": PROJECT}
    assert json.loads(requests[0].content) == {"assetIds": ["fixture-a", "fixture-missing"]}


@pytest.mark.parametrize("operation", ["add", "remove", "create", "tags"])
@pytest.mark.parametrize("failure", ["timeout", "connect", 408, 409, 429, 500, 503])
def test_organization_writes_make_one_attempt_without_idempotency_key(
    client_factory, operation, failure
):
    # These endpoints document no idempotency contract and the client sends no
    # idempotency header, so an SDK retry could apply a create twice.
    requests = []

    def fail(request):
        requests.append(request)
        if failure == "timeout":
            raise httpx.ReadTimeout("fixture lost response", request=request)
        if failure == "connect":
            raise httpx.ConnectError("fixture lost connection", request=request)
        return httpx.Response(
            failure,
            json={"error": "fixture failure"},
            headers={"Retry-After": "0", "x-should-retry": "true"},
        )

    sdk = client_factory(fail)
    expected = {"timeout": APITimeoutError, "connect": APIConnectionError}.get(
        failure, APIStatusError
    )
    with pytest.raises(expected):
        if operation in {"add", "remove"}:
            getattr(sdk.collections.assets, operation)(
                "fixture-collection", asset_ids=["fixture-a"], project_id=PROJECT
            )
        elif operation == "create":
            sdk.collections.create(name="Hero props", project_id=PROJECT)
        else:
            sdk.assets.update_tags("fixture-a", add=["hero"], strict=False, project_id=PROJECT)
    assert len(requests) == 1
    assert not any("idempotency" in name.lower() for name in requests[0].headers)


def test_asset_bulk_raw_wrapper_keeps_ids_in_body_and_preview_fields(client_factory):
    fixture = {
        "assets": [
            {
                "id": "fixture-model",
                "mimeType": "model/gltf-binary",
                "thumbnail": {"assetId": "fixture-thumbnail", "url": "https://cdn.example/t"},
                "preview": {"assetId": "fixture-turntable", "url": "https://cdn.example/p"},
                "futureField": {"retain": True},
            }
        ]
    }
    requests = []

    def respond(request):
        requests.append(request)
        return httpx.Response(200, json=fixture)

    sdk = client_factory(respond)
    response = sdk.assets.with_raw_response.get_bulk(
        asset_ids=["fixture-model", "fixture-video"], project_id=PROJECT
    )
    assert json.loads(response.read()) == fixture
    assert len(requests) == 1
    assert (requests[0].method, requests[0].url.path) == ("POST", "/v1/assets/get-bulk")
    assert dict(requests[0].url.params) == {"projectId": PROJECT}
    assert json.loads(requests[0].content) == {"assetIds": ["fixture-model", "fixture-video"]}
    parsed = sdk.assets.get_bulk(asset_ids=["fixture-model"], project_id=PROJECT).to_dict()
    assert parsed["assets"][0]["thumbnail"]["url"] == "https://cdn.example/t"
    assert parsed["assets"][0]["preview"]["assetId"] == "fixture-turntable"


def test_asset_retrieve_exposes_server_thumbnail_and_preview(client_factory):
    fixture = {
        "asset": {
            "id": "fixture-video",
            "mimeType": "video/mp4",
            "thumbnail": {"assetId": "fixture-still", "url": "https://cdn.example/still"},
            "preview": {"assetId": "fixture-light", "url": "https://cdn.example/light"},
        }
    }
    sdk = client_factory(lambda request: httpx.Response(200, json=fixture))
    raw = sdk.assets.with_raw_response.retrieve("fixture-video", project_id=PROJECT)
    assert json.loads(raw.read()) == fixture
    parsed = sdk.assets.retrieve("fixture-video", project_id=PROJECT).to_dict()["asset"]
    assert parsed["thumbnail"]["assetId"] == "fixture-still"
    assert parsed["preview"]["url"] == "https://cdn.example/light"


# Read retry allow-list (#451). SDKAdapter retries idempotent job, asset, model
# and workflow reads through the SDK's documented per-request option,
# `with_options(max_retries=READ_RETRIES)`, which keeps the SDK's jittered
# backoff and Retry-After handling. Every write, paid call, price check and
# decision stays on the zero-retry client: one attempt, whatever the failure.

ADAPTER_URL = "https://service.example.invalid/v1"
RETRYABLE_FAILURES = ["timeout", "connect", 408, 429, 500, 503]
# Each allow-listed adapter read, with the SDK request it sends.
RETRIED_READS = {
    "job": (lambda c: c.job("fixture-job"), "GET", "/v1/jobs/fixture-job"),
    "model": (lambda c: c.model("fixture-model"), "GET", "/v1/models/fixture-model"),
    "workflow": (
        lambda c: c.workflow("fixture-workflow"),
        "GET",
        "/v1/workflows/fixture-workflow",
    ),
    "asset": (lambda c: c.asset("fixture-asset"), "GET", "/v1/assets/fixture-asset"),
    "job_page": (lambda c: c.job_page(), "GET", "/v1/jobs"),
    "jobs": (lambda c: c.jobs(), "GET", "/v1/jobs"),
    "model_page": (lambda c: c.model_page(), "GET", "/v1/models"),
    "models": (lambda c: c.models(), "GET", "/v1/models"),
    "workflows": (lambda c: c.workflows(), "GET", "/v1/workflows"),
    "asset_page": (lambda c: c.asset_page(), "GET", "/v1/assets"),
    # get-bulk is a POST that only carries the requested IDs: a documented read
    # with no side effect, so a replay returns the same records.
    "models_bulk": (lambda c: c.models_bulk(["fixture-model"]), "POST", "/v1/models/get-bulk"),
    "bulk_assets": (lambda c: c.bulk_assets(["fixture-asset"]), "POST", "/v1/assets/get-bulk"),
    "asset_records": (
        lambda c: c.asset_records(["fixture-asset"]),
        "POST",
        "/v1/assets/get-bulk",
    ),
}
# One body that satisfies every allow-listed read's wrapper.
READ_BODY = {
    "job": {"jobId": "fixture-job", "status": "in-progress"},
    "model": {"id": "fixture-model"},
    "workflow": {"id": "fixture-workflow"},
    "asset": {"id": "fixture-asset"},
    "jobs": [],
    "models": [],
    "workflows": [],
    "assets": [],
}
ADAPTER_MODEL = {
    "id": "fixture-model",
    "type": "custom",
    "inputs": [{"name": "prompt", "type": "string"}],
}
# Every adapter call that writes, spends, prices or decides, and the automatic job
# status poll. Each must make one attempt only. Paid submissions first take a
# successful price check.
SINGLE_ATTEMPTS = {
    "model-estimate": lambda c: c.estimate_model(ADAPTER_MODEL, {"prompt": "fixture"}),
    "model-run": lambda c: c.submit_estimate(
        c.estimate_model(ADAPTER_MODEL, {"prompt": "fixture"}), before_send=lambda: None
    ),
    "workflow-run": lambda c: c.submit_estimate(
        c.estimate_workflow({"id": "fixture-workflow", "inputs": []}, {}),
        before_send=lambda: None,
    ),
    "prompt-run": lambda c: c.submit_estimate(
        c.estimate_prompt({"mode": "completion", "prompt": "fixture"}), before_send=lambda: None
    ),
    "translate-run": lambda c: c.submit_estimate(
        c.estimate_translate({"prompt": "fixture"}), before_send=lambda: None
    ),
    # The automatic status poll: ModelJobs schedules its retry without a worker.
    "automatic-job-poll": lambda c: c.job("fixture-job", retry=False),
    "automatic-poll-definition": lambda c: c.workflow("fixture-workflow", retry=False),
    # History page step and prompt preview reads, up to 24 and 30 per page.
    "history-row-asset": lambda c: c.asset("fixture-asset", retry=False),
    "cancel": lambda c: c.cancel_inference("fixture-job"),
    "approval": lambda c: c.workflow_decision(
        "fixture-workflow", "fixture-job", "fixture-node", "user-approval", "approve"
    ),
    "selection": lambda c: c.workflow_decision(
        "fixture-workflow", "fixture-job", "fixture-node", "user-selection", "select", [0]
    ),
    "upload-create": lambda c: c.create_upload(
        kind="image", file_name="reference.png", content_type="image/png", file_size=4, parts=1
    ),
    "upload-complete": lambda c: c.complete_upload("fixture-upload"),
    "collection-create": lambda c: c.create_collection("Hero props"),
    "collection-add": lambda c: c.add_collection_assets("fixture-collection", ["fixture-asset"]),
    "collection-remove": lambda c: c.remove_collection_assets(
        "fixture-collection", ["fixture-asset"]
    ),
    "tags": lambda c: c.update_asset_tags("fixture-asset", add=["hero"]),
}


@pytest.fixture
def retry_sleeps(monkeypatch):
    """Record the SDK's retry waits instead of sleeping; nothing else changes."""
    import time
    from types import SimpleNamespace

    import scenario_sdk._base_client as base

    sleeps = []
    monkeypatch.setattr(base, "time", SimpleNamespace(sleep=sleeps.append, time=time.time))
    return sleeps


@pytest.fixture
def adapter_factory():
    from blender_master.core.api.sdk_adapter import Credentials, SDKAdapter

    clients = []

    def create(handler):
        client = SDKAdapter(
            Credentials("selected-key", "selected-secret"),
            online=lambda: True,
            base_url=ADAPTER_URL,
            transport=httpx.MockTransport(handler),
        )
        clients.append(client)
        return client

    yield create
    for client in clients:
        client.close()


def _failing(failure, request, headers=None):
    if failure == "timeout":
        raise httpx.ReadTimeout("fixture lost response", request=request)
    if failure == "connect":
        raise httpx.ConnectError("fixture lost connection", request=request)
    return httpx.Response(failure, json={"error": "fixture failure"}, headers=headers or {})


def test_per_request_retries_leave_the_zero_retry_client_unchanged(client_factory, retry_sleeps):
    requests = []

    def respond(request):
        requests.append(request)
        return httpx.Response(503, json={"error": "fixture"}, headers={"Retry-After": "3"})

    sdk = client_factory(respond)
    reads = sdk.with_options(max_retries=2)
    assert (sdk.max_retries, reads.max_retries) == (0, 2)
    with pytest.raises(APIStatusError):
        reads.jobs.with_raw_response.retrieve("fixture-job", project_id=PROJECT)
    # One first attempt and two retries, each after the server's Retry-After.
    assert len(requests) == 3
    assert retry_sleeps == [3.0, 3.0]
    requests.clear()
    with pytest.raises(APIStatusError):
        sdk.jobs.with_raw_response.retrieve("fixture-job", project_id=PROJECT)
    assert len(requests) == 1
    assert retry_sleeps == [3.0, 3.0]


def test_per_request_retries_resend_a_bulk_read_without_an_idempotency_key(
    client_factory, retry_sleeps
):
    requests = []

    def respond(request):
        requests.append(request)
        if len(requests) == 1:
            return httpx.Response(503, json={"error": "fixture"})
        return httpx.Response(200, json={"assets": []})

    reads = client_factory(respond).with_options(max_retries=2)
    response = reads.assets.with_raw_response.get_bulk(asset_ids=["fixture-a"], project_id=PROJECT)
    assert json.loads(response.read()) == {"assets": []}
    assert [request.content for request in requests] == [requests[0].content] * 2
    assert not any("idempotency" in name.lower() for r in requests for name in r.headers)
    assert len(retry_sleeps) == 1


@pytest.mark.parametrize("failure", RETRYABLE_FAILURES)
@pytest.mark.parametrize("operation", sorted(RETRIED_READS))
def test_adapter_retries_allow_listed_reads_until_they_succeed(
    adapter_factory, retry_sleeps, operation, failure
):
    call, method, path = RETRIED_READS[operation]
    requests = []

    def respond(request):
        requests.append(request)
        if len(requests) <= 2:
            return _failing(failure, request)
        return httpx.Response(200, json=READ_BODY)

    client = adapter_factory(respond)
    call(client)
    assert len(requests) == 3
    assert {(request.method, request.url.path) for request in requests} == {(method, path)}
    # The retrying client keeps the adapter's selected credentials on every attempt.
    expected = "Basic " + base64.b64encode(b"selected-key:selected-secret").decode()
    assert {request.headers["Authorization"] for request in requests} == {expected}
    assert len(retry_sleeps) == 2


@pytest.mark.parametrize("operation", sorted(RETRIED_READS))
def test_adapter_read_retries_are_bounded_and_carry_retry_after(
    adapter_factory, retry_sleeps, operation
):
    from blender_master.core.api.sdk_adapter import READ_RETRIES, AdapterStatusError

    call = RETRIED_READS[operation][0]
    requests = []

    def respond(request):
        requests.append(request)
        return _failing(429, request, {"Retry-After": "7"})

    with pytest.raises(AdapterStatusError) as error:
        call(adapter_factory(respond))
    assert READ_RETRIES == 2
    assert len(requests) == 1 + READ_RETRIES
    assert retry_sleeps == [7.0] * READ_RETRIES
    assert (error.value.status_code, error.value.retry_after) == (429, 7.0)


@pytest.mark.parametrize("failure", ["timeout", "connect"])
def test_adapter_reports_an_unanswered_read_as_unreachable(adapter_factory, retry_sleeps, failure):
    from blender_master.core.api.sdk_adapter import AdapterStatusError, AdapterUnreachable

    requests = []

    def respond(request):
        requests.append(request)
        return _failing(failure, request)

    with pytest.raises(AdapterUnreachable) as error:
        adapter_factory(respond).job("fixture-job")
    assert not isinstance(error.value, AdapterStatusError)
    assert str(error.value) == "Could not reach Scenario"
    assert len(requests) == 3


@pytest.mark.parametrize("status", [400, 401, 403, 404])
def test_adapter_reads_do_not_retry_definite_refusals(adapter_factory, retry_sleeps, status):
    from blender_master.core.api.sdk_adapter import AdapterError

    requests = []

    def respond(request):
        requests.append(request)
        return _failing(status, request, {"Retry-After": "0"})

    with pytest.raises(AdapterError):
        adapter_factory(respond).job("fixture-job")
    assert len(requests) == 1
    assert retry_sleeps == []


@pytest.mark.parametrize("failure", RETRYABLE_FAILURES)
@pytest.mark.parametrize("operation", sorted(SINGLE_ATTEMPTS))
def test_adapter_writes_paid_calls_and_decisions_make_one_attempt(
    adapter_factory, retry_sleeps, operation, failure
):
    from blender_master.core.api.sdk_adapter import AdapterError

    sent = []

    def respond(request):
        if request.url.params.get("dryRun") == "true" and operation != "model-estimate":
            return httpx.Response(200, json={"creativeUnitsCost": 1})
        sent.append(request)
        return _failing(failure, request, {"Retry-After": "0", "x-should-retry": "true"})

    with pytest.raises(AdapterError):
        SINGLE_ATTEMPTS[operation](adapter_factory(respond))
    assert len(sent) == 1
    assert retry_sleeps == []
