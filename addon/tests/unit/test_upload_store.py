# SPDX-FileCopyrightText: 2026 Scenario Inc.
# SPDX-License-Identifier: GPL-3.0-or-later
"""Durable claims make interrupted upload mutations visible instead of replayable."""

import hashlib
import json
import os
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from threading import Barrier

import pytest

from blender_master.core.jobs.store import JobOrigin, JobScope, JobStore, StoreConflict, StoreError
from blender_master.core.jobs.upload_store import UploadIntent, UploadState, UploadStore
from blender_master.core.jobs.upload_transfers import UploadedPart


def digest(data):
    return hashlib.sha256(data).hexdigest()


@pytest.fixture
def intent():
    return UploadIntent(
        "reference-one",
        JobScope("https://service.example.invalid/v1", "account-one", "project-one", "team-one"),
        JobOrigin("file-one", "scene-one", "revision-one", "object-one"),
        "image",
        "reference.png",
        "image/png",
        5,
        digest(b"abcde"),
        3,
        (digest(b"abc"), digest(b"de")),
    )


@pytest.fixture
def store(tmp_path, intent):
    return UploadStore(tmp_path / "private" / "uploads.sqlite3", intent.scope)


def advance(store, record, state, **kwargs):
    return store.transition(
        record.intent.request_id, expected_revision=record.revision, state=state, **kwargs
    )


def uploading(store, intent):
    record = advance(store, store.create(intent), UploadState.INITIALIZING)
    return advance(store, record, UploadState.UPLOADING, upload_id="remote-one")


def send_part(store, record):
    claimed = store.claim_part(record.intent.request_id, expected_revision=record.revision)
    number = claimed.active_part
    receipt = UploadedPart(
        number, record.intent.part_bytes(number), record.intent.part_sha256[number - 1]
    )
    return store.record_part(record.intent.request_id, receipt, expected_revision=claimed.revision)


def test_reopen_retains_exact_source_scope_origin_and_receipts(store, intent):
    record = send_part(store, uploading(store, intent))
    reopened = UploadStore(store._path, intent.scope)
    assert reopened.get(intent.request_id) == record
    assert reopened.records() == (record,)
    assert record.active_part is None
    assert record.receipts == (UploadedPart(1, 3, digest(b"abc")),)
    assert record.intent.part_bytes(2) == 2
    if os.name != "nt":
        assert store._path.stat().st_mode & 0o777 == 0o600
        assert store._path.parent.stat().st_mode & 0o777 == 0o700


@pytest.mark.parametrize(
    "field,value",
    [
        ("account_id", "account-two"),
        ("project_id", "project-two"),
        ("team_id", "team-two"),
        ("service", "https://other.example.invalid/v1"),
    ],
)
def test_scopes_cannot_read_or_overwrite_each_other(store, intent, field, value):
    original = store.create(intent)
    other_scope = replace(intent.scope, **{field: value})
    other = UploadStore(store._path, other_scope)
    assert other.get(intent.request_id) is None
    assert other.records() == ()
    with pytest.raises(ValueError):
        other.create(intent)
    other.create(replace(intent, scope=other_scope))
    assert store.get(intent.request_id) == original


@pytest.mark.parametrize(
    "field,value",
    [
        ("kind", []),
        ("kind", "unknown"),
        ("file_name", "../private.png"),
        ("content_type", "image/png\r\nprivate"),
        ("file_size", True),
        ("file_size", 0),
        ("part_size", 0),
        ("part_size", 6),
        ("part_sha256", ("0" * 64,)),
        ("part_sha256", ("x" * 64, "0" * 64)),
        ("file_sha256", "x" * 64),
    ],
)
def test_invalid_source_identity_rejected_before_storage(intent, field, value):
    with pytest.raises(ValueError):
        replace(intent, **{field: value})


