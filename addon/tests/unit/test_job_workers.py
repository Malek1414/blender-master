# SPDX-FileCopyrightText: 2026 Scenario Inc.
# SPDX-License-Identifier: GPL-3.0-or-later
"""Worker ownership, bounded admission and shutdown at the actual SDK boundary."""

import json
import socket
import threading
from concurrent.futures import CancelledError, ThreadPoolExecutor

import httpx
import pytest

from blender_master.core.api.sdk_adapter import Credentials, SDKAdapter
from blender_master.core.jobs.coordinator import (
    DuplicateRequestError,
    JobCoordinator,
    QuoteError,
    QuoteExpired,
    SubmissionUncertain,
)
from blender_master.core.jobs.store import (
    JobOrigin,
    JobScope,
    JobState,
    JobStore,
    StoreConflict,
    StoreError,
)
from blender_master.core.jobs.workers import JobWorkers, WorkerError

SCOPE = JobScope("https://service.example.invalid/v1", "account", "project")
ORIGIN = JobOrigin("file", "scene", "revision", "object")


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    def deny(*args, **kwargs):
        pytest.fail("Worker tests must not open sockets")

    monkeypatch.setattr(socket.socket, "connect", deny)
    monkeypatch.setattr(socket.socket, "connect_ex", deny)
    monkeypatch.setattr(socket, "create_connection", deny)


@pytest.fixture
def setup(tmp_path):
    owners, gates, adapters = [], [], []

    def create(*, workers=1, pending_limit=1, fail=False, quote_ttl=120, on_paid=None):
        entered, release = threading.Event(), threading.Event()
        gates.append(release)
        calls = []
        store = JobStore(tmp_path / "jobs.sqlite3", SCOPE)

        def handler(request):
            if request.url.params.get("dryRun") == "true":
                return httpx.Response(200, json={"creativeUnitsCost": 1})
            if on_paid is not None:
                on_paid()
            calls.append((request, threading.get_ident()))
            entered.set()
            assert release.wait(5), "Test did not release network fixture"
            if fail:
                raise httpx.ReadTimeout("private fixture error", request=request)
            if request.method == "GET":
                return httpx.Response(200, json={"job": {"jobId": "remote", "status": "success"}})
            return httpx.Response(200, json={"job": {"jobId": "remote"}})

        adapter = SDKAdapter(
            Credentials("key", "secret"),
            online=lambda: True,
            base_url=SCOPE.service,
            account_id=SCOPE.account_id,
            project_id=SCOPE.project_id,
            transport=httpx.MockTransport(handler),
        )
        adapters.append(adapter)
        coordinator = JobCoordinator(adapter, store, quote_ttl=quote_ttl)
        owner = JobWorkers(coordinator, workers=workers, pending_limit=pending_limit)
        owners.append(owner)

        def prepare(prompt="fixture"):
            estimate = adapter.estimate_model(
                {"id": "model", "type": "custom", "inputs": [{"name": "prompt", "type": "string"}]},
                {"prompt": prompt},
            )
            return coordinator.prepare(estimate, ORIGIN)

        return owner, coordinator, store, prepare, entered, release, calls, adapter

    yield create
    for gate in gates:
        gate.set()
    for owner in owners:
        owner.shutdown()
    for adapter in adapters:
        adapter.close()


def submit(owner, prepared, payload=None):
    return owner.submit(
        prepared,
        origin=ORIGIN,
        operation="model",
        target_id="model",
        payload=payload if payload is not None else prepared.estimate.payload,
    )


