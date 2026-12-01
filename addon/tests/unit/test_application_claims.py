# SPDX-FileCopyrightText: 2026 Scenario Inc.
# SPDX-License-Identifier: GPL-3.0-or-later
"""Durable application admission and receipts, without Blender or network activity."""

import gc
import hashlib
import threading
import weakref
from concurrent.futures import ThreadPoolExecutor
from dataclasses import FrozenInstanceError, replace
from types import SimpleNamespace

import httpx
import pytest

from blender_master.core.api.sdk_adapter import Credentials, SDKAdapter
from blender_master.core.jobs.coordinator import (
    ApplicationClaim,
    ApplicationError,
    JobCoordinator,
    RecoveryAction,
)
from blender_master.core.jobs.origins import OriginRevisions
from blender_master.core.jobs.results import ResultError
from blender_master.core.jobs.store import (
    JobIntent,
    JobScope,
    JobState,
    JobStore,
    LocalApplicationState,
    ResultAsset,
    StoreConflict,
    StoreError,
)
from blender_master.core.jobs.transfers import DownloadedResult, ResultDownloader, StoragePolicy

DATA = b"locally verified application bytes"
SCOPE = JobScope("https://service.example.invalid/v1", "account", "project", "team")


@pytest.fixture
def env(tmp_path):
    origins = OriginRevisions()
    origin = origins.capture("scene", "target")
    store = JobStore(tmp_path / "jobs.sqlite3", SCOPE)
    record = store.create(
        JobIntent("request", SCOPE, origin, "model", "model", "a" * 64, "b" * 64, "1.0")
    )
    for state in (JobState.SUBMITTING, JobState.REMOTE, JobState.SUCCEEDED):
        record = store.transition(
            "request",
            expected_revision=record.revision,
            state=state,
            remote_job_id="remote" if state == JobState.REMOTE else None,
        )
    digest = hashlib.sha256(DATA).hexdigest()
    asset = ResultAsset("asset", "result.png", "image/png", len(DATA), digest)
    record = store.set_results("request", (asset,), expected_revision=record.revision)
    record = store.transition(
        "request", expected_revision=record.revision, state=JobState.DOWNLOADING
    )
    receipt = DownloadedResult(asset.name, len(DATA), digest)
    record = store.record_download("request", "asset", receipt, expected_revision=record.revision)
    ready = store.transition("request", expected_revision=record.revision, state=JobState.READY)
    root = tmp_path / "results"
    root.mkdir()
    owners = []
    requests = []

    def deny(request):
        requests.append(request)
        pytest.fail("Application admission/receipts must never contact a service")

    def owner(*, scope=SCOPE, guard=origins.guard):
        adapter = SDKAdapter(
            Credentials("fixture-key", "fixture-secret"),
            base_url=scope.service,
            account_id=scope.account_id,
            project_id=scope.project_id,
            team_id=scope.team_id,
            online=lambda: False,
            transport=httpx.MockTransport(deny),
        )
        coordinator = JobCoordinator(
            adapter,
            JobStore(tmp_path / "jobs.sqlite3", scope),
            origin_guard=guard,
            result_root=root,
            result_downloader=ResultDownloader(
                StoragePolicy(frozenset({"storage.example.invalid"})),
                online_access=lambda: False,
            ),
        )
        owners.append(coordinator)
        return coordinator

    coordinator = owner()
    # Materialize the same private scope/request layout used by result commands.
    # No transport runs: this fixture represents a previously downloaded receipt.
    from dataclasses import asdict

    from blender_master.core.jobs.store import _json

    directory = root / hashlib.sha256(_json(asdict(SCOPE)).encode()).hexdigest()
    directory /= hashlib.sha256(b"request").hexdigest()
    directory.mkdir(parents=True)
    path = directory / receipt.name
    path.write_bytes(DATA)
    yield SimpleNamespace(
        coordinator=coordinator,
        store=store,
        ready=ready,
        owner=owner,
        origins=origins,
        path=path,
        requests=requests,
    )
    for coordinator in owners:
        coordinator.close()
    assert requests == []