def test_existing_request_cannot_be_recreated_or_rebound(store, intent):
    original = store.create(intent)
    with pytest.raises(StoreConflict):
        store.create(replace(intent, file_sha256=digest(b"other")))
    assert store.get(intent.request_id) == original
    record = advance(store, original, UploadState.INITIALIZING)
    with pytest.raises(ValueError):
        advance(store, record, UploadState.UPLOADING)
    record = advance(store, record, UploadState.UPLOADING, upload_id="remote-one")
    with pytest.raises(ValueError):
        advance(store, record, UploadState.PROCESSING, upload_id="remote-two")
    assert store.get(intent.request_id) == record


def test_two_connections_can_claim_only_one_part(store, intent):
    record = uploading(store, intent)
    barrier = Barrier(2)

    def claim():
        peer = UploadStore(store._path, intent.scope)
        barrier.wait(timeout=5)
        try:
            return peer.claim_part(intent.request_id, expected_revision=record.revision)
        except StoreConflict:
            return None

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(claim) for _ in range(2)]
        results = [future.result(timeout=10) for future in futures]
    assert sum(result is not None for result in results) == 1
    assert store.get(intent.request_id).active_part == 1


@pytest.mark.parametrize("phase", ["initialize", "part", "finalize"])
def test_restart_keeps_inflight_claim_without_automatic_replay(store, intent, phase):
    if phase == "initialize":
        record = advance(store, store.create(intent), UploadState.INITIALIZING)
        uncertain = UploadState.INITIALIZATION_UNCERTAIN
    else:
        record = uploading(store, intent)
        if phase == "part":
            record = store.claim_part(intent.request_id, expected_revision=record.revision)
            uncertain = UploadState.PART_UNCERTAIN
        else:
            record = send_part(store, send_part(store, record))
            record = advance(store, record, UploadState.FINALIZING)
            uncertain = UploadState.FINALIZATION_UNCERTAIN
    reopened = UploadStore(store._path, intent.scope)
    assert reopened.get(intent.request_id) == record
    with pytest.raises(StoreConflict):
        reopened.claim_part(intent.request_id, expected_revision=record.revision)
    record = advance(reopened, record, uncertain)
    for state in (
        UploadState.PREPARED,
        UploadState.INITIALIZING,
        UploadState.UPLOADING,
        UploadState.FINALIZING,
    ):
        with pytest.raises(ValueError):
            advance(reopened, record, state)
    assert reopened.get(intent.request_id) == record


@pytest.mark.parametrize(
    "receipt",
    [
        UploadedPart(2, 2, digest(b"de")),
        UploadedPart(1, 4, digest(b"abc")),
        UploadedPart(1, 3, digest(b"bad")),
        UploadedPart(True, 3, digest(b"abc")),
    ],
)
def test_wrong_receipt_never_clears_claim(store, intent, receipt):
    record = uploading(store, intent)
    record = store.claim_part(intent.request_id, expected_revision=record.revision)
    with pytest.raises((ValueError, StoreConflict)):
        store.record_part(intent.request_id, receipt, expected_revision=record.revision)
    assert store.get(intent.request_id) == record


def test_finalization_requires_all_receipts_and_import_requires_asset(store, intent):
    record = uploading(store, intent)
    with pytest.raises(ValueError):
        advance(store, record, UploadState.FINALIZING)
    record = send_part(store, record)
    with pytest.raises(ValueError):
        advance(store, record, UploadState.FINALIZING)
    record = send_part(store, record)
    with pytest.raises(ValueError):
        store.claim_part(intent.request_id, expected_revision=record.revision)
    record = advance(store, record, UploadState.FINALIZING)
    record = advance(store, record, UploadState.PROCESSING)
    with pytest.raises(ValueError):
        advance(store, record, UploadState.IMPORTED)
    record = advance(store, record, UploadState.IMPORTED, asset_id="asset-one")
    assert record.asset_id == "asset-one"
    with pytest.raises(ValueError):
        advance(store, record, UploadState.FINALIZING)


def test_authoritative_observation_can_resolve_uncertain_part_without_replay(store, intent):
    record = uploading(store, intent)
    record = store.claim_part(intent.request_id, expected_revision=record.revision)
    record = advance(store, record, UploadState.PART_UNCERTAIN)
    record = advance(store, record, UploadState.PROCESSING)
    record = advance(store, record, UploadState.IMPORTED, asset_id="asset-one")
    assert record.receipts == ()
    assert record.active_part is None
    assert record.upload_id == "remote-one"