def test_bounded_queue_and_payload_snapshot(setup):
    owner, _, store, prepare, entered, release, calls, _ = setup()
    first, second, rejected = prepare(), prepare("second"), prepare("third")
    running = submit(owner, first)
    assert entered.wait(2)
    payload = {"prompt": "second"}
    queued = submit(owner, second, payload)
    payload["prompt"] = "mutated"
    with pytest.raises(WorkerError, match="full"):
        submit(owner, rejected)
    assert store.get(rejected.intent.request_id).state == JobState.PREPARED
    release.set()
    assert running.result(2).state == queued.result(2).state == JobState.REMOTE
    assert [json.loads(c[0].content)["prompt"] for c in calls] == ["fixture", "second"]
    assert all(tid != threading.get_ident() for _, tid in calls)
    assert owner.scope == SCOPE and queued.done()


def test_queued_cancellation_is_durable_and_never_spends(setup):
    owner, _, store, prepare, entered, release, calls, _ = setup()
    first, second = prepare(), prepare()
    running = submit(owner, first)
    assert entered.wait(2)
    queued = submit(owner, second)
    canceled = owner.cancel_prepared(second.intent.request_id, expected_revision=0)
    assert canceled.state == JobState.CANCELED
    release.set()
    running.result(2)
    with pytest.raises(StoreConflict):
        queued.result(2)
    assert len(calls) == 1 and store.get(second.intent.request_id) == canceled


def test_shutdown_waits_for_receipt_and_closes_once(setup, monkeypatch):
    owner, coordinator, store, prepare, entered, release, calls, adapter = setup()
    first, second = prepare(), prepare()
    running = submit(owner, first)
    assert entered.wait(2)
    queued = submit(owner, second)
    closes = []
    close = adapter.close

    def observed_close():
        closes.append(store.get(first.intent.request_id).state)
        close()

    monkeypatch.setattr(adapter, "close", observed_close)
    owner.deactivate()  # Nonblocking context switch while the old request is in flight.
    assert queued.done() and not running.done() and not closes
    with pytest.raises(CancelledError):
        queued.result()
    with pytest.raises(WorkerError, match="inactive"):
        submit(owner, second)
    with pytest.raises(QuoteError):
        coordinator.prepare(second.estimate, ORIGIN)
    with ThreadPoolExecutor(max_workers=2) as joins:
        a, b = joins.submit(owner.shutdown), joins.submit(owner.shutdown)
        assert not a.done() and not b.done()
        release.set()
        a.result(2)
        b.result(2)
    assert closes == [JobState.REMOTE]
    assert running.result().intent.origin == ORIGIN
    assert store.get(second.intent.request_id).state == JobState.PREPARED
    assert len(calls) == 1


def test_worker_failure_is_uncertain_and_does_not_kill_capacity(setup):
    owner, _, store, prepare, entered, release, calls, _ = setup(fail=True)
    # Different requests: an identical one is refused while the first is unconfirmed.
    first, second = prepare("first"), prepare("second")
    one = submit(owner, first)
    assert entered.wait(2)
    two = submit(owner, second)
    release.set()
    for task, prepared in ((one, first), (two, second)):
        with pytest.raises(SubmissionUncertain) as error:
            task.result(2)
        assert "private" not in str(error.value)
        assert store.get(prepared.intent.request_id).state == JobState.UNCERTAIN
    assert len(calls) == 2


def test_an_identical_request_queued_behind_an_unconfirmed_one_sends_nothing(setup):
    owner, _, store, prepare, entered, release, calls, _ = setup(fail=True)
    first, second = prepare(), prepare()
    one = submit(owner, first)
    assert entered.wait(2)
    two = submit(owner, second)
    release.set()
    with pytest.raises(SubmissionUncertain):
        one.result(2)
    with pytest.raises(DuplicateRequestError) as refused:
        two.result(2)
    assert refused.value.request_id == first.intent.request_id
    assert store.get(second.intent.request_id).state == JobState.PREPARED
    assert len(calls) == 1


def test_queued_quote_is_revalidated_at_dispatch(setup):
    owner, coordinator, store, prepare, entered, release, calls, _ = setup()
    first, second = prepare(), prepare()
    one = submit(owner, first)
    assert entered.wait(2)
    two = submit(owner, second)
    coordinator._clock = lambda: second.expires_at
    release.set()
    one.result(2)
    with pytest.raises(QuoteExpired, match="expired"):
        two.result(2)
    assert store.get(second.intent.request_id).state == JobState.PREPARED
    assert len(calls) == 1