def verified(env, owner=None, record=None):
    return (owner or env.coordinator).verify_results(
        "request", expected_revision=(record or env.ready).revision
    )


def finished_original(env):
    claim = env.coordinator.claim_application(verified(env))
    return env.coordinator.complete_application(claim)


def local_claim(env, record, *, owner=None, destination=None, ticket=None):
    owner = owner or env.coordinator
    destination = destination or env.origins.capture("reuse-scene", "reuse-target")
    return owner.claim_local_application(
        ticket or verified(env, owner, record), destination, purpose="world", asset_ids=("asset",)
    )


@pytest.mark.parametrize("outcome", ["complete_application", "fail_application"])
def test_explicit_local_reuse_retains_generation_and_requires_fresh_verification(env, outcome):
    original = finished_original(env)
    ticket = verified(env, record=original)
    with pytest.raises(ApplicationError):
        env.coordinator.claim_application(ticket)
    claim = local_claim(env, original, ticket=ticket)
    assert claim.local_application_id == claim.record.local_applications[-1].application_id
    assert claim.paths == (env.path,)
    assert replace(claim.record, revision=original.revision, local_applications=()) == original
    assert env.coordinator.recovery_plan()[0].action == RecoveryAction.REVIEW_APPLICATION
    with pytest.raises(ApplicationError):
        local_claim(env, original, ticket=ticket)
    finished = getattr(env.coordinator, outcome)(claim)
    expected = (
        LocalApplicationState.APPLIED
        if outcome == "complete_application"
        else LocalApplicationState.FAILED
    )
    assert finished.local_applications[-1].state == expected
    assert finished.state == JobState.APPLIED
    assert env.coordinator.recovery_plan()[0].action == RecoveryAction.FINISHED
    next_claim = local_claim(env, finished)
    assert next_claim.local_application_id != claim.local_application_id
    assert next_claim.record.local_applications[:-1] == finished.local_applications


@pytest.mark.parametrize("change", ["scene", "file", "owner", "ticket", "record", "scope", "bytes"])
def test_local_reuse_rejects_stale_or_forged_context_without_mutation(env, change):
    original = finished_original(env)
    destination = env.origins.capture("reuse-scene", "reuse-target")
    ticket = verified(env, record=original)
    owner = env.coordinator
    before = original
    if change == "scene":
        env.origins.invalidate("reuse-scene")
    elif change == "file":
        env.origins.reset()
    elif change == "owner":
        owner.deactivate()
    elif change == "ticket":
        ticket = replace(ticket)
    elif change == "scope":
        owner = env.owner(scope=replace(SCOPE, project_id="different"))
    elif change == "record":
        before = local_claim(env, original).record
    else:
        env.path.write_bytes(b"changed")
        with pytest.raises(ResultError):
            verified(env, record=original)
        assert env.store.get("request") == original
        return  # Decoders must still recheck actual bytes after a prior verification.
    with pytest.raises((ApplicationError, StoreConflict)):
        local_claim(env, original, owner=owner, destination=destination, ticket=ticket)
    assert env.store.get("request") == before


def test_local_reuse_after_restart_preserves_uncertainty_and_rejects_foreign_receipts(env):
    original = finished_original(env)
    claim = local_claim(env, original)
    restarted = env.owner()
    item = restarted.recovery_plan()[0]
    assert item.action == RecoveryAction.REVIEW_APPLICATION and item.record == claim.record
    with pytest.raises(StoreConflict, match="unfinished"):
        local_claim(env, claim.record, owner=restarted)
    for forged in (claim, replace(claim)):
        with pytest.raises(ApplicationError):
            restarted.complete_application(forged)
    assert env.store.get("request") == claim.record