def test_failed_write_preserves_claim_and_sanitizes_error(store, intent):
    record = uploading(store, intent)
    record = store.claim_part(intent.request_id, expected_revision=record.revision)
    with sqlite3.connect(store._path) as connection:
        connection.execute(
            "CREATE TRIGGER reject_write BEFORE UPDATE ON uploads "
            "BEGIN SELECT RAISE(ABORT, 'private-data'); END"
        )
    with pytest.raises(StoreError) as error:
        store.record_part(
            intent.request_id, UploadedPart(1, 3, digest(b"abc")), expected_revision=record.revision
        )
    assert "private-data" not in str(error.value)
    assert store.get(intent.request_id) == record


@pytest.mark.parametrize("damage", ["missing_receipts", "revision", "scope", "state", "digest"])
def test_corrupt_record_is_preserved_for_recovery(store, intent, damage):
    store.create(intent)
    with sqlite3.connect(store._path) as connection:
        value = json.loads(connection.execute("SELECT record FROM uploads").fetchone()[0])
        if damage == "missing_receipts":
            del value["receipts"]
        elif damage == "revision":
            value["revision"] = 9
        elif damage == "scope":
            value["intent"]["scope"]["account_id"] = "other"
        elif damage == "state":
            value["state"] = "imported"
        else:
            value["intent"]["part_sha256"] = ["bad"]
        raw = json.dumps(value)
        connection.execute("UPDATE uploads SET record=?", (raw,))
    with pytest.raises(StoreError):
        store.get(intent.request_id)
    with sqlite3.connect(store._path) as connection:
        assert connection.execute("SELECT record FROM uploads").fetchone()[0] == raw


def test_foreign_database_and_future_schema_are_not_reset(tmp_path, intent):
    path = tmp_path / "foreign.sqlite3"
    with sqlite3.connect(path) as connection:
        connection.execute("CREATE TABLE unrelated (value TEXT)")
        connection.execute("INSERT INTO unrelated VALUES ('preserve')")
    with pytest.raises(StoreError):
        UploadStore(path, intent.scope)
    with sqlite3.connect(path) as connection:
        assert connection.execute("SELECT value FROM unrelated").fetchone()[0] == "preserve"
    path = tmp_path / "future.sqlite3"
    store = UploadStore(path, intent.scope)
    store.create(intent)
    with sqlite3.connect(path) as connection:
        connection.execute("PRAGMA user_version=99")
    with pytest.raises(StoreError):
        store.get(intent.request_id)
    with pytest.raises(StoreError):
        UploadStore(path, intent.scope)


@pytest.mark.parametrize("store_type", [UploadStore, JobStore])
def test_symlink_created_during_exclusive_open_does_not_reach_sqlite(
    tmp_path, intent, monkeypatch, store_type
):
    path = tmp_path / "database.sqlite3"
    target = tmp_path / "preserve.sqlite3"
    target.write_bytes(b"unrelated original bytes")
    original_open = os.open

    def swapped_open(name, flags, mode=0o777, **kwargs):
        if Path(name) == path:
            path.symlink_to(target)
        return original_open(name, flags, mode, **kwargs)

    monkeypatch.setattr(os, "open", swapped_open)
    with pytest.raises(StoreError, match="regular local file"):
        store_type(path, intent.scope)
    assert target.read_bytes() == b"unrelated original bytes"


@pytest.mark.parametrize("store_type", [UploadStore, JobStore])
def test_database_replaced_by_symlink_after_initialization_is_rejected(
    tmp_path, intent, store_type
):
    path = tmp_path / "database.sqlite3"
    database = store_type(path, intent.scope)
    saved = tmp_path / "saved.sqlite3"
    path.rename(saved)
    previous = saved.read_bytes()
    path.symlink_to(saved)
    with pytest.raises(StoreError, match="regular local file"):
        database.records()
    assert saved.read_bytes() == previous