def test_persistence_error_reaches_owner_without_network(setup, monkeypatch):
    owner, _, store, prepare, _, _, calls, _ = setup()
    prepared = prepare()

    def fail(*args, **kwargs):
        raise StoreError("fixture write failure")

    monkeypatch.setattr(store, "transition", fail)
    with pytest.raises(StoreError):
        submit(owner, prepared).result(2)
    assert calls == []


def test_known_id_refresh_runs_on_worker(setup):
    owner, _, store, prepare, _, release, calls, _ = setup()
    prepared = prepare()
    record = store.transition(
        prepared.intent.request_id, expected_revision=0, state=JobState.SUBMITTING
    )
    record = store.transition(
        prepared.intent.request_id,
        expected_revision=record.revision,
        state=JobState.REMOTE,
        remote_job_id="remote",
    )
    release.set()
    snapshot = owner.refresh_remote(
        record.intent.request_id, expected_revision=record.revision
    ).result(2)
    assert snapshot.record.state == JobState.SUCCEEDED
    assert calls[0][0].method == "GET" and calls[0][1] != threading.get_ident()


@pytest.mark.parametrize(
    "options",
    [
        {"workers": 0},
        {"workers": True},
        {"workers": 1.5},
        {"pending_limit": 0},
        {"pending_limit": False},
    ],
)
def test_invalid_limits_do_not_start_workers(setup, options):
    _, coordinator, _, _, _, _, _, _ = setup()
    with pytest.raises(ValueError):
        JobWorkers(coordinator, **options)


def test_worker_cannot_join_itself(setup, monkeypatch):
    owner, coordinator, _, prepare, _, _, calls, _ = setup()
    prepared = prepare()
    monkeypatch.setattr(coordinator, "submit", lambda *a, **k: owner.shutdown())
    with pytest.raises(WorkerError, match="join its own"):
        submit(owner, prepared).result(2)
    assert calls == []


def test_active_network_concurrency_is_bounded(setup):
    both_entered = threading.Barrier(3)
    owner, _, _, prepare, entered, release, calls, _ = setup(
        workers=2, pending_limit=4, on_paid=lambda: both_entered.wait(timeout=3)
    )
    first, second = prepare("first"), prepare("second")
    one, two = submit(owner, first), submit(owner, second)
    both_entered.wait(timeout=3)
    assert entered.wait(2)
    release.set()
    one.result(2)
    two.result(2)
    assert len({tid for _, tid in calls}) == 2


def test_failed_thread_start_joins_started_workers(setup, monkeypatch):
    _, coordinator, _, _, _, _, _, _ = setup()
    start = threading.Thread.start
    threads = []

    def fail_second(thread):
        threads.append(thread)
        if len(threads) == 2:
            raise RuntimeError("fixture thread exhaustion")
        start(thread)

    monkeypatch.setattr(threading.Thread, "start", fail_second)
    with pytest.raises(RuntimeError, match="exhaustion"):
        JobWorkers(coordinator, workers=2)
    assert not any(thread.is_alive() for thread in threads)