@pytest.mark.parametrize("after_commit", [False, True])
def test_local_claim_write_failure_consumes_verification_without_scene_authorization(
    env, monkeypatch, after_commit
):
    original = finished_original(env)
    ticket = verified(env, record=original)
    claim = env.coordinator._store.claim_local_application

    def fail(*args, **kwargs):
        if after_commit:
            claim(*args, **kwargs)
        raise StoreError("synthetic write interruption")

    monkeypatch.setattr(env.coordinator._store, "claim_local_application", fail)
    with pytest.raises(StoreError):
        local_claim(env, original, ticket=ticket)
    with pytest.raises(ApplicationError):
        local_claim(env, original, ticket=ticket)
    saved = env.store.get("request")
    assert saved.state == JobState.APPLIED
    assert len(saved.local_applications) == int(after_commit)
    assert not env.coordinator._application_claims


@pytest.mark.parametrize("after_commit", [False, True])
@pytest.mark.parametrize("outcome", ["complete_application", "fail_application"])
def test_local_receipt_retry_persists_only_the_known_outcome(
    env, monkeypatch, after_commit, outcome
):
    claim = local_claim(env, finished_original(env))
    finish = env.coordinator._store.finish_local_application

    def fail(*args, **kwargs):
        if after_commit:
            finish(*args, **kwargs)
        raise StoreError("synthetic receipt interruption")

    monkeypatch.setattr(env.coordinator._store, "finish_local_application", fail)
    with pytest.raises(StoreError):
        getattr(env.coordinator, outcome)(claim)
    opposite = "fail_application" if outcome == "complete_application" else "complete_application"
    with pytest.raises(ApplicationError, match="cannot be changed"):
        getattr(env.coordinator, opposite)(claim)
    monkeypatch.setattr(env.coordinator._store, "finish_local_application", finish)
    env.coordinator.deactivate()
    receipt = env.coordinator.retry_application_receipt(claim)
    expected = (
        LocalApplicationState.APPLIED
        if outcome == "complete_application"
        else LocalApplicationState.FAILED
    )
    assert receipt.local_applications[-1].state == expected
    assert receipt.state == JobState.APPLIED
    assert len(receipt.local_applications) == 1
    assert env.coordinator.retry_application_receipt(claim) == receipt


def test_claim_precedes_application_and_completion_is_once_only(env):
    ticket = verified(env)
    claim = env.coordinator.claim_application(ticket)
    assert isinstance(claim, ApplicationClaim)
    assert env.store.get("request") == claim.record
    assert claim.record.state == JobState.APPLYING
    assert claim.record.intent == env.ready.intent
    assert claim.paths == (env.path,)
    with pytest.raises(FrozenInstanceError):
        claim.paths = ()
    applied = env.coordinator.complete_application(claim)
    assert applied.state == JobState.APPLIED
    assert applied.results == env.ready.results
    assert env.store.get("request") == applied
    for finish in (env.coordinator.complete_application, env.coordinator.fail_application):
        with pytest.raises(ApplicationError):
            finish(claim)
    assert env.store.get("request") == applied


@pytest.mark.parametrize("kind", ["none", "copy", "paths", "record", "foreign-owner"])
def test_fabricated_or_foreign_verification_cannot_claim(env, kind):
    ticket = verified(env)
    rejected = {
        "none": None,
        "copy": replace(ticket),
        "paths": replace(ticket, paths=(env.path.parent / "unverified.png",)),
        "record": replace(ticket, record=replace(ticket.record, revision=999)),
        "foreign-owner": verified(env, env.owner()),
    }[kind]
    with pytest.raises(ApplicationError):
        env.coordinator.claim_application(rejected)
    assert env.store.get("request") == env.ready


@pytest.mark.parametrize("component", ["service", "account_id", "project_id", "team_id"])
def test_other_scope_cannot_claim_or_finish_original_ticket(env, component):
    ticket = verified(env)
    changed = "https://other.example.invalid/v1" if component == "service" else "other"
    foreign = env.owner(scope=replace(SCOPE, **{component: changed}))
    with pytest.raises(ApplicationError):
        foreign.claim_application(ticket)
    claim = env.coordinator.claim_application(ticket)
    with pytest.raises(ApplicationError):
        foreign.complete_application(claim)
    assert env.store.get("request") == claim.record