def mesh_source(intent, *, targets=("mesh-one",)):
    from blender_master.core.jobs.mesh_source import MeshSource, MeshSourceObject

    matrix = ((1.0, 0, 0, 3.0), (0, 1.0, 0, 4.0), (0, 0, 1.0, 5.0), (0, 0, 0, 1.0))
    return MeshSource(
        intent.file_sha256,
        tuple(MeshSourceObject(target, digest(b"geometry"), matrix) for target in targets),
    )


def mesh_intent(intent, *, targets=("mesh-one",)):
    return replace(
        intent,
        kind="3d",
        content_type="model/gltf-binary",
        origin=replace(intent.origin, target_id=targets[0] if len(targets) == 1 else None),
        mesh_source=mesh_source(intent, targets=targets),
    )


def test_mesh_export_identity_survives_reopen_with_exact_coordinates(store, intent):
    original = store.create(mesh_intent(intent))
    reopened = UploadStore(store._path, intent.scope).get(intent.request_id)
    assert reopened == original
    assert reopened.intent.mesh_source.objects[0].target_id == reopened.intent.origin.target_id
    assert reopened.intent.mesh_source.objects[0].matrix_world[0][3] == 3.0


def test_multi_mesh_export_does_not_infer_a_primary_target(store, intent):
    record = store.create(mesh_intent(intent, targets=("mesh-one", "mesh-two")))
    assert record.intent.origin.target_id is None
    assert (
        len(
            UploadStore(store._path, intent.scope).get(intent.request_id).intent.mesh_source.objects
        )
        == 2
    )


@pytest.mark.parametrize("damage", ["hash", "type", "kind", "target"])
def test_mesh_source_must_match_upload_bytes_and_target(intent, damage):
    changes = {
        "hash": {"file_sha256": digest(b"different")},
        "type": {"content_type": "model/obj"},
        "kind": {"kind": "image"},
        "target": {"origin": replace(intent.origin, target_id="another-mesh")},
    }
    with pytest.raises(ValueError):
        replace(mesh_intent(intent), **changes[damage])


@pytest.mark.parametrize(
    "damage", ["duplicate", "empty", "matrix", "nan", "overflow", "convention", "animations"]
)
def test_mesh_source_metadata_rejects_invalid_contract(intent, damage):
    source = mesh_source(intent)
    with pytest.raises(ValueError):
        if damage == "duplicate":
            replace(source, objects=source.objects * 2)
        elif damage == "empty":
            replace(source, objects=())
        elif damage in {"matrix", "nan", "overflow"}:
            rows = list(source.objects[0].matrix_world)
            rows[0] = (
                (float("nan"), 0, 0, 0)
                if damage == "nan"
                else (10**1000, 0, 0, 0)
                if damage == "overflow"
                else (1, 0)
            )
            replace(source.objects[0], matrix_world=tuple(rows))
        elif damage == "convention":
            replace(source, convention="guessed-local")
        else:
            replace(source, animations=True)


def legacy_upload_database(store):
    with sqlite3.connect(store._path) as connection:
        rows = connection.execute("SELECT scope, request_id, record FROM uploads").fetchall()
        for scope, request_id, raw in rows:
            value = json.loads(raw)
            del value["intent"]["mesh_source"]
            connection.execute(
                "UPDATE uploads SET record=? WHERE scope=? AND request_id=?",
                (json.dumps(value), scope, request_id),
            )
        connection.execute("PRAGMA user_version=1")


def test_legacy_upgrade_preserves_all_scopes_and_uncertain_claims(store, intent):
    original = advance(store, store.create(intent), UploadState.INITIALIZING)
    other_scope = replace(intent.scope, account_id="other-scope")
    other_store = UploadStore(store._path, other_scope)
    other = other_store.create(replace(intent, scope=other_scope))
    legacy_upload_database(store)
    reopened = UploadStore(store._path, intent.scope)
    assert reopened.get(intent.request_id) == original
    assert UploadStore(store._path, other_scope).get(intent.request_id) == other
    assert original.intent.mesh_source is None
    with sqlite3.connect(store._path) as connection:
        assert connection.execute("PRAGMA user_version").fetchone()[0] == 2