@pytest.mark.parametrize("failure_type", [KeyboardInterrupt, SystemExit, GeneratorExit])
def test_control_exception_stops_owner_without_stranding_tasks(setup, monkeypatch, failure_type):
    owner, coordinator, store, prepare, entered, release, calls, _ = setup()
    first, second = prepare(), prepare()
    failure = failure_type("fixture worker interruption")
    propagated = []
    reported = threading.Event()

    def observe(args):
        propagated.append(args.exc_value)
        reported.set()

    def interrupt(*args, **kwargs):
        entered.set()
        assert release.wait(5), "Test did not release worker fixture"
        raise failure

    monkeypatch.setattr(threading, "excepthook", observe)
    monkeypatch.setattr(coordinator, "submit", interrupt)
    running = submit(owner, first)
    assert entered.wait(2)
    queued = submit(owner, second)
    release.set()
    with pytest.raises(failure_type) as error:
        running.result(2)
    assert error.value is failure
    assert reported.wait(2), "Control exception did not escape the worker"
    assert propagated == [failure]
    with pytest.raises(CancelledError):
        queued.result(2)
    with pytest.raises(WorkerError, match="inactive"):
        submit(owner, second)
    assert calls == []
    assert store.get(second.intent.request_id).state == JobState.PREPARED
    owner.shutdown()
    assert all(not thread.is_alive() for thread in owner._threads)


def test_stopped_workers_remain_observable_when_sdk_close_fails(setup, monkeypatch):
    owner, _, _, _, _, _, _, adapter = setup()
    assert not owner.stopped
    with monkeypatch.context() as patch:

        def fail_close():
            raise RuntimeError("fixture transport close failure")

        patch.setattr(adapter, "close", fail_close)
        with pytest.raises(RuntimeError, match="transport close"):
            owner.shutdown()
    assert owner.stopped and not owner._closed
    owner.shutdown()
    assert owner._closed


def local_spec(tmp_path):
    import sys
    from pathlib import Path

    from blender_master.core.jobs.local_render import RenderSpec

    return RenderSpec(
        tmp_path.resolve(),
        Path(sys.executable).resolve(),
        (tmp_path / "worker.py").resolve(),
        "Fixture",
        "0" * 64,
        1,
        1,
        24,
        64,
        64,
        "STILL",
    )


def local_media(spec):
    from blender_master.core.jobs.local_render import RenderedMedia

    return RenderedMedia(spec.directory / "capture.png", "0" * 64, 4, "image/png", 1, 24, 64, 64)


def test_local_capture_uses_owned_pool_and_returns_bound_scope(setup, tmp_path, monkeypatch):
    from blender_master.core.jobs import local_render

    owner, _, _, _, _, _, calls, _ = setup()
    spec = local_spec(tmp_path)
    threads = []

    def render(value, *, cancel):
        assert value is spec
        threads.append(threading.current_thread())
        return local_media(value)

    monkeypatch.setattr(local_render, "render", render)
    result = owner.render_local(spec, origin=ORIGIN, source_origin=ORIGIN).result(2)
    assert result.scope == SCOPE and result.origin == result.source_origin == ORIGIN
    assert result.media == local_media(spec)
    assert threads[0] in owner._threads
    assert not calls


@pytest.mark.parametrize("retire", [False, True])
def test_local_capture_cancellation_signals_running_child(setup, tmp_path, monkeypatch, retire):
    from blender_master.core.jobs import local_render

    owner, _, _, _, _, _, calls, _ = setup()
    entered = threading.Event()

    def render(value, *, cancel):
        entered.set()
        assert cancel.wait(3)
        raise local_render.RenderCancelled("Cancelled")

    monkeypatch.setattr(local_render, "render", render)
    task = owner.render_local(local_spec(tmp_path), origin=ORIGIN, source_origin=ORIGIN)
    assert entered.wait(2)
    with pytest.raises(WorkerError, match="current local media operation"):
        owner.render_local(local_spec(tmp_path), origin=ORIGIN, source_origin=ORIGIN)
    owner.deactivate() if retire else owner.cancel_local(task)
    with pytest.raises(local_render.RenderCancelled):
        task.result(2)
    assert not calls


def test_retirement_cancels_queued_local_render_before_execution(setup, tmp_path, monkeypatch):
    from blender_master.core.jobs import local_render

    owner, _, _, prepare, entered, release, _, _ = setup()
    network = submit(owner, prepare())
    assert entered.wait(2)
    monkeypatch.setattr(local_render, "render", lambda *a, **k: pytest.fail("Queued render ran"))
    task = owner.render_local(local_spec(tmp_path), origin=ORIGIN, source_origin=ORIGIN)
    owner.deactivate()
    release.set()
    network.result(2)
    with pytest.raises(CancelledError):
        task.result(2)
    assert not owner._local_cancels