@pytest.mark.parametrize("change", ["invalidate", "reset", "deactivate", "missing-guard"])
def test_origin_and_owner_are_rechecked_at_claim(env, change):
    owner = env.owner(guard=None) if change == "missing-guard" else env.coordinator
    ticket = verified(env, owner)
    if change == "invalidate":
        env.origins.invalidate("scene")
    elif change == "reset":
        env.origins.reset()
    elif change == "deactivate":
        owner.deactivate()
    with pytest.raises(ApplicationError):
        owner.claim_application(ticket)
    assert env.store.get("request") == env.ready


def test_changed_receipt_file_cannot_issue_verification(env):
    env.path.write_bytes(b"changed bytes")
    with pytest.raises(ResultError):
        verified(env)
    assert env.store.get("request") == env.ready


def test_confirmation_after_invalidation_and_deactivation_stays_in_original_scope(env):
    claim = env.coordinator.claim_application(verified(env))
    env.origins.invalidate("scene")
    env.coordinator.close()
    applied = env.coordinator.complete_application(claim)
    assert applied.state == JobState.APPLIED
    assert applied.intent == env.ready.intent
    assert env.store.get("request") == applied


def test_confirmed_rollback_requires_fresh_verification_to_retry(env):
    ticket = verified(env)
    claim = env.coordinator.claim_application(ticket)
    failed = env.coordinator.fail_application(claim)
    assert failed.state == JobState.APPLY_FAILED
    with pytest.raises(ApplicationError):
        env.coordinator.claim_application(ticket)
    claim = env.coordinator.claim_application(verified(env, record=failed))
    assert claim.record.revision == failed.revision + 1
    assert env.coordinator.complete_application(claim).state == JobState.APPLIED


def test_failed_application_with_changed_origin_cannot_be_rebound(env):
    claim = env.coordinator.claim_application(verified(env))
    failed = env.coordinator.fail_application(claim)
    env.origins.invalidate("scene")
    env.origins.capture("scene", "target")
    ticket = verified(env, record=failed)
    with pytest.raises(ApplicationError):
        env.coordinator.claim_application(ticket)
    assert env.store.get("request") == failed


def test_restarted_job_requires_explicit_destination_and_preserves_original_intent(env):
    env.origins.reset()
    destination = env.origins.capture("destination-scene")
    owner = env.owner()
    ticket = verified(env, owner)
    with pytest.raises(ApplicationError):
        owner.claim_application(ticket)
    claim = owner.claim_recovered_application(ticket, destination)
    assert env.store.get("request") == claim.record
    assert claim.record.application_origin == destination
    assert claim.record.intent == env.ready.intent
    env.origins.invalidate("destination-scene")
    applied = owner.complete_application(claim)
    assert applied.application_origin == destination
    assert applied.intent.origin != destination
    assert applied.results == env.ready.results


@pytest.mark.parametrize("change", ["scene", "file", "owner", "ticket", "record", "destination"])
def test_recovered_application_rejects_stale_or_fabricated_approval(env, change):
    env.origins.reset()
    destination = env.origins.capture("destination")
    ticket = verified(env)
    before = env.ready
    if change == "scene":
        env.origins.invalidate("destination")
    elif change == "file":
        env.origins.reset()
    elif change == "owner":
        env.coordinator.deactivate()
    elif change == "ticket":
        ticket = replace(ticket)
    elif change == "record":
        before = env.store.transition(
            "request", expected_revision=before.revision, state=JobState.APPLYING
        )
    elif change == "destination":
        destination = None
    with pytest.raises((ApplicationError, StoreConflict)):
        env.coordinator.claim_recovered_application(ticket, destination)
    assert env.store.get("request") == before


def test_recovered_rollback_needs_fresh_verification_before_another_destination(env):
    destination = env.origins.capture("first-destination")
    ticket = verified(env)
    claim = env.coordinator.claim_recovered_application(ticket, destination)
    failed = env.coordinator.fail_application(claim)
    assert failed.application_origin == destination
    second = env.origins.capture("second-destination")
    with pytest.raises(ApplicationError):
        env.coordinator.claim_recovered_application(ticket, second)
    retried = env.coordinator.claim_recovered_application(verified(env, record=failed), second)
    assert retried.record.application_origin == second
    assert retried.record.intent == env.ready.intent