def test_malformed_legacy_record_rolls_back_every_migration_write(store, intent):
    store.create(intent)
    store.create(replace(intent, request_id="second"))
    legacy_upload_database(store)
    with sqlite3.connect(store._path) as connection:
        connection.execute("UPDATE uploads SET revision=99 WHERE request_id='second'")
        before = connection.execute("SELECT * FROM uploads ORDER BY request_id").fetchall()
    with pytest.raises(StoreError):
        UploadStore(store._path, intent.scope)
    with sqlite3.connect(store._path) as connection:
        assert connection.execute("PRAGMA user_version").fetchone()[0] == 1
        assert connection.execute("SELECT * FROM uploads ORDER BY request_id").fetchall() == before


def test_schema_two_requires_explicit_mesh_metadata_field(store, intent):
    store.create(intent)
    with sqlite3.connect(store._path) as connection:
        value = json.loads(connection.execute("SELECT record FROM uploads").fetchone()[0])
        del value["intent"]["mesh_source"]
        connection.execute("UPDATE uploads SET record=?", (json.dumps(value),))
    with pytest.raises(StoreError):
        store.get(intent.request_id)


def imported(store, intent, asset_id):
    record = uploading(store, intent)
    for _ in intent.part_sha256:
        record = send_part(store, record)
    record = advance(store, record, UploadState.FINALIZING)
    return advance(store, record, UploadState.IMPORTED, asset_id=asset_id)


def test_selected_mesh_lookup_uses_index_and_decodes_only_matching_scope(
    store, intent, monkeypatch
):
    from blender_master.core.jobs import upload_store as module

    chosen = imported(store, mesh_intent(intent), "chosen-asset")
    for index in range(200):
        store.create(replace(intent, request_id=f"ordinary-{index}"))
    imported(store, replace(intent, request_id="ordinary-import"), "chosen-asset")
    imported(store, replace(mesh_intent(intent), request_id="other-mesh"), "other-asset")
    other_scope = replace(intent.scope, account_id="other-account")
    other = UploadStore(store._path, other_scope)
    imported(other, replace(mesh_intent(intent), scope=other_scope), "chosen-asset")
    queries, decoded = [], []
    connect, decode = sqlite3.connect, module._decode

    def traced(*args, **kwargs):
        connection = connect(*args, **kwargs)
        connection.set_trace_callback(queries.append)
        return connection

    def counted(*args, **kwargs):
        decoded.append(args[0])
        return decode(*args, **kwargs)

    monkeypatch.setattr(sqlite3, "connect", traced)
    monkeypatch.setattr(module, "_decode", counted)
    assert store.mesh_sources("chosen-asset") == (chosen,)
    assert len(decoded) == 1
    selects = [sql for sql in queries if sql.startswith("SELECT ")]
    assert len(selects) == 1
    with connect(store._path) as connection:
        plan = connection.execute("EXPLAIN QUERY PLAN " + selects[0]).fetchall()
    assert any("USING INDEX upload_mesh_asset" in row[3] for row in plan)


def other_bytes(intent):
    return replace(
        intent, file_sha256=digest(b"vwxyz"), part_sha256=(digest(b"vwx"), digest(b"yz"))
    )


def test_byte_identical_captures_of_one_asset_read_as_their_latest(store, intent, monkeypatch):
    from blender_master.core.jobs import upload_store as module

    # Scenario imports a re-upload of unchanged bytes as the same asset.
    names = ["mesh-c", "mesh-a", "mesh-e", "mesh-b", "mesh-d"]
    for name in names:
        imported(store, replace(mesh_intent(intent), request_id=name), "same-asset")
    decoded, decode = [], module._decode
    monkeypatch.setattr(module, "_decode", lambda *a, **k: decoded.append(a) or decode(*a, **k))
    matches = store.mesh_sources("same-asset")
    # Insertion order, not request ID order, names the latest capture.
    assert [record.intent.request_id for record in matches] == ["mesh-d"]
    assert len(decoded) == 1