@pytest.mark.parametrize("late", [False, True])
def test_capture_origin_guard_rechecks_queued_and_finished_work(setup, tmp_path, monkeypatch, late):
    from contextlib import nullcontext

    from blender_master.core.jobs import local_render

    owner, coordinator, _, _, _, _, calls, _ = setup()
    current = [late]
    rendered = []
    coordinator._origin_guard = lambda origin: nullcontext(current[0])

    def render(value, *, cancel):
        rendered.append(value)
        current[0] = False
        return local_media(value)

    monkeypatch.setattr(local_render, "render", render)
    task = owner.render_local(local_spec(tmp_path), origin=ORIGIN, source_origin=ORIGIN)
    with pytest.raises(local_render.RenderCancelled, match="scene changed"):
        task.result(2)
    assert bool(rendered) is late
    assert not calls


def test_preview_lane_runs_beside_blocked_job_workers(setup, monkeypatch):
    owner, coordinator, _, prepare, entered, release, calls, _ = setup()
    lane_threads = []

    def preview(work, *, root, cancel, maintain):
        lane_threads.append(threading.current_thread())
        return ("batch", work, root, maintain, cancel.is_set())

    monkeypatch.setattr(coordinator, "prepare_result_previews", preview)
    running = submit(owner, prepare())
    assert entered.wait(2)
    result = owner.prepare_result_previews(["work"], root="/private-root", maintain=True).result(2)
    assert result == ("batch", ("work",), "/private-root", True, False)
    assert lane_threads[0].name == "ScenarioPreview"
    assert lane_threads[0] in owner._threads and not running.done()
    release.set()
    assert running.result(2).state == JobState.REMOTE
    assert len(calls) == 1


def test_blocked_preview_lane_never_delays_job_commands(setup, monkeypatch):
    owner, coordinator, _, _, _, _, _, _ = setup()
    started, release = threading.Event(), threading.Event()

    def preview(work, *, root, cancel, maintain):
        started.set()
        assert release.wait(5), "Test did not release the preview lane"
        return "late"

    monkeypatch.setattr(coordinator, "prepare_result_previews", preview)
    monkeypatch.setattr(
        coordinator, "refresh_remote", lambda request_id, *, expected_revision: request_id
    )
    blocked = owner.prepare_result_previews(["work"], root="/root")
    assert started.wait(2)
    assert owner.refresh_remote("request", expected_revision=1).result(2) == "request"
    assert not blocked.done()
    release.set()
    assert blocked.result(2) == "late"


def test_preview_queue_is_bounded_and_retirement_cancels_it(setup, monkeypatch):
    owner, coordinator, _, _, _, _, calls, _ = setup()
    owner.shutdown()
    owner = JobWorkers(coordinator, preview_limit=1)
    started, signals = threading.Event(), []

    def preview(work, *, root, cancel, maintain):
        signals.append(cancel)
        started.set()
        assert cancel.wait(5), "Retirement did not cancel the running preview"
        raise RuntimeError("canceled preview")

    monkeypatch.setattr(coordinator, "prepare_result_previews", preview)
    running = owner.prepare_result_previews(["first"], root="/root")
    assert started.wait(2)
    queued = owner.prepare_result_previews(["second"], root="/root")
    with pytest.raises(WorkerError, match="Preview queue is full"):
        owner.prepare_result_previews(["third"], root="/root")
    owner.deactivate()
    with pytest.raises(RuntimeError, match="canceled preview"):
        running.result(2)
    with pytest.raises(CancelledError):
        queued.result(2)
    with pytest.raises(WorkerError, match="inactive"):
        owner.prepare_result_previews(["late"], root="/root")
    owner.shutdown()
    assert owner.stopped and not owner._preview_cancels and not calls