@pytest.mark.parametrize("after_commit", [False, True])
def test_recovered_claim_write_failure_never_reuses_approval(env, monkeypatch, after_commit):
    destination = env.origins.capture("destination")
    ticket = verified(env)
    transition = env.coordinator._store.transition

    def fail(*args, **kwargs):
        if after_commit:
            transition(*args, **kwargs)
        raise StoreError("synthetic claim interruption")

    monkeypatch.setattr(env.coordinator._store, "transition", fail)
    with pytest.raises(StoreError):
        env.coordinator.claim_recovered_application(ticket, destination)
    with pytest.raises(ApplicationError):
        env.coordinator.claim_recovered_application(ticket, destination)
    saved = env.store.get("request")
    assert saved.application_origin == (destination if after_commit else None)
    assert saved.state == (JobState.APPLYING if after_commit else JobState.READY)


def test_competing_recovered_destinations_cannot_both_apply(env):
    owners = env.coordinator, env.owner()
    destinations = tuple(env.origins.capture(scene) for scene in ("first", "second"))
    tickets = tuple(verified(env, owner) for owner in owners)
    barrier = threading.Barrier(2)

    def claim(args):
        owner, ticket, destination = args
        barrier.wait(timeout=5)
        try:
            return owner.claim_recovered_application(ticket, destination)
        except StoreConflict:
            return None

    with ThreadPoolExecutor(max_workers=2) as pool:
        claims = list(pool.map(claim, zip(owners, tickets, destinations, strict=True)))
    successful = [claim for claim in claims if claim is not None]
    assert len(successful) == 1
    assert env.store.get("request") == successful[0].record


@pytest.mark.parametrize("finish", [False, True])
def test_recovery_preserves_interrupted_or_completed_application_without_replay(env, finish):
    claim = env.coordinator.claim_application(verified(env))
    record = env.coordinator.complete_application(claim) if finish else claim.record
    restarted = env.owner(guard=OriginRevisions().guard)
    assert restarted.recovery_plan()[0].record == record
    assert restarted.recovery_plan()[0].action == (
        RecoveryAction.FINISHED if finish else RecoveryAction.REVIEW_APPLICATION
    )
    with pytest.raises(ApplicationError):
        restarted.complete_application(claim)
    if finish:
        ticket = verified(env, restarted, record)
        with pytest.raises(ApplicationError):
            restarted.claim_application(ticket)
    else:
        with pytest.raises(StoreConflict):
            verified(env, restarted, record)
    assert env.store.get("request") == record


@pytest.mark.parametrize("error_type", [StoreError, KeyboardInterrupt])
@pytest.mark.parametrize("after_commit", [False, True])
def test_claim_write_failure_or_interruption_never_returns_authorization(
    env, monkeypatch, error_type, after_commit
):
    ticket = verified(env)
    transition = env.coordinator._store.transition

    def fail(*args, **kwargs):
        if after_commit:
            transition(*args, **kwargs)
        raise error_type("synthetic persistence interruption")

    monkeypatch.setattr(env.coordinator._store, "transition", fail)
    with pytest.raises(error_type):
        env.coordinator.claim_application(ticket)
    with pytest.raises(ApplicationError):
        env.coordinator.claim_application(ticket)
    assert env.store.get("request").state == (JobState.APPLYING if after_commit else JobState.READY)
    assert not env.coordinator._application_claims