@pytest.mark.parametrize("position", ["first", "middle", "last"])
def test_captures_of_other_bytes_for_one_asset_stay_a_conflict(store, intent, position):
    names = [f"mesh-{index}" for index in range(5)]
    different = {"first": 0, "middle": 2, "last": 4}[position]
    for index, name in enumerate(names):
        source = other_bytes(intent) if index == different else intent
        imported(store, replace(mesh_intent(source), request_id=name), "same-asset")
    matches = store.mesh_sources("same-asset")
    assert len(matches) == 2
    assert matches[0].intent.request_id == names[-1]
    assert matches[1].intent.request_id == (names[-2] if position == "last" else names[different])
    assert matches[0].intent.file_sha256 != matches[1].intent.file_sha256
    assert all(record.asset_id == "same-asset" for record in matches)


def test_adding_mesh_index_preserves_existing_schema_two_records(store, intent):
    mesh = imported(store, mesh_intent(intent), "chosen-asset")
    uncertain = uploading(store, replace(intent, request_id="uncertain"))
    uncertain = store.claim_part(uncertain.intent.request_id, expected_revision=uncertain.revision)
    uncertain = advance(store, uncertain, UploadState.PART_UNCERTAIN)
    with sqlite3.connect(store._path) as connection:
        connection.execute("DROP INDEX upload_mesh_asset")
        before = connection.execute("SELECT * FROM uploads ORDER BY request_id").fetchall()
    reopened = UploadStore(store._path, intent.scope)
    assert reopened.mesh_sources("chosen-asset") == (mesh,)
    assert reopened.get(uncertain.intent.request_id) == uncertain
    with sqlite3.connect(store._path) as connection:
        assert connection.execute("PRAGMA user_version").fetchone()[0] == 2
        assert connection.execute("SELECT * FROM uploads ORDER BY request_id").fetchall() == before


def test_indexed_mesh_lookup_rejects_inconsistent_selected_record(store, intent):
    mesh = imported(store, mesh_intent(intent), "chosen-asset")
    with sqlite3.connect(store._path) as connection:
        connection.execute(
            "UPDATE uploads SET revision=revision+1 WHERE request_id=?", (mesh.intent.request_id,)
        )
    with pytest.raises(StoreError, match="inconsistent"):
        store.mesh_sources("chosen-asset")


@pytest.mark.parametrize("same_scope", [True, False])
@pytest.mark.parametrize("existing_index", [True, False])
def test_malformed_json_stays_isolated_when_opening_and_querying_mesh_index(
    store, intent, same_scope, existing_index
):
    mesh = imported(store, mesh_intent(intent), "chosen-asset")
    damaged_scope = intent.scope if same_scope else replace(intent.scope, account_id="other")
    damaged = UploadStore(store._path, damaged_scope)
    damaged.create(replace(intent, request_id="damaged", scope=damaged_scope))
    with sqlite3.connect(store._path) as connection:
        if not existing_index:
            connection.execute("DROP INDEX upload_mesh_asset")
        connection.execute("UPDATE uploads SET record='{' WHERE request_id='damaged'")
        before = connection.execute("SELECT * FROM uploads ORDER BY request_id").fetchall()
    reopened = UploadStore(store._path, intent.scope)
    assert reopened.get(mesh.intent.request_id) == mesh
    assert reopened.mesh_sources("chosen-asset") == (mesh,)
    assert reopened.mesh_sources("absent-asset") == ()
    damaged = UploadStore(store._path, damaged_scope)
    with pytest.raises(StoreError, match="Stored upload is invalid"):
        damaged.get("damaged")
    with sqlite3.connect(store._path) as connection:
        assert connection.execute("SELECT * FROM uploads ORDER BY request_id").fetchall() == before
    fresh = reopened.create(replace(intent, request_id="fresh"))
    assert reopened.get("fresh") == fresh


def test_missing_mesh_index_fails_instead_of_falling_back_to_a_history_scan(store):
    with sqlite3.connect(store._path) as connection:
        connection.execute("DROP INDEX upload_mesh_asset")
    with pytest.raises(StoreError):
        store.mesh_sources("chosen-asset")


def replacement_for(intent, request_id="reference-two", **changes):
    return replace(intent, request_id=request_id, **changes)