def test_preview_idleness_covers_running_work_that_ignores_cancellation(setup, monkeypatch):
    owner, coordinator, _, _, _, _, _, _ = setup()
    started, release = threading.Event(), threading.Event()

    def preview(work, *, root, cancel, maintain):
        # Like an SDK read or socket wait, this does not watch the cancel event.
        started.set()
        assert release.wait(5), "Test did not release the preview lane"
        return "late"

    monkeypatch.setattr(coordinator, "prepare_result_previews", preview)
    assert owner.previews_idle
    task = owner.prepare_result_previews(["work"], root="/root")
    assert started.wait(2)
    owner.deactivate()
    # Retirement signals the task, but the lane stays busy until it returns.
    assert not owner.previews_idle and not task.done()
    release.set()
    assert task.result(2) == "late"
    assert owner.previews_idle
    owner.shutdown()


def test_preview_cancellation_targets_one_task(setup, monkeypatch):
    owner, coordinator, _, _, _, _, _, _ = setup()
    started = threading.Event()

    def preview(work, *, root, cancel, maintain):
        started.set()
        assert cancel.wait(5)
        return "stopped"

    monkeypatch.setattr(coordinator, "prepare_result_previews", preview)
    task = owner.prepare_result_previews(["work"], root="/root")
    assert started.wait(2)
    owner.cancel_preview(task)
    assert task.result(2) == "stopped"


def test_preview_control_exception_retires_the_owner(setup, monkeypatch):
    owner, coordinator, _, _, _, _, _, _ = setup()
    reported = threading.Event()
    monkeypatch.setattr(threading, "excepthook", lambda args: reported.set())

    def interrupt(*args, **kwargs):
        raise KeyboardInterrupt("fixture preview interruption")

    monkeypatch.setattr(coordinator, "prepare_result_previews", interrupt)
    task = owner.prepare_result_previews(["work"], root="/root")
    with pytest.raises(KeyboardInterrupt):
        task.result(2)
    assert reported.wait(2)
    with pytest.raises(WorkerError, match="inactive"):
        owner.refresh_remote("request", expected_revision=1)
    owner.shutdown()
    assert owner.stopped


def test_audio_envelope_decodes_run_on_the_preview_lane_and_can_be_canceled(setup, monkeypatch):
    owner, coordinator, _, prepare, entered, release, _, _ = setup()
    started, threads = threading.Event(), []

    def decode(request, *, root, waveform, cancel):
        threads.append(threading.current_thread())
        started.set()
        # The real command terminates its offline Blender child once signaled.
        assert cancel.wait(5), "Cancellation did not reach the decode"
        return (request, root, waveform)

    monkeypatch.setattr(coordinator, "decode_result_preview", decode)
    running = submit(owner, prepare())
    assert entered.wait(2)
    task = owner.decode_result_preview("request", root="/private-root", waveform="decoder")
    assert started.wait(2)
    assert threads[0].name == "ScenarioPreview" and not owner.previews_idle
    owner.cancel_preview(task)
    assert task.result(2) == ("request", "/private-root", "decoder")
    assert not running.done()
    release.set()
    assert running.result(2).state == JobState.REMOTE