@pytest.mark.parametrize("method", ["complete_application", "fail_application"])
@pytest.mark.parametrize("error_type", [StoreError, KeyboardInterrupt])
@pytest.mark.parametrize("after_commit", [False, True])
def test_receipt_write_failure_preserves_evidence_without_repeating_application(
    env, monkeypatch, method, error_type, after_commit
):
    claim = env.coordinator.claim_application(verified(env))
    transition = env.coordinator._store.transition

    def fail(*args, **kwargs):
        if after_commit:
            transition(*args, **kwargs)
        raise error_type("synthetic receipt persistence interruption")

    monkeypatch.setattr(env.coordinator._store, "transition", fail)
    with pytest.raises(error_type):
        getattr(env.coordinator, method)(claim)
    expected = JobState.APPLIED if method == "complete_application" else JobState.APPLY_FAILED
    assert env.store.get("request").state == (expected if after_commit else JobState.APPLYING)
    monkeypatch.setattr(env.coordinator._store, "transition", transition)
    if after_commit:
        with pytest.raises(StoreConflict):
            getattr(env.coordinator, method)(claim)
    else:
        # Retrying a failed local receipt write does not perform Blender work.
        saved = getattr(env.coordinator, method)(claim)
        assert saved.state == expected


def test_competing_owners_can_commit_only_one_application_claim(env):
    owners = env.coordinator, env.owner()
    tickets = tuple(verified(env, owner) for owner in owners)
    barrier = threading.Barrier(2)

    def claim(pair):
        owner, ticket = pair
        barrier.wait(timeout=5)
        try:
            return owner.claim_application(ticket)
        except StoreConflict as error:
            return error

    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = tuple(pool.map(claim, zip(owners, tickets, strict=True)))
    claims = [result for result in outcomes if isinstance(result, ApplicationClaim)]
    assert len(claims) == 1
    assert sum(isinstance(result, StoreConflict) for result in outcomes) == 1
    assert env.store.get("request") == claims[0].record


def test_origin_invalidation_waits_through_durable_claim_then_can_proceed(env, monkeypatch):
    ticket = verified(env)
    entered, release, attempted, invalidated = (threading.Event() for _ in range(4))
    transition = env.coordinator._store.transition

    def blocked(*args, **kwargs):
        entered.set()
        assert release.wait(5)
        return transition(*args, **kwargs)

    def invalidate():
        attempted.set()
        env.origins.invalidate("scene")
        invalidated.set()

    monkeypatch.setattr(env.coordinator._store, "transition", blocked)
    with ThreadPoolExecutor(max_workers=2) as pool:
        pending = pool.submit(env.coordinator.claim_application, ticket)
        assert entered.wait(5)
        changed = pool.submit(invalidate)
        assert attempted.wait(5)
        assert not invalidated.wait(0.05)
        release.set()
        claim = pending.result(5)
        changed.result(5)
    assert invalidated.is_set()
    assert env.store.get("request") == claim.record
    assert env.coordinator.complete_application(claim).state == JobState.APPLIED


def test_unused_tickets_and_claims_are_not_kept_alive_by_owner(env):
    ticket = verified(env)
    reference = weakref.ref(ticket)
    del ticket
    gc.collect()
    assert reference() is None
    claim = env.coordinator.claim_application(verified(env))
    reference = weakref.ref(claim)
    del claim
    gc.collect()
    assert reference() is None
    assert env.coordinator.recovery_plan()[0].record.state == JobState.APPLYING


def test_copied_or_stale_claim_cannot_report_application_outcome(env):
    claim = env.coordinator.claim_application(verified(env))
    for invalid in (None, replace(claim), replace(claim, paths=())):
        with pytest.raises(ApplicationError):
            env.coordinator.complete_application(invalid)
    changed = env.store.transition(
        "request", expected_revision=claim.record.revision, state=JobState.APPLY_FAILED
    )
    with pytest.raises(StoreConflict):
        env.coordinator.complete_application(claim)
    assert env.store.get("request") == changed


def test_retirement_during_verification_does_not_issue_a_late_application_ticket(env, monkeypatch):
    verify = env.coordinator._results.verify_ready

    def late(*args, **kwargs):
        result = verify(*args, **kwargs)
        env.coordinator.deactivate()
        return result

    monkeypatch.setattr(env.coordinator._results, "verify_ready", late)
    with pytest.raises(ResultError, match="inactive"):
        verified(env)
    assert not env.coordinator._verified_results
    assert env.store.get("request") == env.ready