@pytest.mark.parametrize("phase", ["uploading", "partial", "claimed", "part_uncertain"])
def test_abandon_retires_uncompleted_upload_and_saves_replacement_atomically(store, intent, phase):
    record = uploading(store, intent)
    if phase == "partial":
        record = send_part(store, record)
    elif phase in {"claimed", "part_uncertain"}:
        record = store.claim_part(intent.request_id, expected_revision=record.revision)
        if phase == "part_uncertain":
            record = advance(store, record, UploadState.PART_UNCERTAIN)
    abandoned, created = store.abandon(
        intent.request_id, expected_revision=record.revision, replacement=replacement_for(intent)
    )
    assert abandoned == replace(
        record, state=UploadState.ABANDONED, active_part=None, revision=record.revision + 1
    )
    assert created.state == UploadState.PREPARED
    assert created.revision == 0
    reopened = UploadStore(store._path, intent.scope)
    assert reopened.records() == (abandoned, created)
    # Terminal: never resumed, completed, observed or abandoned again.
    for state in UploadState:
        with pytest.raises(ValueError):
            advance(reopened, abandoned, state)
    with pytest.raises(StoreConflict):
        reopened.claim_part(intent.request_id, expected_revision=abandoned.revision)
    with pytest.raises(StoreConflict):
        reopened.abandon(
            intent.request_id,
            expected_revision=abandoned.revision,
            replacement=replacement_for(intent, "reference-three"),
        )


@pytest.mark.parametrize("phase", ["prepared", "finalizing", "processing", "imported", "stale"])
def test_abandon_refuses_unstarted_completion_claimed_or_stale_records(store, intent, phase):
    record = store.create(intent)
    if phase != "prepared":
        record = advance(store, record, UploadState.INITIALIZING)
        record = advance(store, record, UploadState.UPLOADING, upload_id="remote-one")
        if phase in {"finalizing", "processing", "imported"}:
            record = send_part(store, send_part(store, record))
            record = advance(store, record, UploadState.FINALIZING)
            if phase != "finalizing":
                record = advance(store, record, UploadState.PROCESSING)
            if phase == "imported":
                record = advance(store, record, UploadState.IMPORTED, asset_id="asset-one")
    revision = record.revision + (1 if phase == "stale" else 0)
    with pytest.raises(StoreConflict):
        store.abandon(
            intent.request_id, expected_revision=revision, replacement=replacement_for(intent)
        )
    assert store.records() == (record,)


@pytest.mark.parametrize(
    "change",
    [
        {"file_sha256": digest(b"other")},
        {"file_name": "other.png"},
        {"content_type": "image/jpeg"},
        {"kind": "video"},
        {"request_id": "reference-one"},
        {"scope": "foreign"},
        {"request_id": "existing"},
    ],
)
def test_abandon_requires_a_new_same_source_replacement_and_writes_nothing_otherwise(
    store, intent, change
):
    record = uploading(store, intent)
    existing = store.create(replace(intent, request_id="existing"))
    if change == {"scope": "foreign"}:
        change = {"scope": replace(intent.scope, project_id="other-project")}
    replacement = replace(intent, **{"request_id": "reference-two", **change})
    with pytest.raises((StoreConflict, ValueError)):
        store.abandon(intent.request_id, expected_revision=record.revision, replacement=replacement)
    assert store.records() == (existing, record)


def test_abandoned_state_is_decoded_and_requires_its_remote_identity(store, intent):
    record = uploading(store, intent)
    abandoned, _ = store.abandon(
        intent.request_id, expected_revision=record.revision, replacement=replacement_for(intent)
    )
    with sqlite3.connect(store._path) as connection:
        raw = connection.execute(
            "SELECT record FROM uploads WHERE request_id=?", (intent.request_id,)
        ).fetchone()[0]
        value = json.loads(raw)
        assert value["state"] == "abandoned"
        value["upload_id"] = None
        connection.execute(
            "UPDATE uploads SET record=? WHERE request_id=?",
            (json.dumps(value), intent.request_id),
        )
    with pytest.raises(StoreError):
        store.get(intent.request_id)