def test_queued_organization_change_is_cancelled_unsent_by_deactivation(tmp_path):
    from organization_service import URL, OrganizationService, asset

    from blender_master.core.jobs.organization import build_request

    service = OrganizationService(assets=[asset("asset-a")])
    adapter = service.adapter()
    scope = JobScope(URL, "account", "project")
    coordinator = JobCoordinator(adapter, JobStore(tmp_path / "organization.sqlite3", scope))
    owner = JobWorkers(coordinator, workers=1, pending_limit=4)
    try:
        built = build_request(scope, "update_tags", asset_ids=["asset-a"], add_tags=["x"])
        snapshot = coordinator.organization_snapshot(built)
        entered, release = threading.Event(), threading.Event()

        def block_reads(request):
            if request.url.path == "/v1/collections":
                entered.set()
                assert release.wait(5), "Test did not release the read"

        service.gate = block_reads
        blocker = owner.collection_page(page_size=10)
        assert entered.wait(5)
        queued = owner.organize(snapshot)
        owner.deactivate()
        release.set()
        with pytest.raises(CancelledError):
            queued.result(5)
        # The in-flight read finishes, then its admission recheck refuses delivery.
        with pytest.raises(QuoteError, match="inactive"):
            blocker.result(5)
    finally:
        release.set()
        owner.shutdown()
    assert service.writes == []


# Storage transfers run on their own bounded lane (#453).


def test_transfers_run_on_their_own_lane_beside_blocked_job_workers(setup, monkeypatch):
    owner, coordinator, _, prepare, entered, release, calls, _ = setup()
    threads = []

    def download(request_id, *, expected_revision, cancel):
        threads.append(threading.current_thread())
        return (request_id, expected_revision, cancel.is_set())

    def upload(request_id, *, expected_revision):
        threads.append(threading.current_thread())
        return request_id

    monkeypatch.setattr(coordinator, "download_results", download)
    monkeypatch.setattr(coordinator, "transfer_upload_part", upload)
    running = submit(owner, prepare())
    assert entered.wait(2)
    # The only job worker is busy, yet both transfers complete.
    assert owner.download_results("request", expected_revision=3).result(2) == (
        "request",
        3,
        False,
    )
    assert owner.transfer_upload_part("upload", expected_revision=1).result(2) == "upload"
    assert all(thread.name.startswith("ScenarioTransfer") for thread in threads)
    assert all(thread in owner._threads for thread in threads) and not running.done()
    release.set()
    assert running.result(2).state == JobState.REMOTE


def test_on_demand_fetch_runs_on_the_transfer_lane_and_can_be_stopped(setup, monkeypatch):
    owner, coordinator, _, _, _, _, _, _ = setup()
    started = threading.Event()

    def fetch(request_id, *, expected_revision, asset_ids, cancel):
        started.set()
        assert cancel.wait(5), "The fetch was not stopped"
        return (request_id, expected_revision, asset_ids, threading.current_thread().name)

    monkeypatch.setattr(coordinator, "fetch_results", fetch)
    task = owner.fetch_results("request", expected_revision=3, asset_ids=["obj", "mtl"])
    assert started.wait(2)
    owner.cancel_transfer(task)
    request_id, revision, asset_ids, thread = task.result(2)
    assert (request_id, revision, asset_ids) == ("request", 3, ("obj", "mtl"))
    assert thread.startswith("ScenarioTransfer") and not owner._transfer_cancels


def test_saturated_transfer_lane_never_delays_polls_cancels_or_submissions(setup, monkeypatch):
    owner, coordinator, _, _, _, _, _, _ = setup(workers=1, pending_limit=4)
    started, release = threading.Semaphore(0), threading.Event()

    def download(request_id, *, expected_revision, cancel):
        started.release()
        assert release.wait(5), "Test did not release the transfer lane"
        return request_id

    monkeypatch.setattr(coordinator, "download_results", download)
    monkeypatch.setattr(
        coordinator, "refresh_remote", lambda request_id, *, expected_revision: "polled"
    )
    monkeypatch.setattr(
        coordinator, "cancel_remote", lambda request_id, *, expected_revision: "cancel sent"
    )
    monkeypatch.setattr(coordinator, "submit", lambda *args, **kwargs: "submitted")
    # Fill every transfer thread and the transfer queue.
    running = [owner.download_results(f"r{n}", expected_revision=1) for n in range(2)]
    for _ in running:
        assert started.acquire(timeout=2)
    queued = [owner.download_results(f"q{n}", expected_revision=1) for n in range(16)]
    with pytest.raises(WorkerError, match="Transfer queue is full"):
        owner.download_results("overflow", expected_revision=1)
    assert owner.refresh_remote("other", expected_revision=1).result(2) == "polled"
    assert owner.cancel_remote("other", expected_revision=1).result(2) == "cancel sent"
    assert (
        owner.submit(None, origin=ORIGIN, operation="model", target_id="m", payload={}).result(2)
        == "submitted"
    )
    assert not any(task.done() for task in running + queued)
    release.set()
    assert [task.result(5) for task in running + queued] == [f"r{n}" for n in range(2)] + [
        f"q{n}" for n in range(16)
    ]