@pytest.mark.parametrize("method", ["complete_application", "fail_application"])
@pytest.mark.parametrize("after_commit", [False, True])
def test_explicit_receipt_retry_reconciles_only_the_original_outcome(
    env, monkeypatch, method, after_commit
):
    owner = env.coordinator
    claim = owner.claim_application(verified(env))
    transition = owner._store.transition

    def fail(*args, **kwargs):
        if after_commit:
            transition(*args, **kwargs)
        raise StoreError("synthetic acknowledgement loss")

    monkeypatch.setattr(owner._store, "transition", fail)
    with pytest.raises(StoreError):
        getattr(owner, method)(claim)
    monkeypatch.setattr(owner._store, "transition", transition)
    owner.deactivate()
    saved = owner.retry_application_receipt(claim)
    assert saved.state == (
        JobState.APPLIED if method == "complete_application" else JobState.APPLY_FAILED
    )
    assert saved.revision == claim.record.revision + 1
    with monkeypatch.context() as patcher:
        patcher.setattr(
            owner._store, "transition", lambda *a, **kw: pytest.fail("Repeated receipt write")
        )
        assert owner.retry_application_receipt(claim) == saved
    assert env.store.get("request") == saved


def test_receipt_retry_requires_an_attempt_from_the_issuing_owner(env):
    owner = env.coordinator
    claim = owner.claim_application(verified(env))
    with pytest.raises(ApplicationError):
        owner.retry_application_receipt(claim)
    saved = owner.complete_application(claim)
    for other, token in ((owner, replace(claim)), (owner, None), (env.owner(), claim)):
        with pytest.raises(ApplicationError):
            other.retry_application_receipt(token)
    assert owner.retry_application_receipt(claim) == saved


def test_uncertain_receipt_cannot_change_its_reported_outcome(env, monkeypatch):
    owner = env.coordinator
    claim = owner.claim_application(verified(env))
    with monkeypatch.context() as patcher:

        def fail(*args, **kwargs):
            raise StoreError("synthetic write failure")

        patcher.setattr(owner._store, "transition", fail)
        with pytest.raises(StoreError):
            owner.complete_application(claim)
    with pytest.raises(ApplicationError):
        owner.fail_application(claim)
    assert env.store.get("request") == claim.record
    assert owner.retry_application_receipt(claim).state == JobState.APPLIED


@pytest.mark.parametrize("change", ["opposite", "later-revision", "results"])
def test_receipt_retry_rejects_changed_saved_evidence(env, monkeypatch, change):
    owner = env.coordinator
    claim = owner.claim_application(verified(env))
    saved = owner.fail_application(claim)
    changed = {
        "opposite": replace(saved, state=JobState.APPLIED),
        "later-revision": replace(saved, revision=saved.revision + 1),
        "results": replace(saved, results=()),
    }[change]
    monkeypatch.setattr(owner._store, "get", lambda request: changed)
    monkeypatch.setattr(
        owner._store, "transition", lambda *a, **kw: pytest.fail("Overwrote changed state")
    )
    with pytest.raises(StoreConflict):
        owner.retry_application_receipt(claim)
    assert env.store.get("request") == saved


def test_receipt_read_failure_preserves_reported_outcome(env, monkeypatch):
    owner = env.coordinator
    claim = owner.claim_application(verified(env))
    with monkeypatch.context() as patcher:

        def fail(request_id):
            raise StoreError("synthetic receipt read failure")

        patcher.setattr(owner._store, "get", fail)
        with pytest.raises(StoreError):
            owner.complete_application(claim)
    assert owner.retry_application_receipt(claim).state == JobState.APPLIED


def test_receipt_retry_evidence_does_not_retain_abandoned_claims(env):
    owner = env.coordinator
    claim = owner.claim_application(verified(env))
    saved = owner.complete_application(claim)
    reference = weakref.ref(claim)
    del claim
    gc.collect()
    assert reference() is None
    assert not owner._application_receipts
    assert env.store.get("request") == saved