def test_transfer_cancellation_targets_one_download(setup, monkeypatch):
    owner, coordinator, _, _, _, _, _, _ = setup()
    started, events = threading.Semaphore(0), {}

    def download(request_id, *, expected_revision, cancel):
        events[request_id] = cancel
        started.release()
        assert cancel.wait(5) if request_id == "stop" else not cancel.wait(0.2)
        return request_id

    monkeypatch.setattr(coordinator, "download_results", download)
    stop = owner.download_results("stop", expected_revision=1)
    keep = owner.download_results("keep", expected_revision=1)
    for _ in range(2):
        assert started.acquire(timeout=2)
    owner.cancel_transfer(stop)
    assert stop.result(2) == "stop" and keep.result(2) == "keep"
    assert events["stop"].is_set() and not events["keep"].is_set()
    assert not owner._transfer_cancels


def test_retirement_cancels_running_and_queued_transfers(setup, monkeypatch):
    owner, coordinator, _, _, _, _, calls, _ = setup()
    owner.shutdown()
    owner = JobWorkers(coordinator, transfers=1, transfer_limit=1)
    started, signals = threading.Event(), []

    def download(request_id, *, expected_revision, cancel):
        signals.append(cancel)
        started.set()
        assert cancel.wait(5), "Retirement did not cancel the running download"
        raise RuntimeError("canceled download")

    monkeypatch.setattr(coordinator, "download_results", download)
    running = owner.download_results("first", expected_revision=1)
    assert started.wait(2)
    queued = owner.download_results("second", expected_revision=1)
    with pytest.raises(WorkerError, match="Transfer queue is full"):
        owner.download_results("third", expected_revision=1)
    owner.deactivate()
    with pytest.raises(RuntimeError, match="canceled download"):
        running.result(2)
    with pytest.raises(CancelledError):
        queued.result(2)
    with pytest.raises(WorkerError, match="inactive"):
        owner.download_results("late", expected_revision=1)
    owner.shutdown()
    assert owner.stopped and not owner._transfer_cancels and len(signals) == 1 and not calls


@pytest.mark.parametrize(
    "options",
    [{"transfers": 0}, {"transfers": True}, {"transfer_limit": 0}, {"transfer_limit": 1.5}],
)
def test_invalid_transfer_lane_limits_do_not_start_workers(setup, options):
    _, coordinator, _, _, _, _, _, _ = setup()
    with pytest.raises(ValueError):
        JobWorkers(coordinator, **options)


def test_transfer_control_exception_retires_the_owner(setup, monkeypatch):
    owner, coordinator, _, _, _, _, _, _ = setup()
    reported = threading.Event()
    monkeypatch.setattr(threading, "excepthook", lambda args: reported.set())

    def interrupt(*args, **kwargs):
        raise KeyboardInterrupt("fixture transfer interruption")

    monkeypatch.setattr(coordinator, "download_results", interrupt)
    task = owner.download_results("request", expected_revision=1)
    with pytest.raises(KeyboardInterrupt):
        task.result(2)
    assert reported.wait(2)
    with pytest.raises(WorkerError, match="inactive"):
        owner.refresh_remote("request", expected_revision=1)
    owner.shutdown()
    assert owner.stopped
