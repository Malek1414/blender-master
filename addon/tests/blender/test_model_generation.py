# SPDX-FileCopyrightText: 2026 Scenario Inc.
# SPDX-License-Identifier: GPL-3.0-or-later
"""Active UI/MCP model spend boundary against the bundled SDK and real storage."""

import hashlib
import io
import json
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, replace
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock, call, patch

import bpy
import httpx
from helpers import (
    ACES_AP0,
    FIXTURES,
    animated_glb,
    draw_job_panels,
    drawn_texts,
    mcp_call,
    online_access,
    reset_scene,
    scanline_exr,
    splat_ply_bytes,
    spz_bytes,
    submodule,
    temp_credentials,
    textured_model_exports,
)

# Size fields every model_import summary adds after the import.
SIZE_FIELDS = ("root", "target_size_m", "scale", "dimensions_m", "bottom_z_m")


class ModelGenerationTests(unittest.TestCase):
    def setUp(self):
        reset_scene()
        self.runtime = submodule("blender.runtime")
        self.generation = submodule("blender.generation")
        self.tools = submodule("mcp.tools_scenario")
        self.storemod = submodule("core.jobs.store")
        self.request_error = submodule("core.api.errors").ScenarioError
        self.origin_error = submodule("blender.job_session").OriginUnavailable
        self.enterContext(patch.object(self.runtime, "state", self.runtime.RuntimeState()))
        self.enterContext(online_access(True))
        self.prefs = self.enterContext(temp_credentials())
        root = self.enterContext(tempfile.TemporaryDirectory(dir=bpy.utils.resource_path("USER")))
        self.enterContext(
            patch.object(
                self.runtime,
                "paths",
                return_value=SimpleNamespace(
                    state_dir=Path(root),
                    cache_dir=Path(root) / "cache",
                    registry_file=Path(root) / "jobs.json",
                ),
            )
        )
        self.calls, self.paid, self.sessions = [], [], []
        self.expected_project = None
        self.downloads = []
        self.remote_status = "in-progress"
        # Captured model-generation jobs report custom; only inference is cancellable.
        self.job_type = "custom"
        self.remote_progress = None  # omitted from job reads unless a test sets it
        self.remote_metadata = {}
        self.result_bytes = b""
        self.result_media_type = "image/png"
        # Optional per-asset results: asset ID -> (media type, bytes, metadata).
        self.asset_files = {}
        self.before_images = set(bpy.data.images)
        self.download_error = False
        self.cancel_calls = []
        self.status_after_cancel = "canceled"
        # Job reads to answer with HTTP 503, and a cancel action to lose with a timeout.
        self.failed_job_reads = 0
        self.lose_cancel = False
        self.lose_response = False
        self.cloud_jobs = []  # the recent-jobs listing an unconfirmed submission reads
        self.missing_jobs = set()  # job IDs whose retrieval this project cannot read
        self.dry_run_costs = {}
        self.dry_run_job = None  # a job ID a misbehaving dry run would return
        self.failed_descriptions = 0  # model reads that Scenario answers with HTTP 503
        self.entered, self.release = threading.Event(), threading.Event()
        self.release.set()
        self.model = {
            "id": "fixture-shared-image",
            "name": "Shared image",
            "type": "custom",
            "capabilities": ["txt2img"],
            "inputs": [{"name": "prompt", "type": "string", "required": True, "prompt": True}],
        }
        # A minimal record with the inputs the Flux skybox contract depends on.
        self.panorama_model = {
            "id": "model_scenario-skybox-flux",
            "name": "Skybox fixture",
            "type": "custom",
            "status": "trained",
            "capabilities": ["txt2img", "img2img"],
            "inputs": [
                {"name": "prompt", "type": "string", "required": True, "prompt": True},
                {"name": "image", "type": "file", "kind": "image"},
                {"name": "numOutputs", "type": "number", "min": 1, "max": 4, "default": 2},
            ],
        }
        self.extra_models = {}
        api = submodule("core.api.sdk_adapter")
        catalog_type, session_type = self.runtime.SDKCatalog, self.runtime.JobSession

        def respond(request):
            self.assertIsNot(threading.current_thread(), threading.main_thread())
            self.calls.append(request)
            if request.method == "GET":
                if request.url.path.endswith("/v1/jobs"):
                    # Recent cloud jobs for an unconfirmed submission; read-only.
                    return httpx.Response(200, json={"jobs": list(self.cloud_jobs)})
                if "/jobs/" in request.url.path and self.failed_job_reads:
                    self.failed_job_reads -= 1
                    # retry-after-ms keeps the SDK's own read retries quick here.
                    return httpx.Response(
                        503, json={"reason": "private outage"}, headers={"retry-after-ms": "1"}
                    )
                if "/jobs/" in request.url.path:
                    if request.url.path.rsplit("/", 1)[-1] in self.missing_jobs:
                        return httpx.Response(404, json={"error": "not found"})
                    if getattr(self, "block_cloud_read", False):
                        self.entered.set()
                        self.assertTrue(self.release.wait(5))
                    job = {
                        "jobId": request.url.path.rsplit("/", 1)[-1],
                        "status": self.remote_status,
                        "jobType": self.job_type,
                        "metadata": {
                            "input": {"modelId": getattr(self, "job_model_id", self.model["id"])},
                            "assetIds": list(
                                self.asset_files or getattr(self, "result_assets", ["result-image"])
                            ),
                        },
                    }
                    if self.remote_progress is not None:
                        job["progress"] = self.remote_progress
                    # Documented JobMetadata strings, such as a failure's error and hint.
                    job["metadata"].update(self.remote_metadata)
                    return httpx.Response(200, json={"job": job})
                if "/assets/" in request.url.path:
                    asset_id = request.url.path.rsplit("/", 1)[-1]
                    if asset_id in self.asset_files:
                        media_type, data, metadata = self.asset_files[asset_id]
                        return httpx.Response(
                            200,
                            json={
                                "asset": {
                                    "id": asset_id,
                                    "status": "success",
                                    "mimeType": media_type,
                                    "metadata": metadata,
                                    "properties": {"size": len(data)},
                                    "url": f"https://cdn.cloud.scenario.com/{asset_id}",
                                }
                            },
                        )
                    return httpx.Response(
                        200,
                        json={
                            "asset": {
                                "id": asset_id,
                                "status": "success",
                                "mimeType": getattr(self, "result_mime_types", {}).get(
                                    asset_id, self.result_media_type
                                ),
                                "metadata": getattr(self, "result_assets", {}).get(
                                    asset_id, getattr(self, "result_metadata", {})
                                ),
                                "properties": {"size": len(self.result_bytes)},
                                "url": "https://cdn.cloud.scenario.com/fixture.png",
                            }
                        },
                    )
                model_id = request.url.path.rsplit("/", 1)[-1]
                if self.failed_descriptions:
                    self.failed_descriptions -= 1
                    return httpx.Response(
                        503,
                        json={"reason": "private outage detail"},
                        headers={"retry-after-ms": "1"},
                    )
                return httpx.Response(
                    200, json={"model": self.extra_models.get(model_id, self.model)}
                )
            if "/jobs/" in request.url.path:
                self.assertEqual(json.loads(request.content), {"action": "cancel"})
                self.cancel_calls.append(request)
                if self.lose_cancel:
                    raise httpx.ReadTimeout("synthetic lost cancel", request=request)
                self.remote_status = self.status_after_cancel
                return httpx.Response(200, json={"job": {"jobId": "remote-1"}})
            if request.url.params.get("dryRun") == "true":
                if self.dry_run_job is not None:
                    job = {"jobId": self.dry_run_job, "status": "queued"}
                    return httpx.Response(200, json={"creativeUnitsCost": 1, "job": job})
                # Model run paths end with the model id; distinct forms can quote distinct costs.
                cost = self.dry_run_costs.get(
                    request.url.path.rsplit("/", 1)[-1], "0.1234567890123456789"
                )
                return httpx.Response(269, content=b'{"creativeUnitsCost":%s}' % cost.encode())
            records = self.store.records()
            self.assertTrue(any(r.state == self.storemod.JobState.SUBMITTING for r in records))
            self.assertNotIn("dryRun", request.url.params)
            self.assertEqual(request.url.params.get("projectId"), self.expected_project)
            self.paid.append(request)
            self.entered.set()
            self.assertTrue(self.release.wait(5))
            if self.lose_response:
                raise httpx.ReadTimeout("synthetic lost response", request=request)
            return httpx.Response(200, json={"job": {"jobId": f"remote-{len(self.paid)}"}})

        def adapter(credentials, **options):
            return api.SDKAdapter(credentials, transport=httpx.MockTransport(respond), **options)

        def session(*args, **options):
            value = session_type(*args, **options)
            self.sessions.append(value)
            return value

        self.enterContext(
            patch.object(
                self.runtime,
                "SDKCatalog",
                side_effect=lambda *a, **k: catalog_type(*a, adapter_factory=adapter, **k),
            )
        )
        self.enterContext(patch.object(self.runtime, "JobSession", side_effect=session))
        transfer = submodule("core.jobs.transfers")

        def connect(host, **kwargs):
            self.assertIsNot(threading.current_thread(), threading.main_thread())
            self.assertEqual(host, "cdn.cloud.scenario.com")
            if self.download_error:
                raise OSError("synthetic private transfer failure")
            response = Mock(status=200)
            body = {"data": self.result_bytes}
            body["stream"] = io.BytesIO(body["data"])

            def request(method, target, headers=None):
                # Per-asset fixtures are served by their URL path; others share one body.
                asset_id = target.split("?", 1)[0].rsplit("/", 1)[-1]
                if asset_id in self.asset_files:
                    body["data"] = self.asset_files[asset_id][1]
                    body["stream"] = io.BytesIO(body["data"])

            response.getheader.side_effect = lambda name, default=None: (
                str(len(body["data"])) if name == "Content-Length" else default
            )
            response.read1.side_effect = lambda *args: body["stream"].read1(*args)
            connection = Mock()
            connection.sock.fileno.return_value = 1
            connection.request.side_effect = request
            connection.getresponse.return_value = response
            self.downloads.append(connection)
            return connection

        self.enterContext(
            patch.object(transfer.http.client, "HTTPSConnection", side_effect=connect)
        )
        self.addCleanup(self.cleanup_jobs)
        self.store = self.runtime.ensure_job_store()
        record = submodule("core.api.catalog").ModelRecord.from_api(self.model)
        self.generation.set_catalog([record], [record])
        self.lane = bpy.context.scene.scenario.lane_state("image")
        self.lane.prompt = "a teapot"
        self.enterContext(
            patch.object(
                self.runtime, "ensure_manager", side_effect=AssertionError("Prototype manager used")
            )
        )

    def cleanup_jobs(self):
        self.release.set()
        self.runtime.state.reset()
        for session in self.sessions:
            session.shutdown()
        for image in set(bpy.data.images) - self.before_images:
            bpy.data.images.remove(image)

    def result_fixture(self):
        image = bpy.data.images.new("Pipeline fixture", width=3, height=5)
        try:
            image.pixels[:] = [0.5, 0.25, 0.125, 1.0] * 15
            image.file_format = "PNG"
            path = self.runtime.paths().state_dir / "fixture.png"
            image.filepath_raw = str(path)
            image.save()
            self.result_bytes = path.read_bytes()
        finally:
            bpy.data.images.remove(image)
        self.remote_status = "success"

    def deliver_results(self):
        owner = self.runtime.state.model_jobs
        self.settle()
        for _ in range(10):
            if not owner._commands:
                # Film and first-frame tests borrow this helper without the one below.
                ModelGenerationTests.settle_world_sizes(self)
                return
            for _, task in tuple(owner._commands.values()):
                try:
                    task.result(5)
                except Exception:
                    pass  # Assert persisted outcome and main-thread delivery below.
            self.runtime.sync_catalog_context()
        self.fail("Result pipeline did not settle")

    def settle_world_sizes(self):
        """Project the World size reads the last poll queued, so the World offer is final."""
        owner = self.runtime.state.model_jobs
        for _ in range(10):
            if owner is None or owner._world_read is None:
                return
            try:
                owner._world_read[0].result(5)
            except Exception:
                pass  # A failed read leaves sizes unknown; the poll below records that.
            owner.poll()
        self.fail("World size reads did not settle")

    def hold_world_sizes(self):
        """Forget the World sizes read so far and keep the preview lane from reading more."""
        owner = self.runtime.state.model_jobs
        self.settle_world_sizes()
        owner._world_sizes.clear()
        self.enterContext(
            patch.object(owner.session, "world_sizes", side_effect=RuntimeError("held"))
        )
        owner.poll()
        return owner

    def test_ui_and_mcp_deliver_verified_packed_results_without_another_submission(self):
        self.result_fixture()
        self.ui_quote()
        ui = self.generation.submit_generation(bpy.context, "image")
        self.deliver_results()
        mcp = self.mcp_submit(self.mcp_quote())
        self.deliver_results()
        self.assertEqual(len(self.paid), 2)
        self.assertEqual(len(self.downloads), 2)
        self.assertIsNone(ui.error)
        for reference in (ui.local_id, mcp["local_id"]):
            status = self.tools.job_status({"job_id": reference})
            self.assertEqual(status["status"], "applied", status)
            self.assertFalse(status["delivery_paused"])
            self.assertEqual(len(status["images"]), 1)
            image = bpy.data.images[status["images"][0]]
            self.assertEqual(tuple(image.size), (3, 5))
            self.assertTrue(image.use_fake_user)
            self.assertEqual(image.filepath, "")
            self.assertEqual(
                hashlib.sha256(image.packed_file.data).digest(),
                hashlib.sha256(self.result_bytes).digest(),
            )
        for connection in self.downloads:
            connection.request.assert_called_once_with(
                "GET",
                "/fixture.png",
                headers={"Accept-Encoding": "identity", "Connection": "close"},
            )

    def test_cloud_job_adoption_restarts_and_uses_explicit_download_and_application(self):
        self.result_fixture()
        before = set(bpy.data.images)
        session = self.runtime.ensure_job_session()
        task = session.adopt_cloud_job(
            "cloud-job", expected_model_id=self.model["id"], scene=bpy.context.scene
        )
        saved = task.result(5)
        self.assertIsNone(session.drain(task=task)[0].error)
        self.assertEqual(saved.intent.source, "cloud")
        self.assertIsNone(saved.intent.quote_cost)
        self.assertEqual(self.paid, [])
        self.assertEqual(self.downloads, [])
        self.assertEqual(set(bpy.data.images), before)
        self.runtime.state.reset()
        row = self.tools.list_local_jobs({})["jobs"][0]
        self.assertEqual(row["source"], "cloud")
        self.assertIsNone(row["cu_cost_exact"])
        owner = self.runtime.inspect_model_jobs()
        status = owner.status(saved.intent.request_id)
        self.assertIsNone(status["cu_cost"])
        self.assertTrue(status["delivery_paused"])
        with self.assertRaisesRegex(ValueError, "explicit destination approval"):
            self.tools.import_result({"job_id": "cloud-job"})
        owner.control(saved.intent.request_id, saved.revision, "resume")
        self.deliver_results()
        ready = owner.store.get(saved.intent.request_id)
        self.assertEqual(ready.state, self.storemod.JobState.READY)
        self.assertEqual(set(bpy.data.images), before)
        ticket = owner.prepare_image_application(
            saved.intent.request_id, ready.revision, bpy.context.scene
        )
        owner.apply_saved_images(ticket.identifier)
        self.deliver_results()
        applied = owner.store.get(saved.intent.request_id)
        self.assertEqual(applied.state, self.storemod.JobState.APPLIED)
        self.assertEqual(len(set(bpy.data.images) - before), 1)
        self.assertEqual(self.paid, [])
        self.assertTrue(all(request.method == "GET" for request in self.calls))

    def test_model_pump_replaces_stale_rows_and_retains_shared_history_stably(self):
        record = submodule("core.jobs.records").JobRecord
        rows = [
            record(
                str(index),
                "image",
                "image",
                "fixture",
                {},
                created_at=index,
                meta={"shared_job": True},
            )
            for index in range(70)
        ]
        rows[-1] = replace(rows[-1], status="running", created_at=0)
        owner = SimpleNamespace(views={row.local_id: row for row in rows}, poll=Mock())
        self.runtime.state.model_jobs = owner
        self.runtime.state.jobs_view = [
            replace(rows[-1], status="stale"),
            replace(rows[-1], status="duplicate"),
        ]
        try:
            for _ in range(3):
                self.generation.process_model_jobs()
                self.assertEqual(self.runtime.state.jobs_view, [*reversed(rows[:-1]), rows[-1]])
                self.assertIs(self.runtime.state.jobs_view[-1], rows[-1])
            # Inspection retains shared jobs without waiting for another tick.
            owner.inspect = Mock(return_value=tuple(rows))
            self.runtime.state.jobs_view.clear()
            with patch.object(self.runtime, "ensure_model_jobs", return_value=owner):
                self.runtime.inspect_model_jobs()
            self.assertEqual(self.runtime.state.jobs_view, list(reversed(rows)))
        finally:
            self.runtime.state.model_jobs = None

    def test_native_cloud_recovery_and_mcp_repeat_use_one_saved_record_without_application(self):
        self.result_fixture()
        before = set(bpy.data.images)
        self.assertEqual(
            bpy.ops.scenario.import_result(job_id="cloud-ui", model_id=self.model["id"]),
            {"FINISHED"},
        )
        owner = self.runtime.state.model_jobs
        owner.cloud_reads["cloud-ui"].task.result(5)
        self.generation.process_model_jobs()
        record = self.store.records()[0]
        self.assertEqual(record.intent.source, "cloud")
        self.assertEqual(record.state, self.storemod.JobState.SUCCEEDED)
        self.assertTrue(owner.status(record.intent.request_id)["delivery_paused"])
        self.assertIs(self.runtime.state.jobs_view[0], owner.views[record.intent.request_id])
        self.runtime.state.reset()
        deferred = self.tools.recover_cloud_job(
            {"job_id": "cloud-ui", "model_id": self.model["id"]}
        )
        result = deferred.finish(deferred.run())
        self.assertEqual(result["request_id"], record.intent.request_id)
        self.assertEqual(self.store.records(), (record,))
        self.assertEqual(set(bpy.data.images), before)
        self.assertFalse(self.downloads or self.paid)
        self.assertEqual(len(self.calls), 2)

    def test_pending_native_and_mcp_cloud_reads_share_one_worker(self):
        self.result_fixture()
        self.block_cloud_read = True
        self.release.clear()
        try:
            bpy.ops.scenario.import_result(job_id="cloud-pending", model_id=self.model["id"])
            self.assertTrue(self.entered.wait(5))
            owner = self.runtime.state.model_jobs
            item = owner.cloud_reads["cloud-pending"]
            deferred = self.tools.recover_cloud_job(
                {"job_id": "cloud-pending", "model_id": self.model["id"]}
            )
            self.assertIs(owner.cloud_reads["cloud-pending"], item)
            self.assertEqual(len(self.calls), 1)
        finally:
            self.release.set()
        result = deferred.finish(deferred.run())
        self.assertEqual(len(self.store.records()), 1)
        self.assertEqual(result["state"], "succeeded")
        self.assertFalse(self.downloads or self.paid)

    def test_cloud_recovery_operator_works_in_edit_sculpt_and_pose_modes(self):
        self.result_fixture()
        for mode in ("EDIT", "SCULPT", "POSE"):
            with self.subTest(mode=mode):
                if mode == "POSE":
                    bpy.ops.object.armature_add()
                else:
                    bpy.ops.mesh.primitive_cube_add()
                obj = bpy.context.object
                bpy.ops.object.mode_set(mode=mode)
                try:
                    before = tuple(bpy.data.objects), tuple(bpy.data.images), bpy.context.mode
                    self.assertTrue(bpy.ops.scenario.import_result.poll())
                    self.assertEqual(
                        bpy.ops.scenario.import_result(job_id=mode, model_id=self.model["id"]),
                        {"FINISHED"},
                    )
                    owner = self.runtime.state.model_jobs
                    item = owner.cloud_reads[mode]
                    item.task.result(5)
                    self.generation.process_model_jobs()
                    self.assertIs(owner.finish_cloud(item), item.record)
                    self.assertTrue(owner.status(item.record.intent.request_id)["delivery_paused"])
                    self.assertEqual(
                        (tuple(bpy.data.objects), tuple(bpy.data.images), bpy.context.mode), before
                    )
                    self.assertIs(bpy.context.object, obj)
                finally:
                    bpy.ops.object.mode_set(mode="OBJECT")
        self.assertEqual(len(self.calls), 3)
        self.assertFalse(self.downloads or self.paid)
        with online_access(False):
            self.assertFalse(bpy.ops.scenario.import_result.poll())
        with patch.object(self.runtime, "credentials", return_value=SimpleNamespace(valid=False)):
            self.assertFalse(bpy.ops.scenario.import_result.poll())

    def test_native_and_mcp_cloud_read_deliver_after_scene_switch_without_application(self):
        self.result_fixture()
        original = bpy.context.scene
        other = bpy.data.scenes.new("Other cloud reader scene")
        self.block_cloud_read = True
        self.release.clear()
        try:
            bpy.ops.scenario.import_result(job_id="cloud-switch", model_id=self.model["id"])
            self.assertTrue(self.entered.wait(5))
            deferred = self.tools.recover_cloud_job(
                {"job_id": "cloud-switch", "model_id": self.model["id"]}
            )
            owner = self.runtime.state.model_jobs
            item = owner.cloud_reads["cloud-switch"]
            bpy.context.window.scene = other
            self.runtime.sync_catalog_context()
            before = tuple(bpy.data.objects), tuple(bpy.data.images)
            self.release.set()
            deferred.run()
            self.generation.process_model_jobs()
            result = deferred.finish(None)
            self.assertEqual(result["request_id"], item.record.intent.request_id)
            self.assertEqual(item.error, "")
            self.assertTrue(owner.status(result["request_id"])["delivery_paused"])
            self.assertEqual(self.runtime.state.jobs_view[0].local_id, result["request_id"])
            self.assertEqual((tuple(bpy.data.objects), tuple(bpy.data.images)), before)
            self.assertIs(bpy.context.scene, other)
            self.assertEqual(len(self.calls), 1)
            self.assertFalse(self.downloads or self.paid)
        finally:
            self.release.set()
            bpy.context.window.scene = original
            bpy.data.scenes.remove(other)

    def test_cloud_recovery_operator_reports_pending_conflict_and_sanitizes_unexpected_errors(self):
        self.result_fixture()
        operator = submodule("blender.operators").SCENARIO_OT_import_result
        self.block_cloud_read = True
        self.release.clear()
        owner = self.runtime.ensure_model_jobs()
        try:
            item = owner.recover_cloud("cloud-conflict", self.model["id"], bpy.context.scene)
            self.assertTrue(self.entered.wait(5))
            op = SimpleNamespace(job_id="cloud-conflict", model_id="another-model", report=Mock())
            self.assertEqual(operator.execute(op, bpy.context), {"CANCELLED"})
            op.report.assert_called_once_with(
                {"ERROR"}, "This cloud job already has a different model read pending"
            )
            self.assertEqual(len(self.calls), 1)
        finally:
            self.release.set()
        item.task.result(5)
        op = SimpleNamespace(job_id="cloud-unexpected", model_id=self.model["id"], report=Mock())
        with patch.object(owner, "recover_cloud", side_effect=RuntimeError("private fixture")):
            self.assertEqual(operator.execute(op, bpy.context), {"CANCELLED"})
        op.report.assert_called_once_with(
            {"ERROR"}, "Could not inspect saved jobs or start the cloud read"
        )
        self.assertFalse(self.downloads or self.paid)

    def test_cloud_read_failure_is_sanitized_and_explicit_retry_is_read_only(self):
        self.result_fixture()
        deferred = self.tools.recover_cloud_job(
            {"job_id": "cloud-retry", "model_id": "wrong-model"}
        )
        deferred.run()
        with self.assertRaisesRegex(self.request_error, "Could not read this cloud job"):
            deferred.finish(None)
        self.assertFalse(self.store.records())
        deferred = self.tools.recover_cloud_job(
            {"job_id": "cloud-retry", "model_id": self.model["id"]}
        )
        result = deferred.finish(deferred.run())
        self.assertEqual(result["source"], "cloud")
        self.assertEqual(len(self.calls), 2)
        self.assertFalse(self.downloads or self.paid)

    def test_completed_cloud_reads_survive_cache_eviction_before_mcp_delivery(self):
        self.result_fixture()
        pending = []
        for index in range(17):
            deferred = self.tools.recover_cloud_job(
                {"job_id": f"cloud-batch-{index}", "model_id": self.model["id"]}
            )
            owner = self.runtime.state.model_jobs
            item = owner.cloud_reads[f"cloud-batch-{index}"]
            deferred.run()
            self.generation.process_model_jobs()
            pending.append((deferred, item))
        self.assertLessEqual(len(owner.cloud_reads), 16)
        self.assertNotIn("cloud-batch-0", owner.cloud_reads)
        foreign = type(owner)(owner.session, owner.store)
        with self.assertRaisesRegex(self.request_error, "context changed"):
            foreign.finish_cloud(pending[0][1])
        for index, (deferred, _) in enumerate(pending):
            result = deferred.finish(None)
            self.assertEqual(result["job_id"], f"cloud-batch-{index}")
            self.assertEqual(result["state"], "succeeded")
        self.assertEqual(len(self.store.records()), 17)
        self.assertEqual(len(self.calls), 17)
        self.assertFalse(self.downloads or self.paid)

    def test_repeated_completed_read_preserves_each_mcp_callers_result(self):
        self.result_fixture()
        calls = []
        for _ in range(2):
            deferred = self.tools.recover_cloud_job(
                {"job_id": "cloud-repeat", "model_id": self.model["id"]}
            )
            deferred.run()
            self.generation.process_model_jobs()
            calls.append(deferred)
        results = [deferred.finish(None) for deferred in calls]
        self.assertEqual(results[0], results[1])
        self.assertEqual(len(self.store.records()), 1)
        self.assertEqual(len(self.calls), 2)
        self.assertFalse(self.downloads or self.paid)

    def test_prototype_updates_keep_shared_rows_stable_and_limit_only_prototype_rows(self):
        owner = self.runtime.ensure_model_jobs()
        records = submodule("core.jobs.records").JobRecord
        handlers = submodule("blender.handlers")
        shared = [
            records(
                local_id=f"shared-{index}",
                lane="model",
                kind="model",
                model_id="fixture-model",
                body={},
                meta={"shared_job": True},
            )
            for index in range(55)
        ]
        owner.views.update((record.local_id, record) for record in shared)
        with patch.object(owner, "poll"):
            self.generation.process_model_jobs()
            for index in range(60):
                prototype = records(
                    local_id=f"prototype-{index}",
                    lane="image",
                    kind="image",
                    model_id="old",
                    body={},
                )
                handlers._on_job("job_progress", prototype)
                after_event = tuple(self.runtime.state.jobs_view)
                self.generation.process_model_jobs()
                self.assertEqual(tuple(self.runtime.state.jobs_view), after_event)
            for _ in range(5):
                self.generation.process_model_jobs()
                self.assertEqual(tuple(self.runtime.state.jobs_view), after_event)
        rows = self.runtime.state.jobs_view
        self.assertEqual(len(rows), 105)
        self.assertEqual(len({row.local_id for row in rows}), len(rows))
        self.assertEqual([row for row in rows if row.meta.get("shared_job")], shared[::-1])
        self.assertEqual(
            {row.local_id for row in rows if not row.meta.get("shared_job")},
            {f"prototype-{index}" for index in range(10, 60)},
        )
        self.assertFalse(self.calls or self.downloads or self.paid)

    def test_shared_projection_replaces_a_colliding_legacy_row_without_duplicates(self):
        owner = self.runtime.ensure_model_jobs()
        records = submodule("core.jobs.records").JobRecord
        legacy = records(local_id="same-id", lane="image", kind="image", model_id="old", body={})
        shared = replace(legacy, meta={"shared_job": True})
        self.runtime.state.jobs_view.append(legacy)
        owner.views[shared.local_id] = shared
        with patch.object(owner, "poll"):
            self.generation.process_model_jobs()
            submodule("blender.handlers")._on_job("job_progress", legacy)
            self.generation.process_model_jobs()
        self.assertEqual(len(self.runtime.state.jobs_view), 1)
        self.assertIs(self.runtime.state.jobs_view[0], shared)
        self.assertFalse(self.calls or self.downloads or self.paid)

    def test_cloud_read_completion_cannot_follow_changed_credentials(self):
        self.result_fixture()
        deferred = self.tools.recover_cloud_job(
            {"job_id": "cloud-scope", "model_id": self.model["id"]}
        )
        deferred.run()
        saved = self.store.records()
        self.assertEqual(len(saved), 1)
        self.prefs.api_secret = "different-fixture-secret"
        with self.assertRaisesRegex(self.request_error, "context changed"):
            deferred.finish(None)
        self.assertEqual(self.store.records(), saved)
        self.assertFalse(self.runtime.ensure_job_store().records())
        self.assertFalse(self.downloads or self.paid)

    def test_cloud_read_completes_after_view_closure_without_applying(self):
        self.result_fixture()
        owner = self.runtime.ensure_model_jobs()
        item = owner.recover_cloud("cloud-closed", self.model["id"], bpy.context.scene)
        self.runtime.state.jobs_view.clear()
        item.task.result(5)
        self.runtime.sync_catalog_context()
        self.assertFalse(item.pending)
        self.assertIsNone(item.record.intent.quote_cost)
        self.assertEqual(self.runtime.state.jobs_view[0].local_id, item.record.intent.request_id)
        self.assertTrue(owner.status(item.record.intent.request_id)["delivery_paused"])
        self.assertFalse(self.downloads or self.paid)

    def test_scene_edits_during_an_image_job_keep_its_automatic_import(self):
        self.result_fixture()
        result = self.mcp_submit(self.mcp_quote())
        owner = self.runtime.state.model_jobs
        owner.submissions[result["local_id"]].result(5)
        # A frame change, then any other scene update, revokes the job's scene revision.
        scene = bpy.context.scene
        scene.frame_set(scene.frame_current + 1)
        owner.session.invalidate_scene(scene)
        before = set(bpy.data.images)
        self.deliver_results()
        status = self.tools.job_status({"job_id": result["local_id"]})
        self.assertEqual(status["status"], "applied", status)
        self.assertEqual(len(set(bpy.data.images) - before), 1)
        saved = self.store.get(result["local_id"])
        # The import claimed the scene the job was sent from, not a revision of its content.
        destination = saved.application_origin
        self.assertTrue(submodule("core.jobs.origins").destination_only(destination))
        self.assertEqual(destination.scene_id, saved.intent.origin.scene_id)
        self.assertEqual(len(self.paid), 1)
        self.assertEqual(len(self.downloads), 1)

    def test_undo_during_an_image_job_downloads_but_does_not_apply_or_resubmit(self):
        self.result_fixture()
        result = self.mcp_submit(self.mcp_quote())
        owner = self.runtime.state.model_jobs
        owner.submissions[result["local_id"]].result(5)
        owner.session.invalidate_all()  # Undo, Redo or file loading
        before = set(bpy.data.images)
        self.deliver_results()
        status = self.tools.job_status({"job_id": result["local_id"]})
        self.assertEqual(status["status"], "ready")
        self.assertTrue(status["delivery_paused"])
        self.assertEqual(set(bpy.data.images), before)
        self.assertEqual(len(self.paid), 1)
        self.assertEqual(len(self.downloads), 1)

    def test_an_image_job_whose_scene_is_not_selected_waits_for_review(self):
        self.result_fixture()
        result = self.mcp_submit(self.mcp_quote())
        owner = self.runtime.state.model_jobs
        owner.submissions[result["local_id"]].result(5)
        first, window = bpy.context.scene, bpy.context.window
        other = bpy.data.scenes.new("Selected while the job runs")
        self.addCleanup(bpy.data.scenes.remove, other)
        self.addCleanup(setattr, window, "scene", first)
        window.scene = other
        before = set(bpy.data.images)
        self.deliver_results()
        status = self.tools.job_status({"job_id": result["local_id"]})
        self.assertEqual(status["status"], "ready")
        self.assertTrue(status["delivery_paused"])
        self.assertEqual(set(bpy.data.images), before)
        self.assertEqual(len(self.paid), 1)

    def test_failed_download_stops_without_automatic_retry_or_paid_replay(self):
        self.result_fixture()
        self.download_error = True
        result = self.mcp_submit(self.mcp_quote())
        self.deliver_results()
        status = self.tools.job_status({"job_id": result["local_id"]})
        self.assertEqual(status["status"], "download_failed")
        self.assertTrue(status["delivery_paused"])
        count = len(self.calls)
        self.download_error = False
        for _ in range(5):
            self.runtime.sync_catalog_context()
        self.assertEqual(len(self.calls), count)
        self.assertEqual(len(self.paid), 1)
        self.assertEqual(self.downloads, [])

    def recovery_args(self, request_id, action):
        inspection = self.tools.list_local_jobs({})
        item = next(job for job in inspection["jobs"] if job["request_id"] == request_id)
        return dict(
            context_id=inspection["context_id"],
            request_id=request_id,
            expected_revision=item["revision"],
            action=action,
        )

    def hold_polling(self, request_id):
        """Keep automatic refreshes from racing an explicit control under test."""
        owner = self.runtime.state.model_jobs
        owner._next_poll[request_id] = float("inf")
        return owner

    def recover(self, request_id, action):
        deferred = self.tools.recover_local_job(self.recovery_args(request_id, action))
        if isinstance(deferred, dict):
            return deferred
        return deferred.finish(deferred.run())

    def test_restart_inspection_and_resume_download_do_not_rebind_application(self):
        self.result_fixture()
        self.remote_status = "in-progress"
        result = self.mcp_submit(self.mcp_quote())
        self.deliver_results()
        self.runtime.state.reset()
        before, calls = set(bpy.data.images), len(self.calls)
        self.assertEqual(bpy.ops.scenario.inspect_saved_jobs(), {"FINISHED"})
        self.assertEqual(len(self.calls), calls)
        self.assertEqual(len(self.runtime.state.jobs_view), 1)
        self.remote_status = "success"
        self.recover(result["local_id"], "resume")
        self.deliver_results()
        self.assertEqual(self.store.get(result["local_id"]).state, self.storemod.JobState.READY)
        self.assertEqual(set(bpy.data.images), before)
        self.assertEqual(len(self.downloads), 1)
        self.assertEqual(len(self.paid), 1)

    def test_native_download_retry_uses_same_saved_job_without_generation(self):
        self.result_fixture()
        self.download_error = True
        result = self.mcp_submit(self.mcp_quote())
        self.deliver_results()
        self.download_error = False
        before = set(bpy.data.images)
        args = self.recovery_args(result["local_id"], "resume")
        self.assertEqual(bpy.ops.scenario.recover_job(**args), {"FINISHED"})
        self.deliver_results()
        self.assertEqual(self.store.get(result["local_id"]).state, self.storemod.JobState.READY)
        self.assertEqual(set(bpy.data.images), before)
        self.assertEqual(len(self.paid), 1)
        self.assertEqual(len(self.downloads), 1)

    def recovered_images(self):
        self.result_fixture()
        result = self.mcp_submit(self.mcp_quote())
        owner = self.runtime.state.model_jobs
        owner.submissions[result["local_id"]].result(5)
        owner.session.invalidate_all()  # Undo: the automatic image import stops for review
        self.deliver_results()
        self.runtime.state.reset()
        self.runtime.inspect_model_jobs()
        self.settle_world_sizes()
        self.assertEqual(self.store.get(result["local_id"]).state, self.storemod.JobState.READY)
        return result["local_id"]

    def prepare_import(self, request_id):
        args = self.recovery_args(request_id, "import_images")
        del args["action"]
        return self.tools.prepare_result_application(args)

    def import_args(self, approval):
        return {key: approval[key] for key in ("context_id", "application_id")}

    def test_mcp_recovered_images_require_destination_approval_and_import_once(self):
        request_id = self.recovered_images()
        original = self.store.get(request_id)
        before, calls = set(bpy.data.images), len(self.calls)
        approval = self.prepare_import(request_id)
        self.assertEqual(approval["scene"], bpy.context.scene.name)
        self.assertEqual(len(approval["images"]), 1)
        self.assertEqual(set(bpy.data.images), before)
        self.assertEqual(self.store.get(request_id), original)
        self.assertEqual(len(self.calls), calls)
        with self.assertRaises(self.request_error):
            self.tools.recover_local_job(self.recovery_args(request_id, "import_images"))
        deferred = self.tools.apply_result_application(self.import_args(approval))
        status = deferred.finish(deferred.run())
        saved = self.store.get(request_id)
        self.assertEqual(status["status"], "applied", status)
        self.assertEqual(len(status["images"]), 1)
        self.assertEqual(saved.intent, original.intent)
        self.assertNotEqual(saved.application_origin.file_id, saved.intent.origin.file_id)
        self.assertIsNotNone(bpy.data.images[status["images"][0]].packed_file)
        with self.assertRaises(self.request_error):
            self.tools.apply_result_application(self.import_args(approval))
        fresh = self.prepare_import(request_id)
        self.assertTrue(fresh["reuse"])
        self.assertEqual(self.store.get(request_id), saved)
        self.assertEqual(len(self.calls), calls)
        self.assertEqual(len(self.paid), 1)

    def test_recovered_application_rejects_scene_change_before_and_during_verification(self):
        request_id = self.recovered_images()
        before = set(bpy.data.images)
        for after_queue in (False, True):
            approval = self.prepare_import(request_id)
            owner = self.runtime.state.model_jobs
            if after_queue:
                deferred = self.tools.apply_result_application(self.import_args(approval))
                result = deferred.run()
            owner.session.invalidate_scene(bpy.context.scene)
            if after_queue:
                status = deferred.finish(result)
                self.assertEqual(status["status"], "ready", status)
                self.assertTrue(status["error"])
            else:
                with self.assertRaises(submodule("blender.job_session").OriginUnavailable):
                    self.tools.apply_result_application(self.import_args(approval))
            with self.assertRaises(self.request_error):
                self.tools.apply_result_application(self.import_args(approval))
            self.assertEqual(set(bpy.data.images), before)
            self.assertEqual(self.store.get(request_id).state, self.storemod.JobState.READY)
        self.assertEqual(len(self.paid), 1)

    def test_recovered_application_rejects_file_context_change(self):
        request_id = self.recovered_images()
        approval = self.prepare_import(request_id)
        before = set(bpy.data.images)
        self.runtime.state.reset()
        with self.assertRaises(self.request_error):
            self.tools.apply_result_application(self.import_args(approval))
        self.assertEqual(set(bpy.data.images), before)
        self.assertEqual(self.store.get(request_id).state, self.storemod.JobState.READY)

    def test_native_import_requires_a_prepared_destination_and_preserves_original_origin(self):
        request_id = self.recovered_images()
        original = self.store.get(request_id)
        args = self.recovery_args(request_id, "import_images")
        del args["action"]
        with self.assertRaises(RuntimeError):
            bpy.ops.scenario.import_saved_images(**args)
        approval = self.prepare_import(request_id)
        self.assertEqual(
            bpy.ops.scenario.import_saved_images(**args, application_id=approval["application_id"]),
            {"FINISHED"},
        )
        self.deliver_results()
        saved = self.store.get(request_id)
        self.assertEqual(saved.state, self.storemod.JobState.APPLIED)
        self.assertEqual(saved.intent, original.intent)
        self.assertNotEqual(saved.application_origin, original.intent.origin)
        self.assertEqual(len(self.paid), 1)

    def test_recovered_import_receipt_failure_never_repeats_blender_mutation(self):
        request_id = self.recovered_images()
        approval = self.prepare_import(request_id)
        selected_store = self.runtime.state.job_store
        transition = selected_store.transition

        def fail(*args, **kwargs):
            if kwargs.get("state") == self.storemod.JobState.APPLIED:
                raise self.storemod.StoreError("synthetic receipt failure")
            return transition(*args, **kwargs)

        deferred = self.tools.apply_result_application(self.import_args(approval))
        with patch.object(selected_store, "transition", side_effect=fail):
            status = deferred.finish(deferred.run())
        self.assertEqual(status["status"], "applying", status)
        self.assertIn("retry_receipt", status["actions"])
        before = set(bpy.data.images)
        with self.assertRaises(self.request_error):
            self.prepare_import(request_id)
        status = self.recover(request_id, "retry_receipt")
        self.assertEqual(status["status"], "applied", status)
        self.assertEqual(set(bpy.data.images), before)
        self.assertEqual(len(self.paid), 1)

    def test_recovery_rejects_stale_revision_and_context_before_network(self):
        result = self.mcp_submit(self.mcp_quote())
        self.deliver_results()
        args = self.recovery_args(result["local_id"], "refresh")
        calls = len(self.calls)
        with self.assertRaises(self.request_error):
            self.tools.recover_local_job(
                dict(args, expected_revision=args["expected_revision"] + 1)
            )
        with self.assertRaises(self.request_error):
            self.tools.recover_local_job(dict(args, expected_revision=True))
        self.prefs.api_secret = "different-fixture-secret"
        with self.assertRaises(self.request_error):
            self.tools.recover_local_job(args)
        self.assertEqual(len(self.calls), calls)
        self.assertEqual(len(self.paid), 1)

    def test_remote_cancel_observes_terminal_status_and_cannot_repeat(self):
        self.job_type = "inference"
        result = self.mcp_submit(self.mcp_quote())
        self.deliver_results()
        self.hold_polling(result["local_id"])
        self.assertIn("cancel", self.tools.job_status({"job_id": result["local_id"]})["actions"])
        status = self.recover(result["local_id"], "cancel")
        self.assertEqual(status["status"], "canceled", status)
        with self.assertRaises(self.request_error):
            self.recover(result["local_id"], "cancel")
        self.assertEqual(len(self.cancel_calls), 1)
        self.assertEqual(len(self.paid), 1)

    def test_custom_job_offers_no_cancel_and_refuses_it_without_a_request(self):
        result = self.mcp_submit(self.mcp_quote())
        self.deliver_results()
        request_id = result["local_id"]
        owner = self.hold_polling(request_id)
        record = self.store.get(request_id)
        self.assertEqual(record.state, self.storemod.JobState.REMOTE)
        self.assertTrue(any("/jobs/" in r.url.path and r.method == "GET" for r in self.calls))
        status = self.tools.job_status({"job_id": request_id})
        self.assertNotIn("cancel", status["actions"])
        self.assertNotIn("cancel", owner.views[request_id].meta["recovery_actions"])
        with self.assertRaisesRegex(self.request_error, "only for inference jobs"):
            self.recover(request_id, "cancel")
        with self.assertRaisesRegex(RuntimeError, "only for inference jobs"):
            bpy.ops.scenario.recover_job(
                context_id=self.runtime.state.job_context_id,
                request_id=request_id,
                expected_revision=record.revision,
                action="cancel",
            )
        self.assertEqual(self.store.get(request_id), record)
        self.assertEqual(self.cancel_calls, [])
        self.assertNotIn(request_id, owner._paused)
        self.assertEqual(len(self.paid), 1)

    def test_cancel_needs_a_fresh_inference_observation_after_restart(self):
        self.job_type = "inference"
        result = self.mcp_submit(self.mcp_quote())
        self.deliver_results()
        request_id = result["local_id"]
        self.hold_polling(request_id)
        self.assertIn("cancel", self.tools.job_status({"job_id": request_id})["actions"])
        self.runtime.state.reset()
        calls = len(self.calls)
        self.runtime.inspect_model_jobs()
        self.assertEqual(len(self.calls), calls)
        status = self.tools.job_status({"job_id": request_id})
        self.assertNotIn("cancel", status["actions"])
        with self.assertRaisesRegex(self.request_error, "only for inference jobs"):
            self.recover(request_id, "cancel")
        self.assertEqual((len(self.calls), self.cancel_calls), (calls, []))
        self.recover(request_id, "refresh")
        self.assertIn("cancel", self.tools.job_status({"job_id": request_id})["actions"])
        self.assertEqual(self.recover(request_id, "cancel")["status"], "canceled")
        self.assertEqual(len(self.cancel_calls), 1)
        self.assertEqual(len(self.paid), 1)

    def test_changed_job_type_withdraws_offer_and_coordinator_refuses_before_claim(self):
        self.job_type = "inference"
        result = self.mcp_submit(self.mcp_quote())
        self.deliver_results()
        request_id = result["local_id"]
        self.hold_polling(request_id)
        record = self.store.get(request_id)
        self.assertIn("cancel", self.tools.job_status({"job_id": request_id})["actions"])
        # A later retrieval that no longer reports inference must not be claimed.
        self.job_type = "custom"
        status = self.recover(request_id, "cancel")
        self.assertEqual(status["status"], "remote", status)
        self.assertTrue(status["delivery_paused"])
        self.assertIn("only for inference jobs", status["error"])
        self.assertNotIn("cancel", status["actions"])
        self.assertEqual(self.store.get(request_id), record)
        self.assertEqual(self.cancel_calls, [])
        self.assertEqual(len(self.paid), 1)

    def job_reads(self):
        return sum(1 for r in self.calls if r.method == "GET" and "/jobs/" in r.url.path)

    def read_attempts(self):
        """Requests one failed explicit job read makes: the first and the SDK's retries.

        An automatic status poll makes one request; ModelJobs retries it later.
        """
        return 1 + submodule("core.api.sdk_adapter").READ_RETRIES

    def review_buttons(self, box):
        return [
            c for c in box.operator.call_args_list if c.kwargs.get("text") == "Job needs review"
        ]

    def test_transient_refresh_failures_keep_polling_then_deliver(self):
        jobs = submodule("blender.model_jobs")
        backoff = submodule("core.jobs.refresh_backoff")
        self.result_fixture()
        self.remote_status, self.remote_progress = "in-progress", 0.5
        result = self.mcp_submit(self.mcp_quote())
        self.deliver_results()
        request_id = result["local_id"]
        owner = self.runtime.state.model_jobs
        self.assertEqual(self.store.get(request_id).state, self.storemod.JobState.REMOTE)
        for failures in (1, 2, 3):
            # Each automatic refresh is one request, answered with a 503.
            self.failed_job_reads = 1
            reads, before = self.job_reads(), time.monotonic()
            self.poll_now(request_id)
            self.assertEqual(self.failed_job_reads, 0)
            self.assertEqual(self.job_reads() - reads, 1)
            status = self.tools.job_status({"job_id": request_id})
            self.assertEqual(status["status"], "remote", status)
            self.assertFalse(status["delivery_paused"])
            self.assertTrue(status["delivery_active"])
            self.assertIsNone(status["error"])
            self.assertTrue(status["remote_stale"])
            self.assertEqual(status["status_notes"], [jobs.REFRESH_RETRYING])
            # The next automatic refresh waits out the doubled interval.
            wait = backoff.delay(failures, None, interval=jobs.POLL_INTERVAL)
            self.assertGreaterEqual(owner._next_poll[request_id], before + wait)
        box = self.draw_job(owner.views[request_id])
        box.label.assert_any_call(text=jobs.REFRESH_RETRYING, icon="INFO")
        self.assertNotIn(call(text="Status is not updating", icon="INFO"), box.label.call_args_list)
        self.assertEqual(self.review_buttons(box), [])
        self.remote_status = "success"
        self.poll_now(request_id)
        status = self.tools.job_status({"job_id": request_id})
        self.assertEqual(status["status"], "applied", status)
        self.assertEqual(status["status_notes"], [])
        self.assertIsNone(status["error"])
        self.assertEqual(len(self.paid), 1)
        self.assertEqual(len(self.downloads), 1)

    def test_refresh_failure_ceiling_pauses_delivery_for_review(self):
        jobs = submodule("blender.model_jobs")
        backoff = submodule("core.jobs.refresh_backoff")
        self.result_fixture()
        self.remote_status = "in-progress"
        result = self.mcp_submit(self.mcp_quote())
        self.deliver_results()
        request_id = result["local_id"]
        self.failed_job_reads = 10**6
        before = self.job_reads()
        for _ in range(backoff.FAILURE_CEILING - 1):
            self.poll_now(request_id)
            self.assertFalse(self.tools.job_status({"job_id": request_id})["delivery_paused"])
        self.poll_now(request_id)
        status = self.tools.job_status({"job_id": request_id})
        self.assertEqual(status["status"], "remote", status)
        self.assertTrue(status["delivery_paused"])
        self.assertFalse(status["delivery_active"])
        self.assertEqual(status["error"], jobs.REFRESH_STOPPED)
        self.assertEqual(status["status_notes"], [])
        self.assertIn("resume", status["actions"])
        # One request per automatic refresh: the SDK retries none of them.
        reads = self.job_reads() - before
        self.assertEqual(reads, backoff.FAILURE_CEILING)
        # Paused: automatic polling sends nothing more.
        self.poll_now(request_id)
        self.assertEqual(self.job_reads() - before, reads)
        self.assertEqual(
            len(
                self.review_buttons(self.draw_job(self.runtime.state.model_jobs.views[request_id]))
            ),
            1,
        )
        self.failed_job_reads = 0
        self.remote_status = "success"
        self.recover(request_id, "resume")
        self.deliver_results()
        self.assertEqual(self.store.get(request_id).state, self.storemod.JobState.READY)
        self.assertEqual(len(self.paid), 1)

    def test_lost_cancel_request_keeps_the_job_polled_without_sending_it_again(self):
        jobs = submodule("blender.model_jobs")
        self.job_type = "inference"
        self.remote_status = "in-progress"
        result = self.mcp_submit(self.mcp_quote())
        self.deliver_results()
        request_id = result["local_id"]
        owner = self.hold_polling(request_id)
        self.assertIn("cancel", self.tools.job_status({"job_id": request_id})["actions"])
        self.lose_cancel = True
        status = self.recover(request_id, "cancel")
        self.assertEqual(status["status"], "cancel_requested", status)
        self.assertFalse(status["delivery_paused"])
        self.assertTrue(status["delivery_active"])
        self.assertIsNone(status["error"])
        self.assertEqual(status["status_notes"], [jobs.CANCEL_UNCONFIRMED])
        self.assertEqual(len(self.cancel_calls), 1)
        # The held job is polled again by itself, on the normal interval.
        self.assertLessEqual(owner._next_poll[request_id], time.monotonic() + jobs.POLL_INTERVAL)
        box = self.draw_job(owner.views[request_id])
        box.label.assert_any_call(text=jobs.CANCEL_UNCONFIRMED, icon="INFO")
        self.assertEqual(self.review_buttons(box), [])
        self.remote_status = "canceled"
        self.poll_now(request_id)
        status = self.tools.job_status({"job_id": request_id})
        self.assertEqual(status["status"], "canceled", status)
        self.assertEqual(status["status_notes"], [])
        self.assertEqual(len(self.cancel_calls), 1)
        self.assertEqual(len(self.paid), 1)

    def test_cancel_not_sent_after_a_failed_read_keeps_the_job_polled(self):
        jobs = submodule("blender.model_jobs")
        self.job_type = "inference"
        self.result_fixture()
        self.remote_status = "in-progress"
        result = self.mcp_submit(self.mcp_quote())
        self.deliver_results()
        request_id = result["local_id"]
        owner = self.hold_polling(request_id)
        # The cancel's own read keeps the SDK's retries; all of them fail.
        self.failed_job_reads = self.read_attempts()
        status = self.recover(request_id, "cancel")
        self.assertEqual(status["status"], "remote", status)
        self.assertFalse(status["delivery_paused"])
        self.assertTrue(status["delivery_active"])
        self.assertIsNone(status["error"])
        self.assertEqual(status["status_notes"], [jobs.CANCEL_NOT_SENT, jobs.REFRESH_RETRYING])
        self.assertEqual(self.cancel_calls, [])
        self.draw_job(owner.views[request_id]).label.assert_any_call(
            text=jobs.CANCEL_NOT_SENT, icon="INFO"
        )
        self.remote_status = "success"
        self.poll_now(request_id)
        # The cancel took the automatic import with it; results are saved for review.
        self.assertEqual(self.store.get(request_id).state, self.storemod.JobState.READY)
        status = self.tools.job_status({"job_id": request_id})
        self.assertEqual(status["status_notes"], [])
        self.assertEqual(self.cancel_calls, [])
        self.assertEqual(len(self.paid), 1)

    def poll_now(self, *request_ids):
        """Make maintenance refresh these known jobs now instead of after the interval."""
        owner = self.runtime.state.model_jobs
        for request_id in request_ids:
            owner._next_poll[request_id] = 0.0
        self.deliver_results()

    def remote_fields(self, request_id):
        status = self.tools.job_status({"job_id": request_id})
        keys = ("status", "lane", "remote_status", "progress", "remote_stale", "delivery_active")
        return {key: status[key] for key in keys}, status

    def draw_job(self, view):
        """Draw one Jobs row with a recording layout; drawing must not write or read storage."""
        panels = submodule("blender.panels")
        layout = Mock()
        before = dict(view.meta)
        with (
            patch.object(self.store, "get", side_effect=AssertionError("Store read in draw")),
            patch.object(self.store, "records", side_effect=AssertionError("Store read in draw")),
            patch.object(self.runtime, "ensure_model_jobs", side_effect=AssertionError("ensure")),
        ):
            panels.draw_active_job(layout, view)
        self.assertEqual(view.meta, before)
        return layout.box.return_value

    def test_ui_and_mcp_jobs_bind_their_scene_lane_and_project_validated_progress(self):
        self.result_fixture()
        self.remote_status, self.remote_progress = "in-progress", 0.42
        scene = bpy.context.scene
        self.ui_quote()
        ui = self.generation.submit_generation(bpy.context, "image")
        # A different request: an identical one waits until the UI submission is confirmed.
        mcp = self.mcp_submit(self.mcp_quote(prompt="a lamp"), prompt="a lamp")
        self.deliver_results()
        owner = self.runtime.state.model_jobs
        views = (owner.views[mcp["local_id"]], owner.views[ui.local_id])
        self.assertEqual(owner.bound_views(scene, "image"), views)
        self.assertEqual(owner.bound_views(scene, "video"), ())
        revisions = {view.local_id: self.store.get(view.local_id).revision for view in views}
        expected = {
            "status": "remote",
            "lane": "image",
            "remote_status": "in-progress",
            "progress": 0.42,
            "remote_stale": False,
            "delivery_active": True,
        }
        for view in views:
            reading = view.meta["remote"]
            self.assertEqual(
                (reading.label, reading.percent, reading.stale), ("generating", 42, False)
            )
            fields, status = self.remote_fields(view.local_id)
            self.assertEqual(fields, expected)
            self.assertRegex(status["remote_observed_at"], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$")
            box = self.draw_job(view)
            box.label.assert_any_call(text="Shared image: generating", icon="TIME")
            box.progress.assert_called_once_with(factor=0.42, type="BAR", text="42%")
        # An invalid fraction is unknown, never zero; active reads keep the saved revision.
        self.remote_progress = "0.9"
        self.poll_now(*revisions)
        for view in views:
            self.assertEqual(self.remote_fields(view.local_id)[0], dict(expected, progress=None))
            self.assertEqual(self.store.get(view.local_id).revision, revisions[view.local_id])
            self.draw_job(view).progress.assert_not_called()
        # A terminal read clears the reading; the session binding remains.
        self.remote_status = "success"
        self.poll_now(*revisions)
        for view in views:
            self.assertNotIn("remote", view.meta)
            fields, status = self.remote_fields(view.local_id)
            self.assertEqual(fields["status"], "applied", status)
            self.assertEqual(
                (fields["lane"], fields["remote_status"], fields["progress"]), ("image", None, None)
            )
            self.assertFalse(fields["delivery_active"])
            self.assertIsNone(status["remote_observed_at"])
        other = bpy.data.scenes.new("Unbound progress scene")
        self.addCleanup(bpy.data.scenes.remove, other)
        self.assertEqual(owner.bound_views(other, "image"), ())
        self.assertEqual(owner.bound_views(scene, "image"), views)
        self.assertEqual(len(self.paid), 2)

    def test_failed_job_reason_reaches_generations_details_and_mcp_without_being_saved(self):
        """Scenario's plain-text metadata.error on every surface; a hint with a link is not shown."""
        support = "error_Fx7Kq2Lm9Rt4Vw8Yz3Bc6Dn1"
        message = (
            f"An internal error occurred. Please contact support and provide this id: {support}"
        )
        signed = "https://cdn.cloud.scenario.com/part.glb?X-Amz-Signature=SIGNED"  # secrets-allow: synthetic fixture
        self.remote_status, self.remote_progress = "failure", 0.1
        self.remote_metadata = {"error": message, "hint": f"Retry later; see {signed}"}
        failures = submodule("core.jobs.failures")
        expected = f"{message}. {failures.NOT_SHOWN}"
        self.ui_quote()
        ui = self.generation.submit_generation(bpy.context, "image")
        # A different request: an identical one waits until the UI submission is confirmed.
        mcp = self.mcp_submit(self.mcp_quote(prompt="a lamp"), prompt="a lamp")
        self.deliver_results()
        owner = self.runtime.state.model_jobs
        operators = submodule("blender.operators")
        views = [owner.views[ui.local_id], owner.views[mcp["local_id"]]]
        for view in views:
            saved = self.store.get(view.local_id)
            self.assertEqual((saved.state.value, view.status), ("failed", "failed"))
            self.assertEqual(view.error, expected)
            status = self.tools.job_status({"job_id": view.local_id})
            self.assertEqual((status["status"], status["error"]), ("failed", expected))
            self.assertNotIn("SIGNED", json.dumps(status))
            # The red error control's tooltip is the whole reason.
            props = SimpleNamespace(local_id=view.local_id)
            self.assertEqual(
                operators.SCENARIO_OT_error_details.description(bpy.context, props), expected
            )
            # Generation details wrap the whole reason and copy it for support.
            details = MagicMock()
            operators.SCENARIO_OT_result_details.draw(
                SimpleNamespace(layout=details, local_id=view.local_id, _rec=lambda v=view: v),
                bpy.context,
            )
            self.assertIn("".join(expected.split()), "".join("".join(drawn_texts(details)).split()))
            box = details.box.return_value
            box.operator.assert_any_call("scenario.copy_text", text="Copy error", icon="COPYDOWN")
            self.assertEqual(box.operator.return_value.text, expected)
        # Generations lists both failures with the error control and the whole reason wrapped.
        _header, _jobs, generations, listed = draw_job_panels()
        self.assertEqual({id(row) for row in listed} & {id(v) for v in views}, set(map(id, views)))
        texts = "".join(drawn_texts(generations))
        # Wrapping may split a long word, such as the link, across lines.
        self.assertEqual("".join(texts.split()).count("".join(f"Failed: {expected}".split())), 2)
        self.assertNotIn("SIGNED", texts)
        # Each reason starts with the ERROR icon; its continuation lines align after it.
        first = [
            call.kwargs
            for call in generations.mock_calls
            if str(call.kwargs.get("text", "")).startswith("Failed: ")
        ]
        self.assertEqual([kwargs["icon"] for kwargs in first], ["ERROR", "ERROR"])
        self.assertTrue(any(call.kwargs.get("icon") == "BLANK1" for call in generations.mock_calls))
        controls = [
            call
            for call in generations.mock_calls
            if call.args[:1] == ("scenario.error_details",) and call.kwargs.get("icon") == "ERROR"
        ]
        self.assertEqual(len(controls), 2)
        self.assertEqual((len(self.paid), len(self.downloads)), (2, 0))
        # Display only: no saved file holds the message, its support id or the signed link.
        for path in self.runtime.paths().state_dir.rglob("*"):
            if path.is_file():
                data = path.read_bytes()
                self.assertNotIn(b"internal error", data, path.name)
                self.assertNotIn(support.encode(), data, path.name)
                self.assertNotIn(b"SIGNED", data, path.name)

    def test_offline_reading_is_stale_and_drawn_without_requests(self):
        self.remote_progress = 0.5
        result = self.mcp_submit(self.mcp_quote())
        self.deliver_results()
        view = self.runtime.state.model_jobs.views[result["local_id"]]
        self.assertFalse(view.meta["remote"].stale)
        calls = len(self.calls)
        with online_access(False):
            self.runtime.state.model_jobs._next_poll[view.local_id] = 0.0
            self.runtime.sync_catalog_context()
            self.assertTrue(view.meta["remote"].stale)
            self.assertTrue(self.remote_fields(view.local_id)[0]["remote_stale"])
            box = self.draw_job(view)
            box.progress.assert_called_once_with(factor=0.5, type="BAR", text="50%")
            box.label.assert_any_call(
                text="Status paused while online access is disabled", icon="INFO"
            )
            self.assertEqual(len(self.calls), calls)
        self.poll_now(view.local_id)
        self.assertFalse(view.meta["remote"].stale)
        self.assertEqual(len(self.calls), calls + 1)
        self.assertEqual(len(self.paid), 1)

    def test_overdue_scheduled_refresh_marks_the_reading_stale(self):
        model_jobs = submodule("blender.model_jobs")
        self.remote_progress = 0.5
        result = self.mcp_submit(self.mcp_quote())
        self.deliver_results()
        owner = self.runtime.state.model_jobs
        request_id = result["local_id"]
        view = owner.views[request_id]
        now = time.monotonic()
        view.meta["remote"] = replace(view.meta["remote"], observed_monotonic=now - 30.0)
        # Hold a slow refresh in flight, so only the reading's age changes below.
        owner._commands[request_id] = ("refresh_remote", SimpleNamespace(done=lambda: False))
        try:
            # A longer scheduled interval is not stale before that refresh is overdue.
            owner._next_poll[request_id] = now + 30.0
            owner.poll()
            self.assertFalse(view.meta["remote"].stale)
            owner._next_poll[request_id] = now - model_jobs.STALE_GRACE - 1.0
            owner.poll()
            self.assertTrue(view.meta["remote"].stale)
            box = self.draw_job(view)
            box.label.assert_any_call(text="Status is not updating", icon="INFO")
        finally:
            del owner._commands[request_id]
        self.assertEqual(len(self.paid), 1)

    def test_mismatched_or_failed_readings_are_dropped_without_pausing_delivery(self):
        progress = submodule("core.jobs.progress")
        self.remote_progress = 0.5
        result = self.mcp_submit(self.mcp_quote())
        self.deliver_results()
        owner = self.runtime.state.model_jobs
        request_id = result["local_id"]
        view = owner.views[request_id]
        reading = view.meta["remote"]
        # Hold automatic polling, so only the projection check runs below.
        owner._next_poll[request_id] = float("inf")
        for changed in ({"revision": reading.revision + 1}, {"remote_job_id": "another-job"}):
            with self.subTest(**changed):
                view.meta["remote"] = replace(reading, **changed)
                owner.poll()
                self.assertNotIn("remote", view.meta)
        view.meta["remote"] = reading
        owner.poll()
        self.assertIs(view.meta["remote"], reading)
        # A failed display projection drops the reading; delivery and polling continue.
        before = time.monotonic()
        with (
            patch.object(progress, "observe", side_effect=RuntimeError("private response")),
            self.assertLogs("blender_master.jobs", "WARNING") as logs,
        ):
            self.poll_now(request_id)
        self.assertNotIn("remote", view.meta)
        self.assertNotIn("private", "\n".join(logs.output))
        self.assertGreater(owner._next_poll[request_id], before)
        status = self.tools.job_status({"job_id": request_id})
        self.assertEqual(
            (status["status"], status["delivery_paused"], status["delivery_active"]),
            ("remote", False, True),
        )
        self.assertIsNone(status["error"])
        self.poll_now(request_id)
        self.assertEqual(view.meta["remote"].fraction, 0.5)
        self.assertEqual(len(self.paid), 1)

    def test_remote_cancel_rebinds_the_reading_to_the_cancel_request_revision(self):
        # Only a documented inference job may be claimed for cancellation.
        self.job_type = "inference"
        self.remote_progress = 0.4
        result = self.mcp_submit(self.mcp_quote())
        self.deliver_results()
        request_id = result["local_id"]
        view = self.runtime.state.model_jobs.views[request_id]
        before = view.meta["remote"]
        self.assertEqual(before.revision, self.store.get(request_id).revision)
        # Scenario acknowledges the cancellation while the job is still finishing.
        self.status_after_cancel, self.remote_progress = "finalizing", 0.9
        status = self.recover(request_id, "cancel")
        record = self.store.get(request_id)
        self.assertEqual(record.state, self.storemod.JobState.CANCEL_REQUESTED)
        self.assertGreater(record.revision, before.revision)
        reading = view.meta["remote"]
        self.assertEqual(
            (reading.revision, reading.status, reading.fraction, reading.stale),
            (record.revision, "finalizing", 0.9, False),
        )
        self.assertEqual(
            (status["status"], status["remote_status"], status["progress"]),
            ("cancel_requested", "finalizing", 0.9),
        )
        box = self.draw_job(view)
        box.label.assert_any_call(text="Shared image: canceling", icon="TIME")
        box.progress.assert_called_once_with(factor=0.9, type="BAR", text="90%")
        self.assertEqual(len(self.cancel_calls), 1)
        self.assertEqual(len(self.paid), 1)

    def test_restarted_jobs_stay_unbound_and_show_progress_only_after_explicit_refresh(self):
        self.remote_progress = 0.25
        result = self.mcp_submit(self.mcp_quote())
        self.deliver_results()
        self.runtime.state.reset()
        calls = len(self.calls)
        owner = self.runtime.inspect_model_jobs()
        # The saved lane is display only: the job is unbound and has no reading.
        unbound = {"lane": "image", "remote_status": None, "progress": None, "remote_stale": None}
        self.assertEqual(
            self.remote_fields(result["local_id"])[0],
            dict(unbound, status="remote", delivery_active=False),
        )
        self.assertEqual(owner.bound_views(bpy.context.scene, "image"), ())
        # Without any reading, an offline row still says that nothing is being checked.
        view = owner.views[result["local_id"]]
        self.assertNotIn("remote", view.meta)
        offline = "Status paused while online access is disabled"
        with online_access(False):
            box = self.draw_job(view)
            # Paused for an explicit action, it would not resume by itself online.
            status = self.tools.job_status({"job_id": result["local_id"]})
        self.assertEqual(
            (status["delivery_paused"], status["delivery_active"], status["delivery_offline"]),
            (True, False, False),
        )
        box.label.assert_any_call(text=offline, icon="INFO")
        box.progress.assert_not_called()
        online_labels = self.draw_job(view).label.call_args_list
        self.assertNotIn(offline, [call.kwargs.get("text") for call in online_labels])
        panels = submodule("blender.panels")
        for state, line in (
            ("succeeded", "Download paused while online access is disabled"),
            ("cancel_requested", offline),
            ("ready", None),
        ):
            with self.subTest(state=state), online_access(False):
                layout = Mock()
                panels.draw_shared_status(
                    layout, SimpleNamespace(status=state, meta={"saved_state": state}), "Model"
                )
                texts = [call.kwargs["text"] for call in layout.label.call_args_list[1:]]
                self.assertEqual(texts, [] if line is None else [line])
        self.assertEqual(len(self.calls), calls)
        status = self.recover(result["local_id"], "refresh")
        self.assertEqual(len(self.calls), calls + 1)
        # An explicit refresh is one reading; nothing keeps it current afterwards.
        self.assertEqual(
            (status["lane"], status["remote_status"], status["progress"], status["remote_stale"]),
            ("image", "in-progress", 0.25, True),
        )
        self.assertEqual(len(self.paid), 1)

    def test_credential_and_file_retirement_drop_bindings_and_readings(self):
        session = submodule("blender.job_session")
        secret = self.prefs.api_secret
        for retire in ("file", "credentials"):
            with self.subTest(retire=retire):
                self.remote_progress = 0.3
                result = self.mcp_submit(self.mcp_quote())
                self.deliver_results()
                owner = self.runtime.state.model_jobs
                view = owner.views[result["local_id"]]
                self.assertIn("remote", view.meta)
                self.assertIn(view, owner.bound_views(bpy.context.scene, "image"))
                if retire == "credentials":
                    self.prefs.api_secret = "different-fixture-secret"
                    self.runtime.sync_catalog_context()
                    self.prefs.api_secret = secret
                else:
                    session._load_pre(None)
                    self.runtime.sync_catalog_context()
                self.assertIsNot(self.runtime.state.model_jobs, owner)
                self.assertNotIn(view, self.runtime.state.jobs_view)
                restarted = self.runtime.inspect_model_jobs()
                self.assertEqual(restarted.bound_views(bpy.context.scene, "image"), ())
                fields = self.remote_fields(result["local_id"])[0]
                # Only the saved lane remains, for display.
                self.assertEqual(
                    (fields["lane"], fields["remote_status"], fields["progress"]),
                    ("image", None, None),
                )
        self.assertEqual(len(self.paid), 2)

    def test_scene_lane_binding_survives_native_undo_and_redo(self):
        result = self.mcp_submit(self.mcp_quote())
        self.deliver_results()
        owner = self.runtime.state.model_jobs
        view = owner.views[result["local_id"]]
        name = bpy.context.scene.name
        preferences = bpy.context.preferences.edit
        settings = preferences.use_global_undo, preferences.undo_steps
        preferences.use_global_undo, preferences.undo_steps = True, 32
        try:
            # Real memfile history re-reads the edited scene; its session_uid must hold.
            frame = bpy.context.scene.frame_current
            self.assertEqual(bpy.ops.ed.undo_push(message="Fixture before edit"), {"FINISHED"})
            bpy.context.scene.frame_current = frame + 7
            self.assertEqual(bpy.ops.ed.undo_push(message="Fixture scene edit"), {"FINISHED"})
            for step, expected in ((bpy.ops.ed.undo, frame), (bpy.ops.ed.redo, frame + 7)):
                self.assertEqual(step(), {"FINISHED"})
                scene = bpy.data.scenes[name]
                self.assertEqual(scene.frame_current, expected)
                self.assertEqual(owner.bound_views(scene, "image"), (view,))
        finally:
            preferences.use_global_undo, preferences.undo_steps = settings
        self.assertEqual(len(self.paid), 1)

    def test_shared_wait_timeout_returns_the_same_remote_projection(self):
        self.remote_progress = 0.75
        result = self.mcp_submit(self.mcp_quote())
        self.deliver_results()
        deferred = self.tools.wait_for_job({"job_id": result["local_id"], "timeout": 0.01})
        with ThreadPoolExecutor(max_workers=1) as worker:
            worker.submit(deferred.run).result(5)
        waited = deferred.finish(None)
        keys = ("status", "lane", "remote_status", "progress", "delivery_paused", "delivery_active")
        # delivery_active is how an agent tells an expired wait from finished delivery.
        self.assertEqual(
            {key: waited[key] for key in keys},
            {
                "status": "remote",
                "lane": "image",
                "remote_status": "in-progress",
                "progress": 0.75,
                "delivery_paused": False,
                "delivery_active": True,
            },
        )
        self.assertEqual(waited, self.tools.job_status({"job_id": result["local_id"]}))
        self.assertEqual(len(self.paid), 1)

    def test_shared_wait_defaults_inside_a_one_minute_client_limit(self):
        self.remote_progress = 0.75
        result = self.mcp_submit(self.mcp_quote())
        self.deliver_results()
        owner = self.runtime.state.model_jobs
        waited = []
        with patch.object(
            owner, "wait", side_effect=lambda _, timeout, **__: waited.append(timeout)
        ):
            self.tools.wait_for_job({"job_id": result["local_id"]}).run()
        self.assertEqual(waited, [self.tools.WAIT_DEFAULT_SECONDS])
        self.assertLess(self.tools.WAIT_DEFAULT_SECONDS, 60)
        self.assertEqual(len(self.paid), 1)

    def wait_briefly(self, request_id, timeout=8):
        """Run one shared MCP wait on a worker and return its result and duration."""
        deferred = self.tools.wait_for_job({"job_id": request_id, "timeout": timeout})
        started = time.monotonic()
        with ThreadPoolExecutor(max_workers=1) as worker:
            worker.submit(deferred.run).result(timeout + 10)
        return deferred.finish(None), time.monotonic() - started

    def test_finished_job_stays_in_jobs_with_its_offline_download_line(self):
        panels = submodule("blender.panels")
        model_jobs = submodule("blender.model_jobs")
        # The panel's offline lines and the MCP hold name the same saved states.
        self.assertEqual(
            set(panels.SHARED_OFFLINE_TEXT), {state.value for state in model_jobs.NEEDS_SCENARIO}
        )
        result = self.mcp_submit(self.mcp_quote())
        self.deliver_results()
        owner = self.runtime.state.model_jobs
        request_id = result["local_id"]
        view = owner.views[request_id]
        # Scenario now reports success; the refresh completes while online.
        self.result_fixture()
        owner._next_poll[request_id] = 0.0
        self.runtime.sync_catalog_context()
        command, task = owner._commands[request_id]
        self.assertEqual(command, "refresh_remote")
        task.result(5)
        calls = len(self.calls)
        with online_access(False):
            # Draining that refresh offline leaves the download held, not started.
            self.runtime.sync_catalog_context()
            self.assertEqual(self.store.get(request_id).state, self.storemod.JobState.SUCCEEDED)
            self.assertNotIn(request_id, owner._commands)
            self.assertIn(view, self.runtime.state.jobs_view)
            self.assertEqual(view.status, "awaiting-download")
            self.assertFalse(view.is_terminal)
            header, jobs, generations, listed = draw_job_panels()
            header.label.assert_called_once_with(text="1 Job")
            box = jobs.box.return_value
            box.label.assert_any_call(text="Shared image: finished on Scenario", icon="TIME")
            box.label.assert_any_call(
                text="Download paused while online access is disabled", icon="INFO"
            )
            box.progress.assert_not_called()
            # A job without saved results is never listed as a finished generation.
            self.assertFalse(any(row is view for row in listed))
            self.assertNotIn("Shared image: finished on Scenario", drawn_texts(generations))
            status = self.tools.job_status({"job_id": request_id})
            self.assertEqual(
                (
                    status["status"],
                    status["delivery_paused"],
                    status["delivery_active"],
                    status["delivery_offline"],
                ),
                ("succeeded", False, False, True),
            )
            self.assertEqual(len(self.calls), calls)
            self.assertEqual(self.downloads, [])
        # Allowing Online Access again resumes the download without any action.
        self.deliver_results()
        status = self.tools.job_status({"job_id": request_id})
        self.assertEqual(
            (status["status"], status["delivery_active"], status["delivery_offline"]),
            ("applied", False, False),
        )
        self.assertEqual(len(self.downloads), 1)
        self.assertEqual(len(self.paid), 1)

    def test_offline_hold_is_reported_and_ends_the_wait_without_polling(self):
        self.remote_progress = 0.5
        result = self.mcp_submit(self.mcp_quote())
        self.deliver_results()
        request_id = result["local_id"]
        online = self.tools.job_status({"job_id": request_id})
        self.assertEqual((online["delivery_active"], online["delivery_offline"]), (True, False))
        calls = len(self.calls)
        with online_access(False):
            waited, elapsed = self.wait_briefly(request_id)
            # An offline agent is told why nothing moves instead of being told to wait again.
            self.assertLess(elapsed, 4)
            self.assertEqual(
                (
                    waited["status"],
                    waited["delivery_paused"],
                    waited["delivery_active"],
                    waited["delivery_offline"],
                    waited["remote_stale"],
                ),
                ("remote", False, False, True, True),
            )
            self.assertEqual(waited, self.tools.job_status({"job_id": request_id}))
            self.assertEqual(len(self.calls), calls)
        self.poll_now(request_id)
        self.assertEqual(len(self.calls), calls + 1)
        status = self.tools.job_status({"job_id": request_id})
        self.assertEqual((status["delivery_active"], status["delivery_offline"]), (True, False))
        self.assertEqual(len(self.paid), 1)

    def test_prepared_job_that_was_never_queued_is_not_reported_as_delivering(self):
        quote = self.mcp_quote()
        session = self.runtime.ensure_job_session()
        with (
            patch.object(session, "submit", side_effect=self.origin_error("Fixture origin gone")),
            # Only a cancellation that is not saved leaves the prepared job for review.
            patch.object(session, "cancel_prepared", side_effect=self.storemod.StoreError("held")),
            self.assertRaises(self.origin_error),
        ):
            self.mcp_submit(quote)
        (record,) = self.store.records()
        request_id = record.intent.request_id
        self.assertEqual(record.state, self.storemod.JobState.PREPARED)
        self.assertNotIn(request_id, self.runtime.state.model_jobs.submissions)
        waited, elapsed = self.wait_briefly(request_id)
        self.assertLess(elapsed, 4)
        self.assertEqual(
            (
                waited["status"],
                waited["delivery_paused"],
                waited["delivery_active"],
                waited["delivery_offline"],
                tuple(waited["actions"]),
            ),
            ("prepared", False, False, False, ("cancel_prepared",)),
        )
        self.assertEqual(self.paid, [])

    def test_a_generation_blender_could_not_queue_is_canceled_and_priced_again(self):
        refresh = submodule("core.jobs.quote_refresh")
        props = submodule("blender.props")
        workers = submodule("core.jobs.workers")
        self.ui_quote()
        owner = self.runtime.state.model_jobs
        with patch.object(
            owner.session._workers, "submit", side_effect=workers.WorkerError("Job queue is full")
        ):
            with self.assertRaisesRegex(self.generation.PriceRefreshing, "nothing was sent"):
                self.generation.submit_generation(bpy.context, "image")
        # The intent was saved, then canceled because nothing could ever send it.
        (record,) = self.store.records()
        self.assertEqual(record.state, self.storemod.JobState.CANCELED)
        self.assertNotIn(record.intent.request_id, owner.views)
        self.assertFalse(owner.imports_automatically(record.intent.request_id))
        self.assertEqual(self.generation.repricing_note(self.lane), refresh.NOT_QUEUED)
        with patch.object(props, "clock", return_value=props.clock() + 10):
            state = self.pump_until_priced()
        self.assertEqual(state.estimate_state, "READY", state.estimate_error)
        self.generation.submit_generation(bpy.context, "image")
        self.settle()
        self.assertEqual(len(self.paid), 1)

    def test_a_full_session_refuses_generate_before_saving_an_intent(self):
        self.ui_quote()
        quote = self.mcp_quote()
        session = self.runtime.state.model_jobs.session
        with patch.object(session, "_completion_limit", 0):
            with self.assertRaisesRegex(self.generation.PriceRefreshing, "nothing was sent"):
                self.generation.submit_generation(bpy.context, "image")
            with self.assertRaisesRegex(self.request_error, "nothing was sent"):
                self.mcp_submit(quote)
        self.assertEqual((self.store.records(), self.paid), ((), []))
        self.assertEqual(self.lane.estimate_state, "PENDING")

    def test_an_expired_price_says_so_and_is_priced_again_without_saving(self):
        refresh = submodule("core.jobs.quote_refresh")
        props = submodule("blender.props")
        self.ui_quote()
        ticket = self.runtime.state.estimates[self.lane.estimate_key]
        coordinator = self.runtime.state.model_jobs.session._coordinator
        # Generate after the quote's two minutes, as when a ready price is left waiting.
        with patch.object(
            coordinator, "_clock", return_value=ticket.quote.estimate.issued_at + 121
        ):
            with self.assertRaisesRegex(
                self.generation.PriceRefreshing,
                "^This price expired; nothing was sent; Generate again once the new price shows$",
            ):
                self.generation.submit_generation(bpy.context, "image")
        self.assertEqual((self.store.records(), self.paid), ((), []))
        self.assertEqual(self.lane.estimate_state, "PENDING")
        self.assertEqual(self.generation.repricing_note(self.lane), refresh.EXPIRED)
        with patch.object(props, "clock", return_value=props.clock() + 10):
            state = self.pump_until_priced()
        self.assertEqual(state.estimate_state, "READY", state.estimate_error)
        self.generation.submit_generation(bpy.context, "image")
        self.settle()
        self.assertEqual(len(self.paid), 1)

    def test_a_refused_price_names_its_cause_and_saves_nothing(self):
        coordinator_module = submodule("core.jobs.coordinator")
        changed = coordinator_module.QuoteError(
            "A captured input changed; inspect the upload and estimate again"
        )
        twin = coordinator_module.DuplicateRequestError("0123456789abcdef" * 2)
        for name, error in (
            ("_validate_mesh_bindings", changed),
            ("_refuse_unconfirmed_twin", twin),
        ):
            with self.subTest(refusal=name):
                self.ui_quote()
                coordinator = self.runtime.state.model_jobs.session._coordinator
                with patch.object(coordinator, name, side_effect=error):
                    if error is changed:
                        with self.assertRaisesRegex(
                            self.generation.PriceRefreshing,
                            "^This price no longer applies; nothing was sent",
                        ):
                            self.generation.submit_generation(bpy.context, "image")
                        self.assertEqual(self.lane.estimate_state, "PENDING")
                    else:
                        # A new price cannot clear an unconfirmed twin: the form names it.
                        with self.assertRaisesRegex(self.request_error, "^An identical request"):
                            self.generation.submit_generation(bpy.context, "image")
                        self.assertEqual(self.lane.estimate_state, "ERROR")
                        self.assertEqual(self.lane.estimate_error, str(twin))
                self.assertEqual((self.store.records(), self.paid), ((), []))

    def test_pump_redraws_on_projected_progress_change_and_not_on_idle_ticks(self):
        pump = submodule("blender.pump")
        self.remote_progress = 0.1
        result = self.mcp_submit(self.mcp_quote())
        self.deliver_results()
        owner = self.runtime.state.model_jobs
        request_id = result["local_id"]
        # Hold automatic polling while idle ticks are compared.
        owner._next_poll[request_id] = float("inf")
        with (
            patch.object(pump, "redraw") as redraw,
            patch.object(self.generation, "request_estimate"),
        ):
            pump._process()
            redraw.reset_mock()
            for _ in range(3):
                pump._process()
            redraw.assert_not_called()
            self.remote_progress = 0.6
            owner._next_poll[request_id] = 0.0
            # Queuing the refresh empties offered actions; that alone must not redraw.
            pump._process()
            self.assertIn(request_id, owner._commands)
            redraw.assert_not_called()
            owner._commands[request_id][1].result(5)
            pump._process()
            redraw.assert_called_once()
            self.assertEqual(owner.views[request_id].meta["remote"].percent, 60)
            pump._process()
            redraw.assert_called_once()
            # Rows without a reading still draw an offline line, so access changes redraw.
            del owner.views[request_id].meta["remote"]
            pump._process()
            redraw.reset_mock()
            with online_access(False):
                pump._process()
                redraw.assert_called_once()
                pump._process()
                redraw.assert_called_once()
        self.assertEqual(len(self.paid), 1)

    def test_native_cancellation_of_queued_submission_never_dispatches(self):
        # Different requests: an identical one is refused while another is in flight.
        prompts = [f"a teapot {index}" for index in range(3)]
        quotes = [self.mcp_quote(prompt=prompt) for prompt in prompts]
        self.release.clear()
        # Occupy both shared workers so the third approved submission stays queued.
        for quote, prompt in zip(quotes[:2], prompts[:2], strict=True):
            self.entered.clear()
            self.mcp_submit(quote, prompt=prompt)
            self.assertTrue(self.entered.wait(5))
        request_id = self.mcp_submit(quotes[2], prompt=prompts[2])["local_id"]
        self.runtime.sync_catalog_context()
        owner = self.runtime.state.model_jobs
        view = owner.views[request_id]
        self.assertIn(request_id, owner.submissions)
        self.assertEqual(self.store.get(request_id).state, self.storemod.JobState.PREPARED)
        self.assertEqual(view.meta["recovery_actions"], ("cancel_prepared",))
        result = bpy.ops.scenario.recover_job(
            context_id=self.runtime.state.job_context_id,
            request_id=request_id,
            expected_revision=view.meta["saved_revision"],
            action="cancel_prepared",
        )
        self.assertEqual(result, {"FINISHED"})
        self.release.set()
        self.settle()
        self.assertEqual(self.store.get(request_id).state, self.storemod.JobState.CANCELED)
        self.assertNotIn(request_id, owner.submissions)
        self.assertNotIn(request_id, owner._paused)
        self.assertEqual((view.status, view.error), ("canceled", None))
        self.assertEqual(len(self.paid), 2)

    def test_failed_record_read_after_a_failed_submission_clears_the_queued_entry(self):
        self.lose_response = True
        request_id = self.mcp_submit(self.mcp_quote())["local_id"]
        owner = self.runtime.state.model_jobs
        try:
            owner.submissions[request_id].result(5)
        except Exception:
            pass  # the lost response is the failed submission under test
        store = self.runtime.state.job_store
        read, failures = store.get, []

        def unreadable_once(identifier, *args, **kwargs):
            # Only the drained submission's first read fails; the view refresh reads normally.
            if identifier == request_id and not failures:
                failures.append(identifier)
                raise self.storemod.StoreError("synthetic unreadable record")
            return read(identifier, *args, **kwargs)

        with patch.object(store, "get", side_effect=unreadable_once):
            owner.poll()
        self.assertEqual(failures, [request_id])
        owner.poll()
        self.assertNotIn(request_id, owner.submissions)
        self.assertIn(request_id, owner._paused)
        view = owner.views[request_id]
        self.assertEqual(view.error, "Submission outcome is not confirmed; do not submit it again")
        self.assertEqual(view.meta["error_title"], "Submission not confirmed")
        self.assertEqual(
            view.meta["review_note"], submodule("blender.model_jobs").UNCONFIRMED_REVIEW
        )
        self.assertEqual(len(self.paid), 1)

    def test_uncertain_submission_has_no_recovery_dispatch_action(self):
        self.lose_response = True
        result = self.mcp_submit(self.mcp_quote())
        self.settle()
        calls = len(self.calls)
        for action in ("refresh", "resume", "cancel", "recover_download", "retry_receipt"):
            with self.subTest(action=action), self.assertRaises(self.request_error):
                self.recover(result["local_id"], action)
        self.assertEqual(len(self.calls), calls)
        self.assertEqual(len(self.paid), 1)

    def lane_price(self, lane="image"):
        """Ask the form for a price the way the pump does and deliver the outcome."""
        self.generation.request_estimate(bpy.context.scene, lane)
        for ticket in tuple(self.runtime.state.model_previews.values()):
            try:
                ticket.task.result(5)
            except Exception:
                pass  # The lane state below records the outcome.
        self.runtime.sync_catalog_context()
        return bpy.context.scene.scenario.lane_state(lane)

    def test_an_unconfirmed_request_refuses_an_identical_one_until_the_user_reviews_it(self):
        self.lose_response = True
        request_id = self.mcp_submit(self.mcp_quote())["local_id"]
        self.settle()
        self.lose_response = False
        self.assertEqual(self.store.get(request_id).state.value, "uncertain")
        with self.assertRaisesRegex(Exception, request_id[:8]):
            self.mcp_quote()
        state = self.lane_price()
        self.assertEqual(state.estimate_state, "ERROR")
        self.assertIn(request_id[:8], state.estimate_error)
        owner = self.runtime.state.model_jobs
        self.assertEqual(
            owner.actions(self.store.get(request_id)), ("find_cloud_job", "mark_reviewed")
        )
        model_jobs = submodule("blender.model_jobs")
        view = owner.views[request_id]
        # The native note names the next step; the dialog is titled for this state.
        self.assertEqual(
            (view.meta["error_title"], view.meta["review_note"]),
            ("Submission not confirmed", model_jobs.UNCONFIRMED_REVIEW),
        )
        # Only the user marks it, in Blender; MCP neither lists, accepts nor suggests it.
        status = self.tools.job_status({"job_id": request_id})
        self.assertNotIn("mark_reviewed", status["actions"])
        self.assertNotIn("Mark reviewed", status["error"])
        with self.assertRaisesRegex(Exception, "Only the user"):
            self.recover(request_id, "mark_reviewed")
        rows = submodule("blender.job_recovery").result_actions(owner.views[request_id])
        mark = next(item for item in rows if item.action == "mark_reviewed")
        self.assertEqual((mark.operator, mark.label), ("scenario.recover_job", "Mark reviewed"))
        result = bpy.ops.scenario.recover_job("EXEC_DEFAULT", **dict(mark.properties))
        self.assertEqual(result, {"FINISHED"})
        self.assertEqual(owner.actions(self.store.get(request_id)), ("find_cloud_job",))
        self.assertEqual(view.meta["review_note"], model_jobs.UNCONFIRMED_REVIEWED)
        self.assertNotIn("Mark reviewed", self.tools.job_status({"job_id": request_id})["error"])
        self.assertEqual(self.mcp_quote()["model_id"], self.model["id"])
        self.ui_quote()
        self.assertEqual(self.store.get(request_id).state.value, "uncertain")
        self.assertEqual(len(self.paid), 1)

    def cloud_job(self, job_id, *, model_id=None, after=1.5):
        """A listed cloud job created `after` seconds from now, as `jobs.list` returns it."""
        store = self.storemod
        return {
            "jobId": job_id,
            "jobType": "custom",
            "status": "in-progress",
            "createdAt": store.claim_time(time.time() + after),
            "metadata": {"input": {"modelId": model_id or self.model["id"], "prompt": "a teapot"}},
            "billing": {"cuCost": 0.25, "cuDiscount": 0},
        }

    def test_an_uncertain_submission_lists_candidates_and_links_only_the_users_choice(self):
        self.cloud_jobs = [
            self.cloud_job("cloud-later", after=40),
            self.cloud_job("cloud-close"),
            self.cloud_job("cloud-other-model", model_id="another-model"),
        ]
        self.lose_response = True
        request_id = self.mcp_submit(self.mcp_quote())["local_id"]
        self.settle()
        self.lose_response = False
        record = self.store.get(request_id)
        self.assertEqual(record.state.value, "uncertain")
        self.assertIsNotNone(record.claimed_at)
        listings = [r for r in self.calls if r.url.path.endswith("/v1/jobs")]
        # One automatic, read-only lookup: the model's job types, never a submission.
        self.assertEqual(len(listings), 1)
        self.assertEqual(listings[0].method, "GET")
        self.assertEqual(listings[0].url.params["types"], "custom,inference")
        owner = self.runtime.state.model_jobs
        self.assertEqual(
            owner.actions(record), ("find_cloud_job", "link_cloud_job", "mark_reviewed")
        )
        view = owner.views[request_id]
        self.assertEqual(view.meta["cloud_lookup"], "2 possible cloud jobs found")
        self.assertEqual(
            [item["job_id"] for item in view.meta["cloud_candidates"]],
            ["cloud-close", "cloud-later"],
        )
        # MCP sees the same candidates read-only and can neither link nor review.
        status = self.tools.job_status({"job_id": request_id})
        self.assertEqual(
            [item["job_id"] for item in status["cloud_candidates"]], ["cloud-close", "cloud-later"]
        )
        self.assertEqual(status["cloud_lookup"], "2 possible cloud jobs found")
        self.assertIn("find_cloud_job", status["actions"])
        self.assertNotIn("link_cloud_job", status["actions"])
        with self.assertRaisesRegex(Exception, "Only the user"):
            self.recover(request_id, "link_cloud_job")
        self.assertEqual(self.store.get(request_id), record)
        rows = submodule("blender.job_recovery").result_actions(view)
        note = next(item for item in rows if item.key == "cloud_lookup")
        self.assertEqual(note.label, "2 possible cloud jobs found")
        link = next(item for item in rows if item.action == "link_cloud_job")
        self.assertEqual(
            (link.operator, link.label), ("scenario.link_cloud_job", "Choose cloud job...")
        )
        properties = dict(link.properties)
        # Nothing is chosen by default; confirming without a choice links nothing.
        with self.assertRaisesRegex(RuntimeError, "Choose one cloud job first"):
            bpy.ops.scenario.link_cloud_job("EXEC_DEFAULT", **properties)
        self.assertEqual(self.store.get(request_id), record)
        # The chosen job has already finished on Scenario.
        self.result_fixture()
        self.assertEqual(
            bpy.ops.scenario.link_cloud_job("EXEC_DEFAULT", **properties, job_id="cloud-close"),
            {"FINISHED"},
        )
        self.settle_lookups()
        linked = self.store.get(request_id)
        self.assertEqual((linked.state.value, linked.remote_job_id), ("remote", "cloud-close"))
        self.assertNotIn(request_id, owner._paused)
        self.assertIsNone(view.meta["cloud_lookup"])
        # The linked job is polled and downloaded like any other saved job, but even
        # in the Image session that sent it, its results wait for explicit review.
        before = set(bpy.data.images)
        for _ in range(10):
            if self.store.get(request_id).state == self.storemod.JobState.READY:
                break
            owner._next_poll[request_id] = 0  # do not wait out the polling interval
            self.deliver_results()
        self.assertEqual(self.store.get(request_id).state, self.storemod.JobState.READY)
        self.assertEqual(set(bpy.data.images), before)
        self.assertEqual(len(self.paid), 1)
        retrievals = [r for r in self.calls if r.url.path.endswith("/jobs/cloud-close")]
        self.assertGreaterEqual(len(retrievals), 2)
        self.assertEqual({r.method for r in self.calls if "/jobs" in r.url.path}, {"GET"})

    def test_a_link_the_fresh_retrieval_refuses_saves_nothing_and_says_why(self):
        self.cloud_jobs = [self.cloud_job("cloud-close")]
        self.lose_response = True
        request_id = self.mcp_submit(self.mcp_quote())["local_id"]
        self.settle()
        self.lose_response = False
        record = self.store.get(request_id)
        owner = self.runtime.state.model_jobs
        # Scenario now reports another model for the chosen job.
        self.job_model_id = "another-model"
        rows = submodule("blender.job_recovery").result_actions(owner.views[request_id])
        link = next(item for item in rows if item.action == "link_cloud_job")
        self.assertEqual(
            bpy.ops.scenario.link_cloud_job(
                "EXEC_DEFAULT", **dict(link.properties), job_id="cloud-close"
            ),
            {"FINISHED"},
        )
        self.settle_lookups()
        self.assertEqual(self.store.get(request_id), record)
        self.assertEqual(
            owner.views[request_id].meta["cloud_lookup"],
            "This cloud job used another model; nothing was saved",
        )
        self.assertEqual(owner.views[request_id].meta["cloud_lookup_icon"], "ERROR")
        # A job the selected project cannot read is refused with that reason too.
        self.job_model_id = self.model["id"]
        self.missing_jobs.add("cloud-close")
        rows = submodule("blender.job_recovery").result_actions(owner.views[request_id])
        link = next(item for item in rows if item.action == "link_cloud_job")
        self.assertEqual(
            bpy.ops.scenario.link_cloud_job(
                "EXEC_DEFAULT", **dict(link.properties), job_id="cloud-close"
            ),
            {"FINISHED"},
        )
        self.settle_lookups()
        self.assertEqual(self.store.get(request_id), record)
        self.assertEqual(
            owner.views[request_id].meta["cloud_lookup"],
            "Scenario did not return the selected job in this project; nothing was saved",
        )
        self.assertEqual(len(self.paid), 1)

    def test_a_restarted_uncertain_job_looks_up_once_and_offline_sends_nothing(self):
        self.lose_response = True
        request_id = self.mcp_submit(self.mcp_quote())["local_id"]
        self.settle()
        self.lose_response = False
        self.runtime.state.reset()
        with online_access(False):
            calls = len(self.calls)
            owner = self.runtime.inspect_model_jobs()
            owner.poll()
            self.assertEqual(len(self.calls), calls)
            record = self.store.get(request_id)
            with self.assertRaisesRegex(Exception, "Online Access"):
                owner.control(request_id, record.revision, "find_cloud_job")
        self.cloud_jobs = [self.cloud_job("cloud-close")]
        # A poll before the pump refreshes the worker's permission snapshot reads
        # nothing and looks again on the next poll once access is allowed.
        owner.poll()
        self.settle_lookups()
        self.runtime.sync_catalog_context()
        self.settle_lookups()
        listings = [r for r in self.calls[calls:] if r.url.path.endswith("/v1/jobs")]
        self.assertEqual(len(listings), 1)
        self.assertEqual(owner.views[request_id].meta["cloud_lookup"], "1 possible cloud job found")
        owner.poll()
        self.settle_lookups()
        # Automatic lookup runs once per session; Find in cloud history looks again.
        self.assertEqual(len([r for r in self.calls[calls:] if r.url.path.endswith("/v1/jobs")]), 1)
        self.recover(request_id, "find_cloud_job")
        self.settle_lookups()
        self.assertEqual(len([r for r in self.calls[calls:] if r.url.path.endswith("/v1/jobs")]), 2)
        self.assertEqual(self.store.get(request_id).state.value, "uncertain")
        self.assertEqual(len(self.paid), 1)

    def use_project(self, project_id):
        self.expected_project = project_id
        self.prefs.project_id = project_id
        self.store = self.runtime.ensure_job_store()
        record = submodule("core.api.catalog").ModelRecord.from_api(self.model)
        self.generation.set_catalog([record], [record])

    def test_an_unconfirmed_request_blocks_only_its_own_project(self):
        self.addCleanup(setattr, self.prefs, "project_id", self.prefs.project_id)
        self.use_project("project-a")
        self.lose_response = True
        request_id = self.mcp_submit(self.mcp_quote())["local_id"]
        self.settle()
        self.lose_response = False
        self.assertEqual(self.store.get(request_id).state.value, "uncertain")
        with self.assertRaisesRegex(Exception, request_id[:8]):
            self.mcp_quote()
        # Another project is another credential scope with its own saved requests.
        self.use_project("project-b")
        self.mcp_submit(self.mcp_quote())
        self.settle()
        self.assertEqual(
            [request.url.params["projectId"] for request in self.paid], ["project-a", "project-b"]
        )

    def test_a_confirmed_job_does_not_block_an_identical_request(self):
        first = self.mcp_submit(self.mcp_quote())
        self.settle()
        self.assertEqual(self.store.get(first["local_id"]).state.value, "remote")
        self.mcp_submit(self.mcp_quote())
        self.settle()
        self.assertEqual(len(self.paid), 2)

    def test_a_price_check_that_returns_a_job_stops_automatic_prices(self):
        jobs_module, pump = submodule("blender.model_jobs"), submodule("blender.pump")
        self.addCleanup(submodule("core.api.sdk_adapter").ESTIMATE_STARTED_JOB.clear)
        self.dry_run_job = "started-1"
        state = self.lane_price()
        self.assertEqual(state.estimate_state, "ERROR")
        self.assertIn("job started-1", state.estimate_error)
        self.assertIn("Automatic prices are off until Blender restarts", state.estimate_error)
        self.assertTrue(jobs_module.automatic_estimates_stopped())
        calls = len(self.calls)
        # The pump no longer prices an edited form; it says why instead.
        submodule("blender.props").mark_estimate_dirty(state)
        state.estimate_dirty_at = submodule("blender.props").clock() - 10
        pump._process()
        self.assertEqual(
            (state.estimate_state, state.estimate_error), ("UNAVAILABLE", pump.ESTIMATES_STOPPED)
        )
        self.assertEqual(len(self.calls), calls)
        # An explicit agent price is refused the same way; nothing is ever submitted.
        with self.assertRaisesRegex(Exception, "job started-1"):
            self.mcp_quote()
        self.assertEqual((self.paid, self.store.records()), ([], ()))

    def test_a_superseded_price_check_that_returned_a_job_still_stops_automatic_prices(self):
        jobs_module = submodule("blender.model_jobs")
        self.addCleanup(submodule("core.api.sdk_adapter").ESTIMATE_STARTED_JOB.clear)
        self.dry_run_job = "started-2"
        scene = bpy.context.scene
        self.generation.request_estimate(scene, "image")
        for ticket in tuple(self.runtime.state.model_previews.values()):
            try:
                ticket.task.result(5)
            except Exception:
                pass  # The answer below is discarded unread, as a superseded price is.
        # The form moved on before the answer was delivered, so finish_quote never reads it.
        scene.scenario.lane_state("image").estimate_key = "superseded"
        self.runtime.sync_catalog_context()
        self.assertEqual(self.runtime.state.model_previews, {})
        self.assertTrue(jobs_module.automatic_estimates_stopped())
        self.assertEqual((self.paid, self.store.records()), ([], ()))

    def pump_until_priced(self, lane="image"):
        """Run the pump as Blender would and deliver any quote it asked for."""
        pump = submodule("blender.pump")
        for _ in range(5):
            pump._process()
            for ticket in tuple(self.runtime.state.model_previews.values()):
                try:
                    ticket.task.result(5)
                except Exception:
                    pass  # The lane state records the outcome.
            self.runtime.sync_catalog_context()
        return bpy.context.scene.scenario.lane_state(lane)

    def repeat(self, lane="image"):
        return self.runtime.state.repeats.get((bpy.context.scene.session_uid, lane))

    def test_an_unchanged_form_offers_generate_again_after_a_short_delay(self):
        panels = submodule("blender.panels")
        self.ui_quote()
        state = bpy.context.scene.scenario.lane_state("image")
        label = panels.generate_button_text(state)
        self.release.clear()
        self.generation.submit_generation(bpy.context, "image")
        # While the job is being sent, the form keeps its price and Generate stays off.
        self.assertEqual(panels.generate_button_text(state), label)
        self.assertFalse(panels.generate_enabled(state, "image"))
        dry_runs = len([c for c in self.calls if c.url.params.get("dryRun") == "true"])
        self.pump_until_priced()
        self.assertEqual(
            len([c for c in self.calls if c.url.params.get("dryRun") == "true"]), dry_runs
        )
        self.release.set()
        self.settle()
        state = self.pump_until_priced()
        # Confirmed: a fresh free quote is ready, but the delay still holds Generate.
        self.assertEqual(state.estimate_state, "READY")
        self.assertEqual(panels.generate_button_text(state), label)
        self.assertFalse(panels.generate_enabled(state, "image"))
        # Every path into Generate honours the hold, not only the drawn button.
        with self.assertRaisesRegex(self.request_error, "available again in a moment"):
            self.generation.submit_generation(bpy.context, "image")
        self.repeat().not_before = 0.0
        self.pump_until_priced()
        self.assertIsNone(self.repeat())
        self.assertTrue(panels.generate_enabled(state, "image"))
        self.generation.submit_generation(bpy.context, "image")
        self.settle()
        self.assertEqual(len(self.paid), 2)

    def test_a_repeat_ends_with_its_scope_its_scene_or_stopped_pricing(self):
        self.ui_quote()
        self.generation.submit_generation(bpy.context, "image")
        self.settle()
        self.generation.clear_catalog()  # credentials or project changed
        self.assertIsNone(self.repeat())
        record = submodule("core.api.catalog").ModelRecord.from_api(self.model)
        self.generation.set_catalog([record], [record])  # the new scope's catalog
        repeats = self.runtime.state.repeats
        repeats[(-1, "image")] = self.generation.Repeat("gone", 0.0)  # a removed scene
        self.pump_until_priced()
        self.assertNotIn((-1, "image"), repeats)
        self.addCleanup(submodule("core.api.sdk_adapter").ESTIMATE_STARTED_JOB.clear)
        self.ui_quote()
        self.generation.submit_generation(bpy.context, "image")
        self.settle()
        submodule("core.api.sdk_adapter").ESTIMATE_STARTED_JOB.set()
        state = self.pump_until_priced()
        # With automatic prices stopped, the form just stays idle: no error after a send.
        self.assertIsNone(self.repeat())
        self.assertEqual((state.estimate_state, state.estimate_error), ("IDLE", ""))

    def test_an_offline_moment_keeps_the_repeat_waiting(self):
        self.ui_quote()
        self.generation.submit_generation(bpy.context, "image")
        self.settle()
        with online_access(False):
            state = self.pump_until_priced()
            self.assertIsNotNone(self.repeat())
            self.assertEqual(state.estimate_state, "IDLE")
        state = self.pump_until_priced()
        self.assertEqual(state.estimate_state, "READY")
        self.assertFalse(submodule("blender.panels").generate_enabled(state, "image"))

    def test_an_edit_while_waiting_prices_the_new_form_normally(self):
        panels = submodule("blender.panels")
        self.ui_quote()
        self.generation.submit_generation(bpy.context, "image")
        self.settle()
        state = bpy.context.scene.scenario.lane_state("image")
        state.prompt = "a lamp"  # another request now
        self.assertEqual(panels.generate_button_text(state), "Generate  (estimating...)")
        state.estimate_dirty_at = submodule("blender.props").clock() - 10  # past the debounce
        state = self.pump_until_priced()
        self.assertIsNone(self.repeat())
        self.assertEqual(state.estimate_state, "READY")
        self.assertTrue(panels.generate_enabled(state, "image"))

    def test_a_lost_submission_offers_no_repeat_and_names_the_earlier_request(self):
        panels = submodule("blender.panels")
        self.lose_response = True
        self.ui_quote()
        record = self.generation.submit_generation(bpy.context, "image")
        self.settle()
        self.lose_response = False
        self.repeat().not_before = 0.0
        state = self.pump_until_priced()
        self.assertEqual(state.estimate_state, "ERROR")
        self.assertIn(record.local_id[:8], state.estimate_error)
        self.assertFalse(panels.generate_enabled(state, "image"))
        self.assertEqual(len(self.paid), 1)

    def test_shared_wait_does_not_block_main_thread_result_delivery(self):
        self.result_fixture()
        result = self.mcp_submit(self.mcp_quote())
        deferred = self.tools.wait_for_job({"job_id": result["local_id"], "timeout": 5})
        with ThreadPoolExecutor(max_workers=1) as worker:
            waiting = worker.submit(deferred.run)
            self.assertFalse(waiting.done())
            self.deliver_results()
            waiting.result(5)
        self.assertEqual(deferred.finish(None)["status"], "applied")
        self.assertEqual(len(self.paid), 1)

    def test_shared_wait_rejects_context_change_without_cancelling_generation(self):
        result = self.mcp_submit(self.mcp_quote())
        self.deliver_results()
        deferred = self.tools.wait_for_job({"job_id": result["local_id"], "timeout": 0.01})
        with ThreadPoolExecutor(max_workers=1) as worker:
            worker.submit(deferred.run).result(5)
        self.prefs.api_secret = "different-fixture-secret"
        with self.assertRaises(self.request_error):
            deferred.finish(None)
        self.assertEqual(self.cancel_calls, [])
        self.assertEqual(len(self.paid), 1)

    def test_shared_wait_stops_with_mcp_without_cancelling_generation(self):
        result = self.mcp_submit(self.mcp_quote())
        self.deliver_results()
        server = Mock(running=True)
        self.runtime.state.mcp = server
        deferred = self.tools.wait_for_job({"job_id": result["local_id"], "timeout": 5})
        with ThreadPoolExecutor(max_workers=1) as worker:
            waiting = worker.submit(deferred.run)
            server.running = False
            with self.assertRaisesRegex(self.request_error, "wait stopped"):
                waiting.result(2)
        with self.assertRaises(self.request_error):
            deferred.finish(None)
        self.assertEqual(self.cancel_calls, [])
        self.assertEqual(len(self.paid), 1)
        self.assertEqual(self.store.get(result["local_id"]).state, self.storemod.JobState.REMOTE)

    def test_explicit_interrupted_download_recovery_uses_receipts_without_network(self):
        self.result_fixture()
        result = self.mcp_submit(self.mcp_quote())
        transition = self.store.transition

        def fail(*args, **kwargs):
            if kwargs.get("state") == self.storemod.JobState.READY:
                raise self.storemod.StoreError("synthetic interrupted final receipt")
            return transition(*args, **kwargs)

        with patch.object(self.store, "transition", side_effect=fail):
            self.deliver_results()
        self.assertEqual(
            self.store.get(result["local_id"]).state, self.storemod.JobState.DOWNLOADING
        )
        before = set(bpy.data.images), len(self.calls), len(self.downloads)
        with online_access(False):
            status = self.recover(result["local_id"], "recover_download")
        self.assertEqual(status["status"], "ready")
        self.assertEqual((set(bpy.data.images), len(self.calls), len(self.downloads)), before)
        self.assertEqual(len(self.paid), 1)

    def test_mcp_import_receipt_retry_never_reimports_images(self):
        self.result_fixture()
        result = self.mcp_submit(self.mcp_quote())
        transition = self.store.transition

        def fail(*args, **kwargs):
            if kwargs.get("state") == self.storemod.JobState.APPLIED:
                raise self.storemod.StoreError("synthetic interrupted application receipt")
            return transition(*args, **kwargs)

        with patch.object(self.store, "transition", side_effect=fail):
            self.deliver_results()
        self.assertEqual(self.store.get(result["local_id"]).state, self.storemod.JobState.APPLYING)
        before = set(bpy.data.images), len(self.calls), len(self.downloads)
        status = self.recover(result["local_id"], "retry_receipt")
        self.assertEqual(status["status"], "applied")
        self.assertEqual((set(bpy.data.images), len(self.calls), len(self.downloads)), before)
        with self.assertRaises(self.request_error):
            self.recover(result["local_id"], "retry_receipt")
        self.assertEqual(len(self.paid), 1)

    def ui_quote(self, lane="image"):
        self.generation.request_estimate(bpy.context.scene, lane)
        for ticket in tuple(self.runtime.state.model_previews.values()):
            ticket.task.result(5)
        self.runtime.sync_catalog_context()
        state = bpy.context.scene.scenario.lane_state(lane)
        self.assertEqual(state.estimate_state, "READY", state.estimate_error)

    def configure_ui_lane(self, lane):
        inputs = [{"name": "prompt", "type": "string", "required": True, "prompt": True}]
        if lane == "edit3d":
            inputs.append({"name": "mesh", "type": "file", "kind": "3d", "required": True})
            bpy.ops.mesh.primitive_cube_add()
        elif lane in ("render_image", "render_video"):
            inputs.append(
                {
                    "name": "reference",
                    "type": "file_array",
                    "kind": "image" if lane == "render_image" else "video",
                }
            )
        self.model["inputs"] = inputs
        record = submodule("core.api.catalog").ModelRecord.from_api(self.model)
        self.runtime.state.records[record.id] = record
        self.generation._schemas.pop(record.id, None)
        self.runtime.set_enum_items(("models", lane), [(record.id, record.name, "")])
        state = bpy.context.scene.scenario.lane_state(lane)
        state.model_id = record.id
        self.generation.on_model_changed(bpy.context, state)
        state.prompt = "a teapot"
        if lane == "edit3d":
            ref = state.references.add()
            ref.param_name, ref.source, ref.asset_id = "mesh", "ASSET", "uploaded-mesh"
        return state

    def use_model(self, model):
        """Load one more model record, as a catalog warmup would."""
        record = submodule("core.api.catalog").ModelRecord.from_api(model)
        self.extra_models[record.id] = model
        self.runtime.state.records[record.id] = record
        self.generation._schemas.pop(record.id, None)
        return record.id

    def lane_model(self, lane):
        if lane == "panorama":
            return self.use_model(self.panorama_model)
        return self.model["id"]

    def mcp_quote(self, lane="image", prompt="a teapot"):
        parameters = {"prompt": prompt}
        if lane in {"render_image", "render_video"}:
            state = self.configure_ui_lane(lane)
            references = submodule("blender.render_references")
            if not references.slot(state, references.SCENE):
                ref = state.references.add()
                ref.param_name, ref.source, ref.asset_id = "reference", "ASSET", "scene-snapshot"
                ref[references.ROLE] = references.SCENE
            parameters = {}
        # Other test classes borrow this helper without lane_model; only panorama needs it.
        model_id = self.lane_model(lane) if lane == "panorama" else self.model["id"]
        deferred = self.tools.estimate_cost(
            {"model_id": model_id, "parameters": parameters, "lane": lane}
        )
        return deferred.finish(deferred.run())

    def render_form_lane(self, lane):
        """A configured render form with an uploaded scene snapshot, ready to price."""
        state = self.configure_ui_lane(lane)
        references = submodule("blender.render_references")
        ref = state.references.add()
        ref.param_name, ref.source, ref.asset_id = "reference", "ASSET", "scene-snapshot"
        ref[references.ROLE] = references.SCENE
        return state

    def catalog_reads(self):
        """Description reads use the catalog worker this harness otherwise refuses."""
        manager = submodule("core.jobs.manager").JobManager(None, None)
        self.addCleanup(manager.join, 5)
        self.addCleanup(manager.shutdown)
        self.runtime.state.manager = manager
        self.enterContext(patch.object(self.runtime, "ensure_manager", return_value=manager))

    def forget_description(self):
        """Keep only the list entry, as before this session's first read of the model."""
        listed = {key: self.model[key] for key in ("id", "name", "type", "capabilities")}
        model_id = self.model["id"]
        self.runtime.state.records[model_id] = submodule("core.api.catalog").ModelRecord.from_api(
            listed
        )
        self.generation._schemas.pop(model_id, None)
        self.assertIsNone(self.generation.schema_for(model_id))
        # An earlier read leaves its row in the connection's cache, which would answer at once.
        catalog = self.runtime.ensure_catalog()
        with catalog._condition:
            catalog._records.pop(model_id, None)
        self.assertIsNone(catalog.load_cached(model_id))

    def mcp_call(self, name, arguments):
        response = mcp_call(name, arguments)
        self.assertNotIn("error", response)
        return response["result"]

    def mcp_submit(self, quote, prompt="a teapot", **changes):
        args = dict(
            lane=quote["lane"],
            model_id=quote["model_id"],
            parameters={}
            if quote["lane"] in {"render_image", "render_video"}
            else {"prompt": prompt},
            quote_id=quote["quote_id"],
            approved_cost=quote["cu_cost_exact"],
        )
        return self.tools.generate(dict(args, **changes))

    def settle(self):
        owner = self.runtime.state.model_jobs
        for task in tuple(owner.submissions.values()):
            try:
                task.result(5)
            except Exception:
                pass  # Stored state and the assertions below establish the outcome.
        self.runtime.sync_catalog_context()
        # Film and first-frame tests borrow settle without this class's helpers.
        ModelGenerationTests.settle_lookups(self)

    def settle_lookups(self):
        """Finish the read-only cloud lookups and links an unconfirmed submission starts."""
        model_jobs = submodule("blender.model_jobs")
        owner = self.runtime.state.model_jobs
        for _ in range(10):
            pending = [
                task
                for command, task in tuple(owner._commands.values())
                if command in (model_jobs.FIND, model_jobs.LINK)
            ]
            if not pending:
                return
            for task in pending:
                try:
                    task.result(5)
                except Exception:
                    pass  # The owner records the outcome when it drains the task.
            self.runtime.sync_catalog_context()
        self.fail("Cloud lookup did not settle")

    def test_ui_and_mcp_use_same_exact_quote_claim_and_payload_once(self):
        self.ui_quote()
        ui = self.generation.submit_generation(bpy.context, "image")
        self.settle()
        with self.assertRaises((self.request_error, self.origin_error)):
            self.generation.submit_generation(bpy.context, "image")
        quote = self.mcp_quote()
        mcp = self.mcp_submit(quote)
        self.settle()
        with self.assertRaises((self.request_error, self.origin_error)):
            self.mcp_submit(quote)
        self.assertEqual(len(self.paid), 2)
        self.assertEqual(self.paid[0].content, self.paid[1].content)
        self.assertEqual(json.loads(self.paid[0].content), {"prompt": "a teapot"})
        for reference in (ui.local_id, mcp["local_id"]):
            saved = self.store.get(reference)
            self.assertEqual(saved.state, self.storemod.JobState.REMOTE)
            self.assertEqual(saved.intent.quote_cost, "0.1234567890123456789")
            self.assertEqual(
                self.tools.job_status({"job_id": reference})["job_id"], saved.remote_job_id
            )
        self.assertIsNone(self.runtime.state.manager)

    def test_native_generate_operator_consumes_the_displayed_quote(self):
        self.ui_quote()
        self.assertEqual(bpy.ops.scenario.generate(lane="image"), {"FINISHED"})
        self.settle()
        with self.assertRaisesRegex(RuntimeError, "fresh price"):
            bpy.ops.scenario.generate(lane="image")
        self.assertEqual(len(self.paid), 1)

    def generate_operator(self):
        """Generate as its button runs it (invoke, then execute), with a recording confirmation."""
        cls = submodule("blender.operators").SCENARIO_OT_generate
        operator = SimpleNamespace(lane="image", report=MagicMock())
        operator.execute = lambda context: cls.execute(operator, context)
        confirm = MagicMock(return_value={"RUNNING_MODAL"})
        context = SimpleNamespace(
            scene=bpy.context.scene, window_manager=SimpleNamespace(invoke_confirm=confirm)
        )
        return cls, operator, context, confirm

    def test_generate_stays_out_of_repeat_last_and_the_operator_history(self):
        # Blender keeps only REGISTER operators there; Repeat Last would spend without a click.
        cls = submodule("blender.operators").SCENARIO_OT_generate
        self.assertFalse({"REGISTER", "UNDO"} & set(cls.bl_options), cls.bl_options)

    def test_generate_at_or_below_the_threshold_submits_without_a_dialog(self):
        self.dry_run_costs[self.model["id"]] = "500"
        self.ui_quote()
        cls, operator, context, confirm = self.generate_operator()
        self.assertEqual(cls.invoke(operator, context, None), {"FINISHED"})
        self.settle()
        confirm.assert_not_called()
        self.assertEqual(len(self.paid), 1)

    def test_generate_above_the_threshold_names_the_model_and_exact_price_first(self):
        self.dry_run_costs[self.model["id"]] = "500.5"
        self.ui_quote()
        cls, operator, context, confirm = self.generate_operator()
        self.assertEqual(cls.invoke(operator, context, None), {"RUNNING_MODAL"})
        confirm.assert_called_once_with(
            operator,
            None,
            title="Generate with Shared image?",
            message="Exact price: 500.5 CU",
            confirm_text="Generate",
        )
        self.settle()
        self.assertEqual((self.paid, self.lane.estimate_state), ([], "READY"))
        # Generate in the dialog spends the quote it named, once.
        self.assertEqual(cls.execute(operator, context), {"FINISHED"})
        self.settle()
        self.assertEqual(len(self.paid), 1)

    def test_a_price_that_changed_under_the_dialog_is_refused_without_spending(self):
        self.dry_run_costs[self.model["id"]] = "500.5"
        self.ui_quote()
        cls, operator, context, confirm = self.generate_operator()
        self.assertEqual(cls.invoke(operator, context, None), {"RUNNING_MODAL"})
        # Repriced while the dialog is open: the dialog names a price the form no longer offers.
        self.dry_run_costs[self.model["id"]] = "600"
        self.ui_quote()
        self.assertEqual(cls.execute(operator, context), {"CANCELLED"})
        operator.report.assert_called_once_with({"ERROR"}, self.generation.PRICE_CHANGED)
        self.settle()
        self.assertEqual(self.paid, [])
        # The new price stays on the form to review and generate again.
        self.assertEqual(self.lane.estimate_state, "READY")
        self.assertEqual(self.lane.estimate_cu, 600.0)

    def test_a_zero_threshold_confirms_every_generate(self):
        saved = self.prefs.confirm_above_cu
        self.addCleanup(setattr, self.prefs, "confirm_above_cu", saved)
        self.prefs.confirm_above_cu = 0
        self.ui_quote()
        cls, operator, context, confirm = self.generate_operator()
        self.assertEqual(cls.invoke(operator, context, None), {"RUNNING_MODAL"})
        message = confirm.call_args.kwargs["message"]
        self.assertEqual(message, "Exact price: 0.1234567890123456789 CU")
        self.assertEqual(self.paid, [])

    def test_jobs_panel_totals_the_exact_quotes_of_accepted_jobs_only(self):
        # A lost response has no job to count yet, though Scenario may have run it.
        self.lose_response = True
        self.mcp_submit(self.mcp_quote(prompt="a lamp"), prompt="a lamp")
        self.settle()
        self.lose_response = False
        self.assertEqual(self.runtime.session_spend_label(), "")
        self.ui_quote()
        self.assertEqual(bpy.ops.scenario.generate(lane="image"), {"FINISHED"})
        self.settle()
        spend = self.runtime.state.session_spend
        self.assertEqual(spend.snapshot(), (Decimal("0.1234567890123456789"), 1))
        _, jobs, _, _ = draw_job_panels()
        self.assertIn("This session: 0.123 CU across 1 job", drawn_texts(jobs))
        # An agent's accepted job in this Blender counts too.
        self.mcp_submit(self.mcp_quote(prompt="a chair"), prompt="a chair")
        self.settle()
        self.assertEqual(spend.snapshot(), (Decimal("0.2469135780246913578"), 2))
        self.assertEqual(self.runtime.session_spend_label(), "This session: 0.247 CU across 2 jobs")
        self.assertEqual(len(self.paid), 3)

    def test_confirmed_receipt_clears_transient_submission_warning(self):
        self.ui_quote()
        self.release.clear()
        view = self.generation.submit_generation(bpy.context, "image")
        self.assertTrue(self.entered.wait(5))
        self.runtime.sync_catalog_context()
        self.assertIsNotNone(view.error)
        self.release.set()
        self.settle()
        self.assertIsNone(view.error)
        self.assertEqual(view.status, "in-progress")
        self.assertEqual(len(self.paid), 1)

    def test_failed_intent_receipt_consumes_quote_without_dispatch(self):
        quote = self.mcp_quote()
        create = self.store.create

        def committed_failure(intent):
            create(intent)
            raise self.storemod.StoreError("synthetic lost write acknowledgement")

        with patch.object(self.store, "create", side_effect=committed_failure):
            with self.assertRaises(self.storemod.StoreError):
                self.mcp_submit(quote)
        with self.assertRaises(self.request_error):
            self.mcp_submit(quote)
        self.assertEqual(len(self.store.records()), 1)
        self.assertEqual(self.store.records()[0].state, self.storemod.JobState.PREPARED)
        self.assertEqual(self.paid, [])

    def test_generate_after_a_scene_change_prices_the_form_again(self):
        panels = submodule("blender.panels")
        props = submodule("blender.props")
        refresh = submodule("core.jobs.quote_refresh")
        self.ui_quote()
        ticket = self.runtime.state.estimates[self.lane.estimate_key]
        self.runtime.state.job_session.invalidate_scene(bpy.context.scene)
        # Generate before the pump noticed: a warning, not an error the form keeps.
        self.assertEqual(bpy.ops.scenario.generate(lane="image"), {"CANCELLED"})
        self.assertEqual(self.lane.last_error, "")
        self.assertEqual((self.store.records(), self.paid), ((), []))
        self.assertNotIn(ticket.identifier, self.runtime.state.model_jobs.quotes)
        self.assertEqual(self.lane.estimate_state, "PENDING")
        self.assertEqual(panels.generate_button_text(self.lane), "Generate  (estimating...)")
        self.assertFalse(panels.generate_enabled(self.lane, "image"))
        self.assertEqual(self.generation.repricing_note(self.lane), refresh.SCENE_CHANGED)
        layout = MagicMock()
        panels.draw_generate_row(layout, self.lane, "image")
        layout.label.assert_any_call(text=refresh.SCENE_CHANGED, icon="TIME")
        self.assertEqual(
            submodule("blender.composer.draw").status_note(self.lane), refresh.SCENE_CHANGED
        )
        with self.assertRaisesRegex(self.request_error, "fresh price"):
            self.generation.submit_generation(bpy.context, "image")
        with patch.object(props, "clock", return_value=props.clock() + 10):
            state = self.pump_until_priced()
        self.assertEqual(state.estimate_state, "READY", state.estimate_error)
        self.assertEqual(self.generation.repricing_note(state), "")
        self.assertTrue(panels.generate_enabled(state, "image"))
        self.generation.submit_generation(bpy.context, "image")
        self.settle()
        self.assertEqual(len(self.paid), 1)

    def test_the_pump_prices_again_a_price_the_scene_changed_after(self):
        pump = submodule("blender.pump")
        props = submodule("blender.props")
        self.ui_quote()
        session = self.runtime.state.job_session
        dry_runs = len(self.dry_runs())
        start = props.clock()
        session.invalidate_scene(bpy.context.scene)
        with patch.object(props, "clock", return_value=start):
            pump._process()
        self.assertEqual(self.lane.estimate_state, "PENDING")
        self.assertFalse(self.runtime.state.estimates)
        # While the scene keeps changing, as in a drag or playback, nothing is requested.
        for step in range(1, 6):
            session.invalidate_scene(bpy.context.scene)
            with patch.object(props, "clock", return_value=start + step):
                pump._process()
            self.assertEqual(self.lane.estimate_key, "")
        self.assertEqual(len(self.dry_runs()), dry_runs)
        with patch.object(props, "clock", return_value=start + 10):
            state = self.pump_until_priced()
        self.assertEqual(state.estimate_state, "READY", state.estimate_error)
        self.assertEqual(len(self.dry_runs()), dry_runs + 1)
        self.assertEqual(self.runtime.state.reprices, {})

    def test_the_pump_redraws_when_a_requested_price_arrives_and_not_on_idle_ticks(self):
        pump = submodule("blender.pump")
        self.generation.request_estimate(bpy.context.scene, "image")
        self.lane.estimate_dirty_at = 0.0  # requested: nothing waits for the debounce
        # Hold the answered quote back so the ticks before its delivery can be compared.
        held = dict(self.runtime.state.model_previews)
        for ticket in held.values():
            ticket.task.result(5)
        self.runtime.state.model_previews.clear()
        with patch.object(pump, "redraw") as redraw:
            pump._process()
            redraw.reset_mock()
            for _ in range(3):
                pump._process()
            self.assertEqual(self.lane.estimate_state, "PENDING")
            redraw.assert_not_called()
            # The tick delivers the price in context maintenance, outside its own steps;
            # the Generate button and the composer said "estimating" until something redrew.
            self.runtime.state.model_previews.update(held)
            pump._process()
            self.assertEqual(self.lane.estimate_state, "READY", self.lane.estimate_error)
            redraw.assert_called_once()
            for _ in range(3):
                pump._process()
            redraw.assert_called_once()

    def test_a_price_revoked_while_it_is_requested_is_requested_again(self):
        props = submodule("blender.props")
        refresh = submodule("core.jobs.quote_refresh")
        self.generation.request_estimate(bpy.context.scene, "image")
        self.runtime.state.job_session.invalidate_scene(bpy.context.scene)
        for ticket in tuple(self.runtime.state.model_previews.values()):
            try:
                ticket.task.result(5)
            except Exception:
                pass  # The worker may refuse the changed origin itself.
        self.runtime.sync_catalog_context()
        self.assertEqual(self.lane.estimate_state, "PENDING")
        self.assertEqual(self.generation.repricing_note(self.lane), refresh.SCENE_CHANGED)
        with patch.object(props, "clock", return_value=props.clock() + 10):
            state = self.pump_until_priced()
        self.assertEqual(state.estimate_state, "READY", state.estimate_error)

    def test_lost_ui_intent_receipt_clears_ready_price_without_replay(self):
        self.ui_quote()
        create = self.store.create

        def committed_failure(intent):
            create(intent)
            raise self.storemod.StoreError("synthetic lost write acknowledgement")

        with patch.object(self.store, "create", side_effect=committed_failure):
            with self.assertRaises(self.request_error):
                self.generation.submit_generation(bpy.context, "image")
        self.assertEqual(self.lane.estimate_state, "ERROR")
        with self.assertRaisesRegex(self.request_error, "fresh price"):
            self.generation.submit_generation(bpy.context, "image")
        self.assertEqual(len(self.store.records()), 1)
        self.assertEqual(self.paid, [])

    def test_cache_pressure_preserves_ui_and_mcp_approvals(self):
        self.ui_quote()
        quotes = [self.mcp_quote() for _ in range(127)]
        with self.assertRaisesRegex(self.request_error, "retained estimates"):
            self.mcp_quote()
        self.generation.submit_generation(bpy.context, "image")
        self.settle()
        # The consumed UI handle can be reclaimed; the oldest MCP approval
        # remains valid after another quote is admitted.
        self.mcp_quote()
        self.mcp_submit(quotes[0])
        self.settle()
        self.assertEqual(len(self.paid), 2)

    def test_ui_repricing_releases_superseded_approval(self):
        self.ui_quote()
        owner = self.runtime.state.model_jobs
        previous = self.runtime.state.estimates[self.lane.estimate_key]
        self.ui_quote()
        self.assertNotIn(previous.identifier, owner.quotes)
        self.assertEqual(len(owner.quotes), 1)

    def test_repeated_form_edits_release_only_obsolete_ui_quotes(self):
        video = self.configure_ui_lane("video")
        self.configure_ui_lane("audio")
        self.ui_quote("audio")
        audio_key = bpy.context.scene.scenario.lane_state("audio").estimate_key
        audio_ticket = self.runtime.state.estimates[audio_key]
        mcp = self.mcp_quote()
        owner = self.runtime.state.model_jobs
        for index in range(130):
            video.prompt = f"edited prompt {index}"
            self.assertEqual(video.estimate_key, "")
            self.ui_quote("video")
            self.assertEqual(len(owner.quotes), 3)
            self.assertEqual(len(self.runtime.state.estimates), 2)
        self.assertIs(owner.quotes[audio_ticket.identifier], audio_ticket)
        self.assertIn(mcp["quote_id"], owner.quotes)
        video.prompt = "unfinished next edit"
        self.generation.process_model_jobs()
        self.assertEqual(len(owner.quotes), 2)
        self.assertEqual(set(self.runtime.state.estimates), {audio_key})
        self.assertEqual(self.paid, [])

    def test_missing_changed_or_unapproved_quote_cannot_spend(self):
        with self.assertRaises((self.request_error, self.origin_error)):
            self.generation.submit_generation(bpy.context, "image")
        quote = self.mcp_quote()
        for changes in (
            {"quote_id": "unknown"},
            {"approved_cost": "0"},
            {"parameters": {"prompt": "changed"}},
            {"approved_cost": float(quote["cu_cost_exact"])},
        ):
            with (
                self.subTest(changes=changes),
                self.assertRaises((self.request_error, self.origin_error)),
            ):
                self.mcp_submit(quote, **changes)
        self.assertEqual(self.store.records(), ())
        self.assertEqual(self.paid, [])
        self.ui_quote()
        self.lane.prompt = "changed after display"
        with self.assertRaises((self.request_error, self.origin_error)):
            self.generation.submit_generation(bpy.context, "image")
        self.assertEqual(self.paid, [])

    def test_lost_response_is_durable_uncertainty_and_never_replays(self):
        self.lose_response = True
        quote = self.mcp_quote()
        result = self.mcp_submit(quote)
        self.settle()
        request_id = result["local_id"]
        self.assertEqual(self.store.get(request_id).state, self.storemod.JobState.UNCERTAIN)
        with self.assertRaises((self.request_error, self.origin_error)):
            self.mcp_submit(quote)
        self.runtime.state.reset()
        self.assertEqual(self.tools.job_status({"job_id": request_id})["status"], "uncertain")
        self.assertEqual(len(self.paid), 1)

    def test_storage_claim_failure_stops_sdk_dispatch(self):
        quote = self.mcp_quote()
        with patch.object(
            self.store,
            "transition",
            side_effect=self.storemod.StoreError("synthetic storage failure"),
        ):
            result = self.mcp_submit(quote)
            self.settle()
        self.assertEqual(self.paid, [])
        self.assertEqual(self.store.get(result["local_id"]).state, self.storemod.JobState.PREPARED)
        with self.assertRaises((self.request_error, self.origin_error)):
            self.mcp_submit(quote)

    def test_mcp_approval_survives_a_catalog_load_that_seeds_forms(self):
        from helpers import FIXTURES

        quote = self.mcp_quote()
        catalog = submodule("core.api.catalog")
        fixture = json.loads((FIXTURES / "models" / "model_openai-gpt-image-2.json").read_text())
        records = [
            catalog.ModelRecord.from_api(fixture["model"]),
            catalog.ModelRecord.from_api(self.model),
        ]
        self.generation.set_catalog(records, records)
        # The form now shows another model whose defaults were seeded.
        self.assertEqual(self.lane.model_id, "model_openai-gpt-image-2")
        self.assertTrue(self.lane.params)
        bpy.context.view_layer.update()
        self.mcp_submit(quote)
        self.settle()
        self.assertEqual(len(self.paid), 1)

    def test_scene_change_and_retired_credentials_reject_quotes(self):
        quote = self.mcp_quote()
        self.runtime.state.job_session.invalidate_scene(bpy.context.scene)
        with self.assertRaisesRegex(self.request_error, "scene changed after this estimate"):
            self.mcp_submit(quote)
        self.assertEqual(self.store.records(), ())
        quote = self.mcp_quote()
        self.prefs.api_secret = "other-synthetic-secret"
        with self.assertRaises((self.request_error, self.origin_error)):
            self.mcp_submit(quote)
        self.assertEqual(self.paid, [])

    def test_inflight_receipt_stays_in_original_scope_after_switch(self):
        quote = self.mcp_quote()
        self.release.clear()
        result = self.mcp_submit(quote)
        old_owner = self.runtime.state.model_jobs
        task = old_owner.submissions[result["local_id"]]
        self.assertTrue(self.entered.wait(5))
        self.prefs.api_secret = "other-synthetic-secret"
        self.release.set()
        task.result(5)
        self.assertEqual(self.store.get(result["local_id"]).state, self.storemod.JobState.REMOTE)
        self.assertEqual(self.tools.list_local_jobs({})["jobs"], [])
        self.assertEqual(self.runtime.state.jobs_view, [])
        self.assertEqual(len(self.paid), 1)

    def test_project_change_rejects_both_ready_prices_without_dispatch(self):
        self.addCleanup(setattr, self.prefs, "project_id", self.prefs.project_id)
        self.ui_quote()
        quote = self.mcp_quote()
        self.prefs.project_id = "project-a"
        self.assertNotEqual(self.lane.estimate_state, "READY")
        with self.assertRaises((self.request_error, self.origin_error)):
            self.mcp_submit(quote)
        with self.assertRaises((self.request_error, self.origin_error)):
            self.generation.submit_generation(bpy.context, "image")
        self.assertEqual(self.paid, [])

    def test_project_submission_retains_original_scope_after_switch_and_return(self):
        self.addCleanup(setattr, self.prefs, "project_id", self.prefs.project_id)
        self.expected_project = "project-a"
        self.prefs.project_id = "project-a"
        self.store = self.runtime.ensure_job_store()
        record = submodule("core.api.catalog").ModelRecord.from_api(self.model)
        self.generation.set_catalog([record], [record])
        quote = self.mcp_quote()
        self.release.clear()
        result = self.mcp_submit(quote)
        owner = self.runtime.state.model_jobs
        task = owner.submissions[result["local_id"]]
        self.assertTrue(self.entered.wait(5))
        self.prefs.project_id = "project-b"
        self.release.set()
        task.result(5)
        saved = self.store.get(result["local_id"])
        self.assertEqual(saved.state, self.storemod.JobState.REMOTE)
        self.assertEqual(saved.intent.scope.project_id, "project-a")
        self.assertEqual(self.tools.list_local_jobs({})["jobs"], [])
        self.assertEqual(self.runtime.state.jobs_view, [])
        self.prefs.project_id = "project-a"
        self.assertEqual(self.runtime.ensure_job_store().get(result["local_id"]), saved)
        self.assertEqual(len(self.paid), 1)
        self.assertEqual(self.paid[0].url.params["projectId"], "project-a")

    def test_every_mcp_lane_requires_exact_single_use_quote_before_sdk_submission(self):
        lanes = submodule("core.api.catalog").GENERATION_LANES
        for count, lane in enumerate(lanes, 1):
            with self.subTest(lane=lane):
                with self.assertRaises(self.request_error):
                    self.tools.generate({"lane": lane, "model_id": self.model["id"]})
                quote = self.mcp_quote(lane)
                for changes in ({"approved_cost": "0"}, {"parameters": {"prompt": "changed"}}):
                    with self.assertRaises(self.request_error):
                        self.mcp_submit(quote, **changes)
                result = self.mcp_submit(quote)
                self.settle()
                with self.assertRaises(self.request_error):
                    self.mcp_submit(quote)
                saved = self.store.get(result["local_id"])
                self.assertEqual(saved.state, self.storemod.JobState.REMOTE)
                self.assertEqual(saved.intent.quote_cost, quote["cu_cost_exact"])
                self.assertEqual(len(self.paid), count)
                expected = (
                    self.generation.build_request(bpy.context.scene, lane, for_estimate=True).body
                    if lane in {"render_image", "render_video"}
                    # The Environment lane's Flux default replaces the schema's two outputs.
                    else {"prompt": "a teapot", "numOutputs": 1}
                    if lane == "panorama"
                    else {"prompt": "a teapot"}
                )
                self.assertEqual(json.loads(self.paid[-1].content), expected)
                self.assertEqual(self.runtime.state.jobs_view[0].lane, lane)
        self.assertIsNone(self.runtime.state.manager)

    def test_mcp_quote_cannot_change_lane_even_with_identical_payload_and_cost(self):
        for lane in submodule("core.api.catalog").GENERATION_LANES:
            with self.subTest(lane=lane):
                quote = self.mcp_quote(lane)
                other = "image" if lane != "image" else "video"
                with self.assertRaises(self.request_error):
                    self.mcp_submit(quote, lane=other)
        self.assertEqual(self.paid, [])
        self.assertEqual(self.store.records(), ())

    def test_non_image_lanes_preserve_uncertainty_after_restart_without_retry(self):
        self.lose_response = True
        references = []
        for lane in submodule("core.api.catalog").GENERATION_LANES:
            if lane == "image":
                continue
            with self.subTest(lane=lane):
                # One request per lane: an identical one stays refused while unconfirmed.
                prompt = f"a teapot for {lane}"
                quote = self.mcp_quote(lane, prompt=prompt)
                result = self.mcp_submit(quote, prompt=prompt)
                references.append(result["local_id"])
                self.settle()
                with self.assertRaises(self.request_error):
                    self.mcp_submit(quote, prompt=prompt)
        self.runtime.state.reset()
        for reference in references:
            self.assertEqual(self.tools.job_status({"job_id": reference})["status"], "uncertain")
        self.assertEqual(len(self.paid), len(references))

    def recorded_model(self, model_id):
        return json.loads((FIXTURES / f"models/{model_id}.json").read_text())["model"]

    def panorama_estimate(self, model_id, parameters):
        deferred = self.tools.estimate_cost(
            {"lane": "panorama", "model_id": model_id, "parameters": parameters}
        )
        return deferred.finish(deferred.run())

    def dry_runs(self):
        return [
            json.loads(request.content)
            for request in self.calls
            if request.method == "POST" and request.url.params.get("dryRun") == "true"
        ]

    def saved_panorama(self, asset_id="saved-panorama"):
        """Run one Flux skybox job to a saved, downloaded 2:1 360 result."""
        model_id = self.use_model(self.recorded_model("model_scenario-skybox-flux"))
        self.job_model_id = model_id
        self.result_bytes, self.remote_status = self.image_bytes(8, 4), "success"
        self.result_assets = {asset_id: {"type": "skybox-base-360"}}
        quote = self.panorama_estimate(model_id, {"prompt": "a dome"})
        result = self.mcp_submit(quote, parameters={"prompt": "a dome"})
        self.deliver_results()
        return quote, result

    def test_mcp_environment_lane_lists_only_contract_models_with_their_contract(self):
        flux = self.use_model(self.recorded_model("model_scenario-skybox-flux"))
        hdri = self.use_model(self.recorded_model("model_hdri-skybox"))
        models = self.tools.list_models({"lane": "panorama"})["models"]
        self.assertEqual([model["id"] for model in models], [flux, hdri])
        self.assertEqual(models[0]["contract"]["defaults"], {"numOutputs": 1})
        contract = models[1]["contract"]
        self.assertEqual((contract["mode"], contract["output"]), ("HDRI", "hdr"))
        self.assertIs(contract["locked"]["outputHdr"], False)
        self.assertEqual(
            contract["references"],
            [{"parameter": "image", "kind": "panorama", "required": True, "max": 1}],
        )
        self.assertNotIn("contract", self.tools.list_models({"lane": "image"})["models"][0])
        # The native Environment form has a prompt field, so prompt estimates
        # offer the lane too; they still list only native lanes.
        lanes = {
            spec.name: spec.input_schema["properties"]["lane"]["enum"]
            for spec in self.tools.SPECS
            if spec.name in {"list_models", "estimate_cost", "generate", "estimate_prompt"}
        }
        for name in ("list_models", "estimate_cost", "generate", "estimate_prompt"):
            self.assertIn("panorama", lanes[name], name)
        self.assertEqual(
            lanes["estimate_prompt"], list(submodule("blender.props").GENERATION_LANES)
        )
        self.assertEqual(self.paid, [])

    def test_mcp_environment_lane_refuses_models_without_a_verified_contract(self):
        self.use_model(dict(self.panorama_model, id="model_other-skybox"))
        for model_id in (self.model["id"], "model_other-skybox"):
            with self.assertRaisesRegex(ValueError, "verified panorama model"):
                self.panorama_estimate(model_id, {"prompt": "a dome"})
        self.assertEqual(self.dry_runs(), [])
        self.assertEqual(self.store.records(), ())

    def test_mcp_environment_lane_quotes_lane_defaults_and_keeps_results_saved(self):
        scene, world, images = bpy.context.scene, bpy.context.scene.world, set(bpy.data.images)
        quote, result = self.saved_panorama()
        sent = self.dry_runs()[-1]
        self.assertEqual((sent["prompt"], sent["numOutputs"]), ("a dome", 1))
        self.assertEqual(json.loads(self.paid[-1].content), sent)
        self.assertIn("prepare_result_application(purpose=world)", result["note"])
        with self.assertRaises(self.request_error):
            self.mcp_submit(quote, parameters={"prompt": "a dome"})
        status = self.tools.job_status({"job_id": result["local_id"]})
        self.assertEqual((status["status"], status["lane"]), ("ready", "panorama"), status)
        self.assertEqual(
            [(item["projection"], item["source"]) for item in status["results"]],
            [("equirectangular", "asset")],
        )
        # No automatic image import or World replacement.
        self.assertEqual((scene.world, set(bpy.data.images)), (world, images))
        self.assertEqual(len(self.paid), 1)

    def test_mcp_panorama_references_must_be_saved_downloaded_projection_results(self):
        hdri = self.use_model(self.recorded_model("model_hdri-skybox"))
        with self.assertRaisesRegex(ValueError, "saved, downloaded 360 panorama"):
            self.panorama_estimate(hdri, {"image": "saved-panorama"})
        # A saved Image lane result has no declared 360 projection.
        self.result_fixture()
        self.result_assets = {"plain-image": {}}
        self.mcp_submit(self.mcp_quote())
        self.deliver_results()
        with self.assertRaisesRegex(ValueError, "saved, downloaded 360 panorama"):
            self.panorama_estimate(hdri, {"image": "plain-image"})
        self.assertEqual(self.dry_runs(), [{"prompt": "a teapot"}])
        self.saved_panorama()
        quote = self.panorama_estimate(hdri, {"image": "saved-panorama"})
        self.assertEqual(
            self.dry_runs()[-1],
            {
                "image": "saved-panorama",
                "outputExr": True,
                "outputHdr": False,
                "conversionCubemapCross": False,
                "conversionCubemapFaces": False,
            },
        )
        with self.assertRaisesRegex(ValueError, "fixed to False"):
            self.panorama_estimate(hdri, {"image": "saved-panorama", "outputHdr": True})
        upscale = self.use_model(self.recorded_model("model_sc-upscale-flux-skybox"))
        with self.assertRaisesRegex(ValueError, "at most 2"):
            self.panorama_estimate(upscale, {"image": "saved-panorama", "upscaleFactor": 3})
        self.panorama_estimate(upscale, {"image": "saved-panorama"})
        self.assertEqual(self.dry_runs()[-1]["upscaleFactor"], 2)
        paid = len(self.paid)
        self.job_model_id = hdri
        self.mcp_submit(quote, parameters={"image": "saved-panorama"})
        self.settle()
        self.assertEqual(len(self.paid), paid + 1)
        self.assertEqual(json.loads(self.paid[-1].content)["outputHdr"], False)

    def test_non_image_downloads_remain_saved_without_scene_application(self):
        before = set(bpy.data.images), set(bpy.data.objects), set(bpy.data.materials)
        references = []
        for lane, media_type in (
            ("video", "video/mp4"),
            ("render_video", "video/mp4"),
            ("audio", "audio/wav"),
            ("3d", "model/gltf-binary"),
            ("edit3d", "model/gltf-binary"),
            ("material", "image/png"),
            ("render_image", "image/png"),
        ):
            with self.subTest(lane=lane):
                self.result_media_type = media_type
                # Bytes differ per lane, so another lane's file cannot pass for this one.
                self.result_bytes = f"synthetic {lane} output, never passed to a decoder".encode()
                self.remote_status = "success"
                result = self.mcp_submit(self.mcp_quote(lane))
                reference = result["local_id"]
                references.append((reference, media_type, lane))
                self.deliver_results()
                status = self.tools.job_status({"job_id": reference})
                self.assertEqual(status["status"], "ready", status)
                self.assertIsNone(status["error"])
                self.assertEqual(status["images"], [])
                # job_status lists every verified download (#523); listing applies nothing.
                self.assertFalse(status["file_check_pending"])
                self.assertEqual(status["results"][0]["file_state"], "verified")
                self.assertEqual(status["files"], [status["results"][0]["file"]])
                listed = Path(status["files"][0])
                # Windows spells result paths in the extended \\?\ namespace, which pathlib
                # never relates to the configured state_dir; in_cache compares both in it.
                inside = submodule("core.jobs.result_previews").in_cache
                self.assertTrue(inside(listed, self.runtime.paths().state_dir), listed)
                self.assertEqual(listed.read_bytes(), self.result_bytes)
                with self.assertRaisesRegex(ValueError, "prepare_result_application"):
                    self.tools.import_result({"job_id": reference})
                self.assertEqual(status["results"][0]["media_type"], media_type)
                self.assertTrue(status["results"][0]["downloaded"])
                self.assertEqual(status["results"][0]["size"], len(self.result_bytes))
                self.assertEqual(
                    (set(bpy.data.images), set(bpy.data.objects), set(bpy.data.materials)), before
                )
                deferred = self.tools.wait_for_job({"job_id": reference, "timeout": 0.01})
                self.assertEqual(deferred.finish(deferred.run())["status"], "ready")
        self.runtime.state.reset()
        calls = len(self.calls)
        self.runtime.inspect_model_jobs()
        lane_kind = submodule("core.api.catalog").LANE_KIND
        for reference, media_type, lane in references:
            status = self.tools.job_status({"job_id": reference})
            self.assertEqual(status["status"], "ready")
            # The saved lane keeps the kind its form gave the job before the restart.
            self.assertEqual((status["lane"], status["kind"]), (lane, lane_kind[lane]))
            self.assertEqual(status["results"][0]["media_type"], media_type)
        self.assertEqual(len(self.calls), calls)
        self.assertEqual(len(self.paid), len(references))

    def test_video_remote_cancel_uses_shared_revision_guard_without_replay(self):
        self.job_type = "inference"
        result = self.mcp_submit(self.mcp_quote("video"))
        self.deliver_results()
        self.hold_polling(result["local_id"])
        status = self.recover(result["local_id"], "cancel")
        self.assertEqual(status["status"], "canceled")
        with self.assertRaises(self.request_error):
            self.recover(result["local_id"], "cancel")
        self.assertEqual(len(self.cancel_calls), 1)
        self.assertEqual(len(self.paid), 1)

    def test_non_image_quote_rejects_changed_scene_and_credentials(self):
        for lane in ("video", "3d", "material", "audio", "render_image", "render_video", "edit3d"):
            with self.subTest(lane=lane):
                # Credential retirement clears catalog metadata. Seed the next
                # context's fixture rather than invoking a separate catalog worker.
                self.runtime.ensure_catalog()
                record = submodule("core.api.catalog").ModelRecord.from_api(self.model)
                self.generation.set_catalog([record], [record])
                quote = self.mcp_quote(lane)
                self.runtime.state.job_session.invalidate_scene(bpy.context.scene)
                with self.assertRaises((self.request_error, self.origin_error)):
                    self.mcp_submit(quote)
                quote = self.mcp_quote(lane)
                self.prefs.api_secret += "-changed"
                with self.assertRaises(self.request_error):
                    self.mcp_submit(quote)
        self.assertEqual(self.paid, [])

    def test_ui_lanes_use_exact_shared_quotes_and_match_mcp_payloads(self):
        panels = submodule("blender.panels")
        for lane in ("image", "video", "3d", "material", "audio", "edit3d"):
            with self.subTest(lane=lane):
                state = self.configure_ui_lane(lane)
                self.assertFalse(panels.generate_enabled(state, lane))
                self.ui_quote(lane)
                self.assertTrue(panels.generate_enabled(state, lane))
                request = self.generation.build_request(bpy.context.scene, lane, for_estimate=True)
                ticket = self.runtime.state.estimates[state.estimate_key]
                self.assertEqual(ticket.lane, lane)
                self.assertEqual(bpy.ops.scenario.generate(lane=lane), {"FINISHED"})
                self.assertFalse(panels.generate_enabled(state, lane))
                self.settle()
                view = self.runtime.state.jobs_view[0]
                saved = self.store.get(view.local_id)
                self.assertEqual(saved.intent.quote_cost, "0.1234567890123456789")
                self.assertEqual(saved.state, self.storemod.JobState.REMOTE)
                self.assertEqual(view.lane, lane)
                ui_payload = self.paid[-1].content
                with self.assertRaises(self.request_error):
                    self.generation.submit_generation(bpy.context, lane)
                args = {"lane": lane, "model_id": self.model["id"], "parameters": request.body}
                deferred = self.tools.estimate_cost(args)
                quote = deferred.finish(deferred.run())
                self.tools.generate(
                    dict(args, quote_id=quote["quote_id"], approved_cost=quote["cu_cost_exact"])
                )
                self.settle()
                self.assertEqual(self.paid[-1].content, ui_payload)
        self.assertEqual(len(self.paid), 12)
        self.assertIsNone(self.runtime.state.manager)

    def test_ui_quote_delivery_stays_in_its_form_after_tab_switch(self):
        video = self.configure_ui_lane("video")
        audio = self.configure_ui_lane("audio")
        for lane in ("video", "audio"):
            self.generation.request_estimate(bpy.context.scene, lane)
        for ticket in tuple(self.runtime.state.model_previews.values()):
            ticket.task.result(5)
        bpy.context.scene.scenario.lane = "image"
        self.runtime.sync_catalog_context()
        self.assertEqual((video.estimate_state, audio.estimate_state), ("READY", "READY"))
        self.assertNotEqual(video.estimate_key, audio.estimate_key)
        previous = self.runtime.state.estimates[video.estimate_key]
        self.ui_quote("video")
        self.assertNotIn(previous.identifier, self.runtime.state.model_jobs.quotes)
        self.assertIn(audio.estimate_key, self.runtime.state.estimates)
        # Copying a ready handle cannot change its original lane.
        video.estimate_key = audio.estimate_key
        self.assertFalse(submodule("blender.panels").generate_enabled(video, "video"))
        with self.assertRaisesRegex(self.request_error, "changed"):
            self.generation.submit_generation(bpy.context, "video")
        self.assertEqual(self.paid, [])

    def test_non_image_ui_lost_responses_remain_uncertain_without_resubmission(self):
        self.lose_response = True
        references = []
        for lane in ("video", "3d", "material", "audio", "edit3d"):
            with self.subTest(lane=lane):
                # One request per lane: an identical one stays refused while unconfirmed.
                self.configure_ui_lane(lane).prompt = f"a teapot for {lane}"
                self.ui_quote(lane)
                view = self.generation.submit_generation(bpy.context, lane)
                references.append(view.local_id)
                self.settle()
                with self.assertRaisesRegex(self.request_error, "fresh price"):
                    self.generation.submit_generation(bpy.context, lane)
        self.runtime.state.reset()
        for reference in references:
            self.assertEqual(
                self.runtime.ensure_model_jobs().status(reference)["status"], "uncertain"
            )
        self.assertEqual(len(self.paid), len(references))

    def test_non_image_ui_changed_payload_or_origin_cannot_spend(self):
        state = self.configure_ui_lane("audio")
        self.ui_quote("audio")
        state.prompt = "edited after quote"
        with self.assertRaises(self.request_error):
            self.generation.submit_generation(bpy.context, "audio")
        self.ui_quote("audio")
        self.runtime.state.job_session.invalidate_scene(bpy.context.scene)
        with self.assertRaises(self.request_error):
            self.generation.submit_generation(bpy.context, "audio")
        self.assertEqual(self.paid, [])
        self.assertEqual(self.store.records(), ())

    def test_ui_pending_files_captures_and_spark_cannot_quote_or_dispatch(self):
        for lane in submodule("blender.props").GENERATION_LANES:
            for pending in ("files", "captures", "spark"):
                with self.subTest(lane=lane, pending=pending):
                    state = self.configure_ui_lane(lane)
                    request = self.generation.Request(
                        lane, "model", self.model["id"], {"prompt": "a teapot"}
                    )
                    setattr(
                        request,
                        pending,
                        {"input": ["fixture"]} if pending != "captures" else [{"source": "MESH"}],
                    )
                    with patch.object(self.generation, "build_request", return_value=request):
                        self.generation.request_estimate(bpy.context.scene, lane)
                        self.assertEqual(state.estimate_state, "UNAVAILABLE")
                        with self.assertRaisesRegex(self.request_error, "uploaded"):
                            self.generation.submit_generation(bpy.context, lane)
        self.assertEqual(self.calls, [])
        self.assertEqual(self.store.records(), ())

    def test_render_form_capture_is_not_performed_by_quote_or_submit(self):
        for lane in ("render_image", "render_video"):
            with self.subTest(lane=lane):
                state = self.configure_ui_lane(lane)
                with patch.object(
                    self.generation,
                    "perform_captures",
                    side_effect=AssertionError("Implicit capture"),
                ):
                    self.generation.request_estimate(bpy.context.scene, lane)
                    self.assertEqual(state.estimate_state, "UNAVAILABLE")
                    with self.assertRaises(self.request_error):
                        self.generation.submit_generation(bpy.context, lane)
        self.assertEqual(self.calls, [])
        self.assertEqual(self.paid, [])

    def test_prepared_render_forms_submit_exact_uploaded_payload_once(self):
        prepared = submodule("blender.render_references")
        for lane_name in ("render_image", "render_video"):
            with self.subTest(lane=lane_name):
                lane = self.configure_ui_lane(lane_name)
                ref = lane.references.add()
                ref.param_name, ref.source, ref.asset_id = "reference", "ASSET", "scene-snapshot"
                ref[prepared.ROLE] = prepared.SCENE
                self.ui_quote(lane_name)
                payload = self.generation.build_request(
                    bpy.context.scene, lane_name, for_estimate=True
                ).body
                with patch.object(
                    self.generation,
                    "perform_captures",
                    side_effect=AssertionError("Implicit capture"),
                ):
                    self.assertEqual(bpy.ops.scenario.generate(lane=lane_name), {"FINISHED"})
                self.settle()
                self.assertEqual(json.loads(self.paid[-1].content), payload)
                self.assertEqual(payload["reference"], ["scene-snapshot"])
                self.assertEqual(
                    self.store.records()[-1].intent.quote_cost, "0.1234567890123456789"
                )
                with self.assertRaises(self.request_error):
                    self.generation.submit_generation(bpy.context, lane_name)
        self.assertEqual(len(self.paid), 2)

    def test_mcp_render_form_and_native_submit_identical_prepared_bodies(self):
        for lane_name in ("render_image", "render_video"):
            with self.subTest(lane=lane_name):
                quote = self.mcp_quote(lane_name)
                self.mcp_submit(quote)
                self.settle()
                payload = self.paid[-1].content
                self.ui_quote(lane_name)
                self.generation.submit_generation(bpy.context, lane_name)
                self.settle()
                self.assertEqual(self.paid[-1].content, payload)
                saved = self.store.records()[-1]
                self.assertEqual(saved.intent.quote_cost, quote["cu_cost_exact"])
                self.assertEqual(json.loads(payload)["reference"], ["scene-snapshot"])
        self.assertEqual(len(self.paid), 4)

    def test_mcp_render_rechecks_form_at_quote_delivery_and_submission(self):
        for lane_name in ("render_image", "render_video"):
            with self.subTest(lane=lane_name):
                quote = self.mcp_quote(lane_name)
                lane = bpy.context.scene.scenario.lane_state(lane_name)
                lane.prompt = "changed look"
                with self.assertRaises(self.request_error):
                    self.mcp_submit(quote)
                lane.prompt = "a teapot"
                deferred = self.tools.estimate_cost(
                    {"lane": lane_name, "model_id": self.model["id"]}
                )
                result = deferred.run()
                lane.references[0].asset_id = "new-snapshot"
                with self.assertRaisesRegex(self.request_error, "changed"):
                    deferred.finish(result)
        self.assertEqual(self.paid, [])
        self.assertEqual(self.store.records(), ())

    def test_first_render_quote_and_submission_wait_for_the_model_description(self):
        self.catalog_reads()
        model_id = self.model["id"]
        description = ("GET", f"/v1/models/{model_id}", None)

        def requests(since):
            """Requests since `since`, without job status reads: after each submission a
            worker reads the job's status, and a slow runner can deliver it in a later window."""
            return [
                (call.method, call.url.path, call.url.params.get("dryRun"))
                for call in self.calls[since:]
                if not (call.method == "GET" and "/jobs/" in call.url.path)
            ]

        for lane_name in ("render_image", "render_video"):
            with self.subTest(lane=lane_name):
                self.render_form_lane(lane_name)
                self.forget_description()
                start = len(self.calls)
                result = self.mcp_call("estimate_cost", {"lane": lane_name, "model_id": model_id})
                self.assertFalse(result.get("isError"), result)
                quote = json.loads(result["content"][0]["text"])
                # The description read, then the quote's own metadata read and dry run.
                self.assertEqual(
                    requests(start),
                    [description, description, ("POST", f"/v1/generate/custom/{model_id}", "true")],
                )
                self.forget_description()
                paid, start = len(self.paid), len(self.calls)
                result = self.mcp_call(
                    "generate",
                    {
                        "lane": lane_name,
                        "model_id": model_id,
                        "quote_id": quote["quote_id"],
                        "approved_cost": quote["cu_cost_exact"],
                    },
                )
                self.assertFalse(result.get("isError"), result)
                self.settle()
                self.assertEqual(requests(start)[0], description)
                self.assertEqual(len(self.paid), paid + 1)
                self.assertEqual(json.loads(self.paid[-1].content)["reference"], ["scene-snapshot"])
        self.assertEqual(len(self.store.records()), 2)

    def test_render_form_waits_for_the_description_and_inspection_survives_a_failed_read(self):
        self.catalog_reads()
        file_state = submodule("blender.file_state")
        marks = self.enterContext(
            patch.object(file_state, "mark_modified", wraps=file_state.mark_modified)
        )
        lane_name = "render_image"
        self.render_form_lane(lane_name)
        self.forget_description()
        result = self.mcp_call("render_form", {"lane": lane_name})
        self.assertFalse(result.get("isError"), result)
        form = json.loads(result["content"][0]["text"])
        self.assertEqual(form["errors"], [])
        self.assertTrue(form["ready_to_estimate"])
        self.assertEqual([call.method for call in self.calls], ["GET"])
        # A failed read leaves inspection answering with the form's own errors.
        # Preparation needs the model's inputs: it reads again and reports a failure.
        self.forget_description()
        # Two failed reads, each through the SDK's own read retries.
        attempts = self.read_attempts()
        self.failed_descriptions = 2 * attempts
        inspect = {"lane": lane_name}
        result = self.mcp_call("render_form", inspect)
        self.assertFalse(result.get("isError"), result)
        self.assertEqual(
            json.loads(result["content"][0]["text"])["errors"], ["Model not loaded yet"]
        )
        result = self.mcp_call("render_form", {**inspect, "action": "prepare", "role": "scene"})
        self.assertTrue(result.get("isError"), result)
        self.assertEqual(
            result["content"][0]["text"],
            "ScenarioError: Could not load this model: Scenario request failed (HTTP 503); "
            "call again to retry",
        )
        # Inspection never replaces a recorded failure with another read.
        result = self.mcp_call("render_form", inspect)
        self.assertFalse(result.get("isError"), result)
        self.assertEqual(len(self.calls), 1 + 2 * attempts)
        marks.assert_not_called()  # waits, failed reads and refusals leave the file unmarked
        # A configure that waits for the description changes the form once, then marks it.
        self.forget_description()
        result = self.mcp_call(
            "render_form", {**inspect, "action": "configure", "settings": {"look": "copper"}}
        )
        self.assertFalse(result.get("isError"), result)
        self.assertEqual(json.loads(result["content"][0]["text"])["look"], "copper")
        self.assertEqual(marks.call_count, 1)
        self.assertEqual(len(self.calls), 2 + 2 * attempts)
        self.assertEqual(self.paid, [])

    def test_mcp_render_cannot_skip_scene_upload_or_automatic_spark_approval(self):
        lane_name = "render_image"
        state = self.configure_ui_lane(lane_name)
        args = {"lane": lane_name, "model_id": self.model["id"]}
        with self.assertRaises(self.request_error):
            self.tools.estimate_cost(args)
        quote = self.mcp_quote(lane_name)
        state.prompt = ""
        state.spark_enabled = True
        with self.assertRaisesRegex(self.request_error, "Prompt Spark"):
            self.tools.estimate_cost(args)
        with self.assertRaisesRegex(self.request_error, "Prompt Spark"):
            self.mcp_submit(quote)
        self.assertEqual(self.paid, [])
        self.assertEqual(self.store.records(), ())

    def test_render_reference_change_invalidates_approved_request(self):
        prepared = submodule("blender.render_references")
        lane = self.configure_ui_lane("render_image")
        ref = lane.references.add()
        ref.param_name, ref.source, ref.asset_id = "reference", "ASSET", "scene-before"
        ref[prepared.ROLE] = prepared.SCENE
        self.ui_quote("render_image")
        ref.asset_id = "scene-after"
        with self.assertRaises(self.request_error):
            self.generation.submit_generation(bpy.context, "render_image")
        self.assertEqual(self.paid, [])

    def recovered_media(self, *, video=False):
        from test_media_application import wav_bytes

        if video:
            data = (FIXTURES / "synthetic/video-six-frames.mp4").read_bytes()
            self.result_bytes, self.result_media_type = data, "video/mp4"
        else:
            self.result_bytes, self.result_media_type = wav_bytes(), "audio/wav"
        self.remote_status = "success"
        result = self.mcp_submit(self.mcp_quote())
        owner = self.runtime.state.model_jobs
        owner.submissions[result["local_id"]].result(5)
        owner.session.invalidate_all()  # Undo: the automatic image import stops for review
        self.deliver_results()
        self.runtime.state.reset()
        self.runtime.inspect_model_jobs()
        self.assertEqual(self.store.get(result["local_id"]).state, self.storemod.JobState.READY)
        return result["local_id"]

    def prepare_media(self, request_id):
        args = self.recovery_args(request_id, "import_media")
        del args["action"]
        args["asset_id"] = "result-image"
        return self.tools.prepare_result_application(args)

    def test_mcp_media_recovery_requires_scene_frame_approval_without_spending(self):
        request_id = self.recovered_media()
        bpy.context.scene.frame_set(27)
        before = len(self.calls), len(self.paid)
        approval = self.prepare_media(request_id)
        self.assertEqual(approval["kind"], "audio")
        self.assertEqual(approval["frame"], 27)
        self.assertFalse(
            bpy.context.scene.sequence_editor and bpy.context.scene.sequence_editor.strips
        )
        deferred = self.tools.apply_result_application(self.import_args(approval))
        status = deferred.finish(deferred.run())
        self.assertEqual(status["status"], "applied", status)
        strips = bpy.context.scene.sequence_editor.strips
        self.assertEqual(len(strips), 1)
        self.assertEqual(strips[0].frame_final_start, 27)
        self.assertEqual((len(self.calls), len(self.paid)), before)
        with self.assertRaises(self.request_error):
            self.tools.apply_result_application(self.import_args(approval))

    def test_media_frame_change_during_verification_keeps_saved_result_ready(self):
        request_id = self.recovered_media()
        approval = self.prepare_media(request_id)
        deferred = self.tools.apply_result_application(self.import_args(approval))
        result = deferred.run()
        bpy.context.scene.frame_set(50)
        status = deferred.finish(result)
        self.assertEqual(status["status"], "ready", status)
        self.assertTrue(status["error"])
        self.assertFalse(
            bpy.context.scene.sequence_editor and bpy.context.scene.sequence_editor.strips
        )

    def test_native_media_execution_needs_the_same_prepared_approval(self):
        request_id = self.recovered_media()
        approval = self.prepare_media(request_id)
        args = self.import_args(approval)
        args.update(
            request_id=request_id,
            expected_revision=approval["revision"],
            asset_id=approval["asset_id"],
        )
        self.assertEqual(bpy.ops.scenario.import_saved_media(**args), {"FINISHED"})
        self.deliver_results()
        self.assertEqual(self.store.get(request_id).state, self.storemod.JobState.APPLIED)
        self.assertEqual(len(bpy.context.scene.sequence_editor.strips), 1)
        with self.assertRaisesRegex(RuntimeError, "Media insertion was not started"):
            bpy.ops.scenario.import_saved_media(**args)

    def prepare_landing(self, request_id, purpose, **options):
        args = self.recovery_args(request_id, purpose)
        del args["action"]
        args.update(purpose=purpose, asset_id="result-image", **options)
        return self.tools.prepare_result_application(args)

    def landing_camera(self, name="Landing camera"):
        scene = bpy.context.scene
        camera = bpy.data.objects.new(name, bpy.data.cameras.new(name))
        scene.collection.objects.link(camera)
        scene.camera = camera
        return camera

    def test_saved_image_becomes_one_more_camera_background_without_spending(self):
        request_id = self.recovered_images()
        camera = self.landing_camera()
        camera.data.background_images.new().alpha = 0.9
        before = len(self.calls), len(self.paid), len(self.downloads)
        status = self.tools.job_status({"job_id": request_id})
        self.assertIn("camera_background", status["actions"])
        approval = self.prepare_landing(request_id, "camera_background")
        self.assertEqual(
            (approval["purpose"], approval["kind"], approval["camera"]),
            ("camera_background", "image", camera.name),
        )
        self.assertEqual((approval["backgrounds_kept"], approval["frame"]), (1, None))
        self.assertEqual(len(camera.data.background_images), 1)
        status = self.finish_application(approval)
        self.assertEqual(status["status"], "applied", status)
        kept, added = camera.data.background_images
        self.assertAlmostEqual(kept.alpha, 0.9)
        self.assertEqual(added.source, "IMAGE")
        self.assertTrue(camera.data.show_background_images)
        self.assertEqual(status["images"], [added.image.name])
        # The first landing applies the waiting job; only a reuse is a labelled claim.
        self.assertEqual(status["local_applications"], [])
        self.assertEqual((len(self.calls), len(self.paid), len(self.downloads)), before)
        with self.assertRaises(self.request_error):
            self.tools.apply_result_application(self.import_args(approval))
        # Reuse adds another background after a new review, never another generation.
        again = self.prepare_landing(request_id, "camera_background")
        self.assertTrue(again["reuse"])
        status = self.finish_application(again)
        self.assertEqual(status["status"], "applied", status)
        self.assertEqual(status["local_applications"][0]["purpose"], "images")
        self.assertEqual(len(camera.data.background_images), 3)
        self.assertEqual((len(self.calls), len(self.paid), len(self.downloads)), before)

    def test_camera_background_without_a_scene_camera_is_refused_before_any_claim(self):
        request_id = self.recovered_images()
        bpy.context.scene.camera = None
        original = self.store.get(request_id)
        with self.assertRaisesRegex(self.request_error, "no camera"):
            self.prepare_landing(request_id, "camera_background")
        self.assertFalse(self.runtime.state.model_jobs._application_approvals)
        self.assertEqual(self.store.get(request_id), original)
        with self.assertRaisesRegex(ValueError, "plane_unlit applies only"):
            self.prepare_landing(request_id, "camera_background", plane_unlit=True)
        recovery = submodule("blender.job_recovery")
        args = self.recovery_args(request_id, "camera_background")
        fake = SimpleNamespace(
            context_id=args["context_id"],
            request_id=request_id,
            expected_revision=args["expected_revision"],
            asset_id="result-image",
            report=MagicMock(),
        )
        context = SimpleNamespace(scene=bpy.context.scene, window_manager=MagicMock())
        operator = recovery.SCENARIO_OT_set_saved_camera_background
        self.assertEqual(operator.invoke(fake, context, None), {"CANCELLED"})
        (kinds, message), _ = fake.report.call_args
        self.assertEqual(kinds, {"ERROR"})
        self.assertIn("No background added", message)
        self.assertIn("no camera", message)
        context.window_manager.invoke_props_dialog.assert_not_called()
        self.assertEqual(self.store.get(request_id), original)

    def test_saved_video_background_starts_its_clip_at_the_reviewed_frame(self):
        request_id = self.recovered_media(video=True)
        camera = self.landing_camera()
        bpy.context.scene.frame_set(12)
        actions = self.tools.job_status({"job_id": request_id})["actions"]
        self.assertIn("camera_background", actions)
        self.assertNotIn("image_plane", actions)
        approval = self.prepare_landing(request_id, "camera_background")
        self.assertEqual((approval["kind"], approval["frame"]), ("video", 12))
        status = self.finish_application(approval)
        self.assertEqual(status["status"], "applied", status)
        (background,) = camera.data.background_images
        self.assertEqual((background.source, background.clip.frame_start), ("MOVIE_CLIP", 12))
        self.assertEqual(status["local_applications"], [])
        # A reuse of the applied video is claimed under the media label.
        again = self.prepare_landing(request_id, "camera_background")
        self.assertTrue(again["reuse"])
        status = self.finish_application(again)
        self.assertEqual(status["status"], "applied", status)
        self.assertEqual(status["local_applications"][0]["purpose"], "media")
        self.assertEqual(len(camera.data.background_images), 2)

    def test_a_camera_change_during_verification_adds_no_background(self):
        request_id = self.recovered_images()
        camera = self.landing_camera()
        approval = self.prepare_landing(request_id, "camera_background")
        deferred = self.tools.apply_result_application(self.import_args(approval))
        result = deferred.run()
        other = self.landing_camera("Other camera")
        status = deferred.finish(result)
        self.assertEqual(status["status"], "ready", status)
        self.assertTrue(status["error"])
        self.assertEqual(
            (len(camera.data.background_images), len(other.data.background_images)), (0, 0)
        )

    def test_saved_image_plane_uses_its_alpha_unlit_at_the_reviewed_cursor(self):
        from test_apply_image import linked, png

        request_id = self.recovered_panorama(data=png(alpha=True))
        bpy.context.scene.cursor.location = (1, 2, 3)
        objects = set(bpy.data.objects)
        before = len(self.calls), len(self.paid), len(self.downloads)
        owner = self.runtime.state.model_jobs
        with self.assertRaisesRegex(self.request_error, "Unlit applies only"):
            owner.prepare_landing_application(
                request_id,
                self.store.get(request_id).revision,
                bpy.context.scene,
                "result-image",
                purpose="camera_background",
                unlit=True,
            )
        approval = self.prepare_landing(request_id, "image_plane", plane_unlit=True)
        self.assertEqual((approval["cursor"], approval["plane_unlit"]), ([1.0, 2.0, 3.0], True))
        self.assertEqual(set(bpy.data.objects), objects)
        status = self.finish_application(approval)
        self.assertEqual(status["status"], "applied", status)
        (plane,) = set(bpy.data.objects) - objects
        self.assertEqual(status["objects"], [plane.name])
        self.assertEqual(tuple(plane.location), (1.0, 2.0, 3.0))
        material = plane.data.materials[0]
        self.assertEqual(status["materials"], [material.name])
        self.assertEqual(material.surface_render_method, "BLENDED")
        self.assertEqual(linked(material.node_tree, "MIX_SHADER", "Fac").type, "TEX_IMAGE")
        self.assertIsNotNone(linked(material.node_tree, "EMISSION", "Color"))
        self.assertEqual(status["local_applications"], [])
        # A second plane reuses the applied image under the images label.
        again = self.prepare_landing(request_id, "image_plane", plane_unlit=True)
        self.assertTrue(again["reuse"])
        status = self.finish_application(again)
        self.assertEqual(status["status"], "applied", status)
        self.assertEqual(status["local_applications"][0]["purpose"], "images")
        self.assertEqual(len(set(bpy.data.objects) - objects), 2)
        self.assertEqual((len(self.calls), len(self.paid), len(self.downloads)), before)

    def test_a_cursor_change_during_verification_adds_no_plane(self):
        request_id = self.recovered_images()
        objects = set(bpy.data.objects)
        approval = self.prepare_landing(request_id, "image_plane")
        deferred = self.tools.apply_result_application(self.import_args(approval))
        result = deferred.run()
        bpy.context.scene.cursor.location = (9, 9, 9)
        status = deferred.finish(result)
        self.assertEqual(status["status"], "ready", status)
        self.assertTrue(status["error"])
        self.assertEqual(set(bpy.data.objects), objects)

    def test_native_plane_review_revises_unlit_under_a_new_handle(self):
        request_id = self.recovered_images()
        args = self.recovery_args(request_id, "image_plane")
        recovery = submodule("blender.job_recovery")
        operator = recovery.SCENARIO_OT_add_saved_image_plane
        fake = SimpleNamespace(
            context_id=args["context_id"],
            request_id=request_id,
            expected_revision=args["expected_revision"],
            asset_id="result-image",
            layout=MagicMock(),
            report=MagicMock(),
        )
        fake._sync_options = lambda: operator._sync_options(fake)
        fake.cancel = lambda context: operator.cancel(fake, context)
        wm = MagicMock()
        wm.invoke_props_dialog.return_value = {"RUNNING_MODAL"}
        context = SimpleNamespace(scene=bpy.context.scene, window_manager=wm)
        self.assertEqual(operator.invoke(fake, context, None), {"RUNNING_MODAL"})
        owner = self.runtime.state.model_jobs
        self.assertFalse(owner._application_approvals[fake.application_id].unlit)
        snapshot = dict(vars(fake))
        operator.draw(fake, context)
        self.assertEqual(vars(fake), snapshot)  # Drawing only displays prepared values.
        fake.layout.prop.assert_called_once_with(fake, "unlit")
        labels = [call.kwargs.get("text") for call in fake.layout.label.call_args_list]
        self.assertLessEqual(set(recovery.PLANE_REVIEW), set(labels))
        self.assertLessEqual(max(len(label) for label in labels), 66)
        first = fake.application_id
        self.assertTrue(operator.check(fake, context))
        self.assertEqual(fake.application_id, first)  # Unchanged options keep the handle.
        fake.unlit = True
        self.assertTrue(operator.check(fake, context))
        self.assertNotIn(first, owner._application_approvals)
        self.assertTrue(owner._application_approvals[fake.application_id].unlit)
        objects = set(bpy.data.objects)
        self.assertEqual(operator.execute(fake, context), {"FINISHED"})
        self.deliver_results()
        (plane,) = set(bpy.data.objects) - objects
        self.assertIsNotNone(
            next(
                node for node in plane.data.materials[0].node_tree.nodes if node.type == "EMISSION"
            )
        )
        self.assertEqual(self.store.get(request_id).state, self.storemod.JobState.APPLIED)

    def test_native_plane_ok_adds_the_unlit_choice_shown_after_a_failed_check(self):
        request_id = self.recovered_images()
        args = self.recovery_args(request_id, "image_plane")
        recovery = submodule("blender.job_recovery")
        operator = recovery.SCENARIO_OT_add_saved_image_plane
        fake = SimpleNamespace(
            context_id=args["context_id"],
            request_id=request_id,
            expected_revision=args["expected_revision"],
            asset_id="result-image",
            layout=MagicMock(),
            report=MagicMock(),
        )
        fake._sync_options = lambda: operator._sync_options(fake)
        fake.cancel = lambda context: operator.cancel(fake, context)
        wm = MagicMock()
        wm.invoke_props_dialog.return_value = {"RUNNING_MODAL"}
        context = SimpleNamespace(scene=bpy.context.scene, window_manager=wm)
        self.assertEqual(operator.invoke(fake, context, None), {"RUNNING_MODAL"})
        owner = self.runtime.state.model_jobs
        fake.unlit = True
        self.assertTrue(operator.check(fake, context))
        self.assertTrue(owner._application_approvals[fake.application_id].unlit)
        # Turning Unlit off again while the exchange fails leaves the unlit approval.
        fake.unlit = False
        with patch.object(
            self.runtime, "revise_landing_application", side_effect=RuntimeError("synthetic")
        ):
            self.assertTrue(operator.check(fake, context))
        self.assertTrue(fake.review_error)
        self.assertTrue(owner._application_approvals[fake.application_id].unlit)
        objects = set(bpy.data.objects)
        self.assertEqual(operator.execute(fake, context), {"FINISHED"})
        self.deliver_results()
        (plane,) = set(bpy.data.objects) - objects
        nodes = plane.data.materials[0].node_tree.nodes
        self.assertFalse(any(node.type == "EMISSION" for node in nodes))

    def test_native_model_ok_keeps_the_saved_size_shown_after_a_failed_check(self):
        request_id = self.recovered_model()
        args = self.recovery_args(request_id, "import_model")
        recovery = submodule("blender.job_recovery")
        operator = recovery.SCENARIO_OT_import_saved_model
        fake = SimpleNamespace(
            context_id=args["context_id"],
            request_id=request_id,
            expected_revision=args["expected_revision"],
            asset_id="result-image",
            layout=MagicMock(),
            report=MagicMock(),
            target_size=1.0,
        )
        fake._sync_options = lambda: operator._sync_options(fake)
        fake.cancel = lambda context: operator.cancel(fake, context)
        wm = MagicMock()
        wm.invoke_props_dialog.return_value = {"RUNNING_MODAL"}
        context = SimpleNamespace(scene=bpy.context.scene, window_manager=wm)
        self.assertEqual(operator.invoke(fake, context, None), {"RUNNING_MODAL"})
        owner = self.runtime.state.model_jobs
        fake.use_target_size, fake.target_size = True, 0.5
        self.assertTrue(operator.check(fake, context))
        self.assertEqual(owner._application_approvals[fake.application_id].target_size, 0.5)
        # Turning the longest side off while the exchange fails leaves 0.5 m approved.
        fake.use_target_size = False
        with patch.object(
            self.runtime, "revise_model_application", side_effect=RuntimeError("synthetic")
        ):
            self.assertTrue(operator.check(fake, context))
        self.assertTrue(fake.review_error)
        self.assertEqual(owner._application_approvals[fake.application_id].target_size, 0.5)
        self.assertEqual(operator.execute(fake, context), {"FINISHED"})
        self.deliver_results()
        status = self.tools.job_status({"job_id": request_id})
        self.assertEqual(status["status"], "applied", status)
        summary = status["model_import"]
        self.assertEqual(tuple(bpy.data.objects[summary["root"]].scale), (1.0, 1.0, 1.0))
        self.assertIsNone(summary["target_size_m"])

    def test_a_shared_image_row_drops_the_unbound_plane_button_for_its_reviewed_one(self):
        self.result_fixture()
        result = self.mcp_submit(self.mcp_quote())
        self.deliver_results()
        request_id = result["local_id"]
        self.assertEqual(self.store.get(request_id).state, self.storemod.JobState.APPLIED)
        view = self.runtime.state.model_jobs.views[request_id]
        self.assertEqual(view.kind, "image")
        self.assertIn("image_plane", view.meta["recovery_actions"])
        _, _, generations, listed = draw_job_panels()
        self.assertTrue(any(row is view for row in listed))
        texts = drawn_texts(generations)
        self.assertIn("Apply as texture", texts)
        self.assertNotIn("Add as plane", texts)

    def recovered_model(self, body=None):
        from helpers import FIXTURES

        module = submodule("blender.model_application")
        # Native undo can replace RNA wrappers for preexisting fixture data.
        # Names are only for cleanup of this disposable test scene, never targets.
        before = {name: {value.name for value in getattr(bpy.data, name)} for name in module._DATA}

        def cleanup():
            for name in module._DATA:
                if name == "images":
                    continue  # Existing fixture cleanup owns images after session shutdown.
                values = getattr(bpy.data, name)
                for value in tuple(values):
                    if value.name not in before[name]:
                        values.remove(value, do_unlink=True)

        self.addCleanup(cleanup)
        self.result_bytes = (
            body if body is not None else (FIXTURES / "synthetic/static-triangle.glb").read_bytes()
        )
        self.result_media_type, self.remote_status = "model/gltf-binary", "success"
        result = self.mcp_submit(self.mcp_quote())
        owner = self.runtime.state.model_jobs
        owner.submissions[result["local_id"]].result(5)
        owner.session.invalidate_all()  # Undo: the automatic image import stops for review
        self.deliver_results()
        self.runtime.state.reset()
        self.runtime.inspect_model_jobs()
        self.assertEqual(self.store.get(result["local_id"]).state, self.storemod.JobState.READY)
        return result["local_id"]

    def prepare_model(self, request_id, **options):
        args = self.recovery_args(request_id, "import_model")
        del args["action"]
        args["asset_id"] = "result-image"
        return self.tools.prepare_result_application(dict(args, **options))

    def group_bounds(self, names):
        """World-space mesh bounds of imported objects, measured independently of the importer."""
        from mathutils import Vector

        points = [
            bpy.data.objects[name].matrix_world @ Vector(corner)
            for name in names
            if bpy.data.objects[name].type == "MESH"
            for corner in bpy.data.objects[name].bound_box
        ]
        low = [min(point[axis] for point in points) for axis in range(3)]
        high = [max(point[axis] for point in points) for axis in range(3)]
        return low, high

    def test_mcp_model_recovery_imports_one_group_without_more_requests(self):
        request_id = self.recovered_model()
        bpy.context.scene.cursor.location = (4, 5, 6)
        before = len(self.calls), len(self.paid)
        approval = self.prepare_model(request_id)
        self.assertEqual(approval["kind"], "model")
        self.assertEqual(approval["cursor"], [4, 5, 6])
        deferred = self.tools.apply_result_application(self.import_args(approval))
        status = deferred.finish(deferred.run())
        self.assertEqual(status["status"], "applied", status)
        self.assertEqual(len(status["objects"]), 2)
        self.assertEqual((len(self.calls), len(self.paid)), before)
        with self.assertRaises(self.request_error):
            self.tools.apply_result_application(self.import_args(approval))

    def test_mcp_model_without_target_size_keeps_its_saved_size_and_reports_it(self):
        request_id = self.recovered_model()
        bpy.context.scene.cursor.location = (4, 5, 6)
        approval = self.prepare_model(request_id)
        self.assertIsNone(approval["target_size_m"])
        self.assertIn("at its saved size", approval["note"])
        status = self.finish_application(approval)
        self.assertEqual(status["status"], "applied", status)
        summary = status["model_import"]
        root = bpy.data.objects[summary["root"]]
        self.assertEqual(tuple(root.scale), (1.0, 1.0, 1.0))
        self.assertEqual(root["scenario_asset"], "result-image")
        self.assertIn(root, {bpy.data.objects[name].parent for name in status["objects"]})
        # The fixture triangle is 1 m wide and 1 m tall, with no depth.
        self.assertEqual((summary["target_size_m"], summary["scale"]), (None, 1.0))
        self.assertEqual(summary["dimensions_m"], [1.0, 0.0, 1.0])
        self.assertEqual(summary["bottom_z_m"], 6.0)
        low, high = self.group_bounds(status["objects"])
        self.assertEqual(
            [round(hi - lo, 4) for lo, hi in zip(low, high, strict=True)], summary["dimensions_m"]
        )
        # Later status reads return the same session-local summary.
        self.assertEqual(self.tools.job_status({"job_id": request_id})["model_import"], summary)

    def test_mcp_model_target_size_scales_the_group_with_its_bottom_center_on_the_cursor(self):
        request_id = self.recovered_model()
        bpy.context.scene.cursor.location = (4, 5, 6)
        before = len(self.calls), len(self.paid), len(self.downloads)
        approval = self.prepare_model(request_id, target_size_m=0.5)
        self.assertEqual(approval["target_size_m"], 0.5)
        self.assertIn(
            "longest side is 0.5 m, with its bottom center at the cursor", approval["note"]
        )
        self.assertEqual(approval["cursor"], [4, 5, 6])
        history = self.model_history()
        self.assertEqual(bpy.ops.ed.undo_push(message="Fixture prior state"), {"FINISHED"})
        with history:
            status = self.finish_application(approval)
        self.assertEqual(status["status"], "applied", status)
        summary = status["model_import"]
        root = bpy.data.objects[summary["root"]]
        self.assertEqual(tuple(root.scale), (0.5, 0.5, 0.5))
        self.assertEqual((summary["target_size_m"], summary["scale"]), (0.5, 0.5))
        self.assertEqual(summary["dimensions_m"], [0.5, 0.0, 0.5])
        self.assertEqual(summary["bottom_z_m"], 6.0)
        low, high = self.group_bounds(status["objects"])
        center = ((low[0] + high[0]) / 2, (low[1] + high[1]) / 2, low[2])
        for actual, expected in zip(center, (4, 5, 6), strict=True):
            self.assertAlmostEqual(actual, expected, places=4)
        self.assertAlmostEqual(
            max(hi - lo for lo, hi in zip(low, high, strict=True)), 0.5, places=4
        )
        self.assertEqual((len(self.calls), len(self.paid), len(self.downloads)), before)
        # One Undo removes the scaled group; Redo restores it at the same scale.
        names = {obj.name for obj in bpy.data.objects}
        root_name = root.name
        self.assertEqual(bpy.ops.ed.undo(), {"FINISHED"})
        self.assertNotIn(root_name, {obj.name for obj in bpy.data.objects})
        self.assertEqual(bpy.ops.ed.redo(), {"FINISHED"})
        self.assertEqual({obj.name for obj in bpy.data.objects}, names)
        self.assertEqual(tuple(bpy.data.objects[root_name].scale), (0.5, 0.5, 0.5))
        self.assertEqual(self.store.get(request_id).state, self.storemod.JobState.APPLIED)

    def test_mcp_model_target_size_is_refused_before_any_capture(self):
        request_id = self.recovered_model()
        record, objects = self.store.get(request_id), set(bpy.data.objects)
        owner = self.runtime.state.model_jobs
        approvals = dict(owner._application_approvals)
        for value in (0, -1, 0.001, 1000.5, float("inf"), float("nan"), True, "1"):
            with self.subTest(value=value):
                with self.assertRaisesRegex(self.request_error, "target_size_m must be"):
                    self.prepare_model(request_id, target_size_m=value)
        args = self.recovery_args(request_id, "import_model")
        del args["action"]
        # Only a model import unit can be sized: not PNG/EXR images or other purposes.
        with self.assertRaisesRegex(ValueError, "target_size_m needs"):
            self.tools.prepare_result_application(dict(args, target_size_m=1.0))
        with self.assertRaisesRegex(ValueError, "target_size_m needs"):
            self.tools.prepare_result_application(
                dict(args, purpose="world", asset_id="result-image", target_size_m=1.0)
            )
        self.assertEqual(owner._application_approvals, approvals)
        self.assertEqual(self.store.get(request_id), record)
        self.assertEqual(set(bpy.data.objects), objects)
        # A valid review still works afterwards.
        self.assertEqual(self.prepare_model(request_id, target_size_m=2)["target_size_m"], 2.0)

    def test_native_model_review_scales_to_a_longest_side_in_one_undo_step(self):
        request_id = self.recovered_model()
        bpy.context.scene.cursor.location = (4, 5, 6)
        args = self.recovery_args(request_id, "import_model")
        recovery = submodule("blender.job_recovery")
        operator = recovery.SCENARIO_OT_import_saved_model
        fake = SimpleNamespace(
            context_id=args["context_id"],
            request_id=request_id,
            expected_revision=args["expected_revision"],
            asset_id="result-image",
            layout=MagicMock(),
            report=MagicMock(),
            target_size=1.0,
        )
        fake._sync_options = lambda: operator._sync_options(fake)
        fake.cancel = lambda context: operator.cancel(fake, context)
        wm = MagicMock()
        wm.invoke_props_dialog.return_value = {"RUNNING_MODAL"}
        context = SimpleNamespace(scene=bpy.context.scene, window_manager=wm)
        self.assertEqual(operator.invoke(fake, context, None), {"RUNNING_MODAL"})
        owner = self.runtime.state.model_jobs
        original = owner._application_approvals[fake.application_id]
        # Off by default: the review keeps the saved size.
        self.assertEqual((fake.use_target_size, original.target_size), (False, None))

        def drawn():
            fake.layout = MagicMock()
            snapshot = dict(vars(fake))
            operator.draw(fake, context)
            self.assertEqual(vars(fake), snapshot)  # Drawing only displays prepared values.
            row = fake.layout.row.return_value
            props = [call.args[1] for call in row.prop.call_args_list]
            props += [call.args[1] for call in row.row.return_value.prop.call_args_list]
            self.assertEqual(props, ["use_target_size", "target_size"])
            labels = [call.kwargs.get("text") for call in fake.layout.label.call_args_list]
            self.assertLessEqual(max(len(label) for label in labels), 66)
            return labels

        self.assertNotIn(recovery.TARGET_SIZE_REVIEW, drawn())
        first = fake.application_id
        self.assertTrue(operator.check(fake, context))
        self.assertEqual(fake.application_id, first)  # Unchanged options keep the handle.
        fake.use_target_size, fake.target_size = True, 0.5
        self.assertTrue(operator.check(fake, context))
        self.assertNotIn(first, owner._application_approvals)
        revised = owner._application_approvals[fake.application_id]
        self.assertEqual(revised.target_size, 0.5)
        self.assertEqual(
            (revised.destination, revised.cursor, revised.unit, revised.max_points),
            (original.destination, original.cursor, original.unit, None),
        )
        self.assertIn(recovery.TARGET_SIZE_REVIEW, drawn())
        with self.assertRaises(self.request_error):
            self.runtime.apply_saved_result(args["context_id"], first)
        before = len(self.calls), len(self.paid), len(self.downloads)
        history = self.model_history()
        self.assertEqual(bpy.ops.ed.undo_push(message="Fixture prior state"), {"FINISHED"})
        with history:
            self.assertEqual(operator.execute(fake, context), {"FINISHED"})
            self.deliver_results()
        status = self.tools.job_status({"job_id": request_id})
        self.assertEqual(status["status"], "applied", status)
        summary = status["model_import"]
        root_name = summary["root"]
        self.assertEqual(tuple(bpy.data.objects[root_name].scale), (0.5, 0.5, 0.5))
        self.assertEqual((summary["target_size_m"], summary["scale"]), (0.5, 0.5))
        self.assertEqual(summary["dimensions_m"], [0.5, 0.0, 0.5])
        self.assertEqual(summary["bottom_z_m"], 6.0)
        self.assertEqual((len(self.calls), len(self.paid), len(self.downloads)), before)
        # One Undo removes the scaled group; the scaling is not a separate step.
        self.assertEqual(bpy.ops.ed.undo(), {"FINISHED"})
        self.assertNotIn(root_name, {obj.name for obj in bpy.data.objects})
        self.assertEqual(bpy.ops.ed.redo(), {"FINISHED"})
        self.assertEqual(tuple(bpy.data.objects[root_name].scale), (0.5, 0.5, 0.5))

    def test_native_import_of_an_edit_lands_on_its_source_at_its_size(self):
        # Providers normalize sizes; a retexture of a 3 m mesh should still be 3 m.
        self.model["id"] = "model_meshy-7-retexture"
        bpy.context.scene.scenario.edit3d_task = "RETEXTURE"
        request_id, source = self.captured_source_result(scale=(1.5, 1.5, 1.5))
        source.location = (3, -2, 1)
        bpy.context.scene.cursor.location = (4, 5, 6)
        bpy.context.view_layer.update()
        args = self.recovery_args(request_id, "import_model")
        recovery = submodule("blender.job_recovery")
        operator = recovery.SCENARIO_OT_import_saved_model
        fake = SimpleNamespace(
            context_id=args["context_id"],
            request_id=request_id,
            expected_revision=args["expected_revision"],
            asset_id="result-image",
            layout=MagicMock(),
            report=MagicMock(),
            target_size=1.0,
        )
        fake._sync_options = lambda: operator._sync_options(fake)
        fake.cancel = lambda context: operator.cancel(fake, context)
        wm = MagicMock()
        wm.invoke_props_dialog.return_value = {"RUNNING_MODAL"}
        context = SimpleNamespace(scene=bpy.context.scene, window_manager=wm)
        self.assertEqual(operator.invoke(fake, context, None), {"RUNNING_MODAL"})
        owner = self.runtime.state.model_jobs

        def approval():
            return owner._application_approvals[fake.application_id]

        def drawn():
            fake.layout = MagicMock()
            operator.draw(fake, context)
            return [call.kwargs.get("text") for call in fake.layout.label.call_args_list]

        # On by default for a shape-keeping edit, showing where and how large.
        self.assertTrue(fake.match_source)
        self.assertEqual(approval().source.name, source.name)
        self.assertEqual((approval().match_source, approval().target_size), (True, 3.0))
        for value, expected in zip(approval().placement, (3, -2, -0.5), strict=True):
            self.assertAlmostEqual(value, expected, places=5)
        labels = drawn()
        self.assertIn("Place model bottom on the edited mesh: 3.000, -2.000, -0.500", labels)
        self.assertIn("Longest side: 3.000, like the edited mesh.", labels)
        self.assertLessEqual(max(len(label) for label in labels), 66)
        # Turning it off goes back to the cursor and the saved size.
        fake.match_source = False
        self.assertTrue(operator.check(fake, context))
        self.assertEqual((approval().match_source, approval().target_size), (False, None))
        self.assertEqual(approval().placement, (4, 5, 6))
        self.assertIn("Place model bottom at cursor: 4.000, 5.000, 6.000", drawn())
        with self.assertRaises(self.request_error):
            owner.revise_model_application(fake.application_id, target_size=2, match_source=True)
        fake.match_source = True
        self.assertEqual(operator.execute(fake, context), {"FINISHED"})
        self.deliver_results()
        status = self.tools.job_status({"job_id": request_id})
        self.assertEqual(status["status"], "applied", status)
        summary = status["model_import"]
        self.assertEqual((summary["target_size_m"], summary["scale"]), (3.0, 3.0))
        low, high = self.group_bounds(status["objects"])
        for value, expected in zip(
            ((low[0] + high[0]) / 2, (low[1] + high[1]) / 2, low[2]), (3, -2, -0.5), strict=True
        ):
            self.assertAlmostEqual(value, expected, places=4)
        self.assertAlmostEqual(max(b - a for a, b in zip(low, high, strict=True)), 3.0, places=4)
        # The cursor and the source stay where they were.
        self.assertEqual(tuple(bpy.context.scene.cursor.location), (4, 5, 6))
        self.assertEqual(tuple(source.location), (3, -2, 1))

    def test_import_without_a_live_source_offers_no_match(self):
        request_id = self.recovered_model()
        approval = self.prepare_model(request_id)
        owner = self.runtime.state.model_jobs
        ticket = owner._application_approvals[approval["application_id"]]
        self.assertIsNone(ticket.source)
        with self.assertRaises(self.request_error):
            owner.revise_model_application(ticket.identifier, match_source=True)
        self.assertIn(ticket.identifier, owner._application_approvals)

    def test_native_model_review_without_a_size_keeps_an_mcp_reviewed_size(self):
        # Confirming a review prepared elsewhere never rewrites its approved size.
        request_id = self.recovered_model()
        approval = self.prepare_model(request_id, target_size_m=0.5)
        args = self.import_args(approval)
        args.update(
            request_id=request_id,
            expected_revision=approval["revision"],
            asset_id=approval["asset_id"],
        )
        self.assertEqual(bpy.ops.scenario.import_saved_model(**args), {"FINISHED"})
        self.deliver_results()
        status = self.tools.job_status({"job_id": request_id})
        self.assertEqual(status["model_import"]["target_size_m"], 0.5, status)

    def test_revising_a_model_review_checks_the_size_and_unit_options(self):
        request_id = self.recovered_model()
        approval = self.prepare_model(request_id)
        owner = self.runtime.state.model_jobs
        identifier = approval["application_id"]
        for options in (
            {"target_size": 0},
            {"target_size": 1001},
            {"target_size": float("nan")},
            {"max_points": 250000},
            {"axes": "OPENGL"},
        ):
            with self.subTest(options=options), self.assertRaises(self.request_error):
                owner.revise_model_application(identifier, **options)
        self.assertIn(identifier, owner._application_approvals)
        revised = owner.revise_model_application(identifier, target_size=2)
        self.assertEqual(revised.target_size, 2.0)
        self.assertNotIn(identifier, owner._application_approvals)
        # Clearing the size keeps the saved size under another new handle.
        cleared = owner.revise_model_application(revised.identifier)
        self.assertIsNone(cleared.target_size)
        self.assertNotEqual(cleared.identifier, revised.identifier)

    def test_shared_animated_model_import_retains_rig_and_clips_without_more_requests(self):
        request_id = self.recovered_model(animated_glb())
        before = len(self.calls), len(self.paid)
        approval = self.prepare_model(request_id)
        deferred = self.tools.apply_result_application(self.import_args(approval))
        status = deferred.finish(deferred.run())
        self.assertEqual(status["status"], "applied", status)
        rig = next(
            bpy.data.objects[name]
            for name in status["objects"]
            if bpy.data.objects[name].type == "ARMATURE"
        )
        self.assertEqual(len(rig.data.bones), 2)
        self.assertEqual(len(rig.animation_data.nla_tracks), 2)
        self.assertEqual((len(self.calls), len(self.paid)), before)
        with self.assertRaises(self.request_error):
            self.tools.apply_result_application(self.import_args(approval))

    def headless_saved_application(self, request_id, *, mesh_edit=False):
        self.assertTrue(bpy.app.background)
        service = submodule("blender.mcp_service")
        server_type = service.McpServer
        serve = server_type.serve_blocking
        context = bpy.context.window, bpy.context.scene, bpy.context.view_layer
        before = len(self.calls), len(self.paid), len(self.downloads)
        arguments = self.recovery_args(request_id, "import_model")
        del arguments["action"]
        arguments["asset_id"] = "result-image"
        if mesh_edit:
            arguments["purpose"] = "mesh_edit"
        completed = []

        def serve_once(server, stop_event, *, before_process):
            # Port zero is test-only; connect to the OS-assigned listening port.
            url = f"http://127.0.0.1:{server._httpd.server_address[1]}/mcp"

            def client():
                try:
                    with httpx.Client(trust_env=False, timeout=10) as connection:

                        def call(name, arguments):
                            response = connection.post(
                                url,
                                json={
                                    "jsonrpc": "2.0",
                                    "id": 1,
                                    "method": "tools/call",
                                    "params": {"name": name, "arguments": arguments},
                                },
                            )
                            response.raise_for_status()
                            value = response.json()
                            self.assertNotIn("error", value)
                            return value["result"]

                        prepared = call("prepare_result_application", arguments)
                        self.assertFalse(prepared.get("isError"), prepared)
                        approval = json.loads(prepared["content"][0]["text"])
                        applied = call("apply_result_application", self.import_args(approval))
                        self.assertFalse(applied.get("isError"), applied)
                        completed.append(json.loads(applied["content"][0]["text"]))
                        replay = call("apply_result_application", self.import_args(approval))
                        self.assertTrue(replay.get("isError"), replay)
                finally:
                    stop_event.set()

            with ThreadPoolExecutor(max_workers=1) as pool:
                future = pool.submit(client)
                serve(server, stop_event, before_process=before_process)
                future.result(15)

        def ephemeral_server(host, port, *args, **kwargs):
            return server_type(host, 0, *args, **kwargs)

        with (
            patch.object(server_type, "serve_blocking", serve_once),
            patch.object(service, "McpServer", side_effect=ephemeral_server),
        ):
            self.assertEqual(service.cli([]), 0)
        self.assertEqual((bpy.context.window, bpy.context.scene, bpy.context.view_layer), context)
        self.assertEqual((len(self.calls), len(self.paid), len(self.downloads)), before)
        self.assertEqual(len(completed), 1)
        self.assertEqual(completed[0]["status"], "applied", completed[0])
        return completed[0]

    def test_headless_mcp_loop_imports_saved_rig_and_animation_without_replay(self):
        request_id = self.recovered_model(animated_glb())
        active = bpy.context.view_layer.objects.active
        status = self.headless_saved_application(request_id)
        rig = next(
            bpy.data.objects[name]
            for name in status["objects"]
            if bpy.data.objects[name].type == "ARMATURE"
        )
        self.assertEqual(len(rig.data.bones), 2)
        self.assertEqual(len(rig.animation_data.nla_tracks), 2)
        self.assertEqual(bpy.context.view_layer.objects.active, active)

    def test_headless_mcp_loop_applies_saved_mesh_without_replay(self):
        request_id = self.recovered_mesh_edit()
        source = bpy.context.view_layer.objects.active
        original = source.data
        status = self.headless_saved_application(request_id, mesh_edit=True)
        self.assertEqual(status["mesh_edit"]["target"], source.name)
        self.assertEqual(len(source.data.vertices), 3)
        self.assertEqual(bpy.data.objects[status["mesh_edit"]["original"]].data, original)
        self.assertEqual(bpy.context.view_layer.objects.active, source)

    def test_native_animated_model_import_uses_shared_approval(self):
        request_id = self.recovered_model(animated_glb())
        before = len(self.calls), len(self.paid)
        approval = self.prepare_model(request_id)
        args = self.import_args(approval)
        args.update(
            request_id=request_id,
            expected_revision=approval["revision"],
            asset_id=approval["asset_id"],
        )
        self.assertEqual(bpy.ops.scenario.import_saved_model(**args), {"FINISHED"})
        self.deliver_results()
        self.assertEqual(self.store.get(request_id).state, self.storemod.JobState.APPLIED)
        self.assertEqual(sum(obj.type == "ARMATURE" for obj in bpy.context.scene.objects), 1)
        self.assertEqual((len(self.calls), len(self.paid)), before)

    def test_changed_model_cursor_during_verification_prevents_import(self):
        request_id = self.recovered_model()
        approval = self.prepare_model(request_id)
        before = set(bpy.data.objects)
        deferred = self.tools.apply_result_application(self.import_args(approval))
        result = deferred.run()
        bpy.context.scene.cursor.location.x += 1
        status = deferred.finish(result)
        self.assertEqual(status["status"], "ready", status)
        self.assertTrue(status["error"])
        self.assertEqual(set(bpy.data.objects), before)

    def test_native_model_import_uses_the_same_single_approval(self):
        request_id = self.recovered_model()
        approval = self.prepare_model(request_id)
        args = self.import_args(approval)
        args.update(
            request_id=request_id,
            expected_revision=approval["revision"],
            asset_id=approval["asset_id"],
        )
        self.assertEqual(bpy.ops.scenario.import_saved_model(**args), {"FINISHED"})
        self.deliver_results()
        self.assertEqual(self.store.get(request_id).state, self.storemod.JobState.APPLIED)
        with self.assertRaisesRegex(RuntimeError, "Model import was not started"):
            bpy.ops.scenario.import_saved_model(**args)

    def test_model_receipt_retry_does_not_repeat_scene_import(self):
        request_id = self.recovered_model()
        approval = self.prepare_model(request_id)
        deferred = self.tools.apply_result_application(self.import_args(approval))
        result = deferred.run()
        active_store = self.runtime.state.model_jobs.store
        original = active_store.transition

        def fail_receipt(*args, **kwargs):
            if kwargs.get("state") == self.storemod.JobState.APPLIED:
                raise OSError("synthetic receipt failure")
            return original(*args, **kwargs)

        with patch.object(active_store, "transition", side_effect=fail_receipt):
            status = deferred.finish(result)
        self.assertEqual(status["status"], "applying", status)
        self.assertIn("retry_receipt", status["actions"])
        before = set(bpy.data.objects)
        with patch.object(
            submodule("blender.job_session"),
            "import_snapshot",
            side_effect=AssertionError("Repeated import"),
        ):
            status = self.tools.recover_local_job(self.recovery_args(request_id, "retry_receipt"))
        self.assertEqual(status["status"], "applied", status)
        self.assertEqual(set(bpy.data.objects), before)
        self.assertEqual(len(status["objects"]), 2)

    def test_model_shutdown_rejects_receipt_retry_without_changing_saved_claim(self):
        request_id = self.recovered_model()
        approval = self.prepare_model(request_id)
        deferred = self.tools.apply_result_application(self.import_args(approval))
        result = deferred.run()
        owner = self.runtime.state.model_jobs
        original = owner.store.transition

        def fail_receipt(*args, **kwargs):
            if kwargs.get("state") == self.storemod.JobState.APPLIED:
                raise OSError("synthetic receipt failure")
            return original(*args, **kwargs)

        with patch.object(owner.store, "transition", side_effect=fail_receipt):
            status = deferred.finish(result)
        self.assertEqual(status["status"], "applying", status)
        pending = owner._receipts[request_id]
        record, before = owner.store.get(request_id), set(bpy.data.objects)
        owner.session.shutdown()
        with self.assertRaises(self.origin_error):
            owner.session.retry_model_receipt(pending)
        self.assertEqual(owner.store.get(request_id), record)
        self.assertEqual(set(bpy.data.objects), before)

    def test_model_mode_change_during_verification_preserves_ready_claim(self):
        request_id = self.recovered_model()
        bpy.ops.mesh.primitive_cube_add()
        approval = self.prepare_model(request_id)
        deferred = self.tools.apply_result_application(self.import_args(approval))
        result = deferred.run()
        before = self.store.get(request_id), set(bpy.data.objects)
        bpy.ops.object.mode_set(mode="EDIT")
        try:
            status = deferred.finish(result)
            self.assertEqual(status["status"], "ready", status)
            self.assertEqual((self.store.get(request_id), set(bpy.data.objects)), before)
        finally:
            bpy.ops.object.mode_set(mode="OBJECT")

    def test_model_incomplete_rollback_retains_claim_and_forbids_reimport(self):
        request_id = self.recovered_model()
        approval = self.prepare_model(request_id)
        deferred = self.tools.apply_result_application(self.import_args(approval))
        result = deferred.run()
        module = submodule("blender.model_application")
        original = module._publish

        def fail(*args):
            original(*args)
            raise RuntimeError("synthetic publication failure")

        with (
            patch.object(module, "_publish", side_effect=fail),
            patch.object(module, "_remove_new_data"),
        ):
            status = deferred.finish(result)
        self.assertEqual(status["status"], "applying", status)
        self.assertNotIn("retry_receipt", status["actions"])
        self.assertNotIn("import_model", status["actions"])
        with self.assertRaises(self.request_error):
            self.prepare_model(request_id)

    def test_model_temporary_cleanup_failure_still_saves_success_once(self):
        request_id = self.recovered_model()
        approval = self.prepare_model(request_id)
        deferred = self.tools.apply_result_application(self.import_args(approval))
        result = deferred.run()
        before = len(self.calls), len(self.paid)
        cleanup = tempfile.TemporaryDirectory.cleanup

        def fail(directory):
            cleanup(directory)
            raise OSError("synthetic cleanup failure")

        with patch.object(tempfile.TemporaryDirectory, "cleanup", fail):
            status = deferred.finish(result)
        self.assertEqual(status["status"], "applied", status)
        self.assertEqual(len(status["objects"]), 2)
        self.assertEqual((len(self.calls), len(self.paid)), before)
        fresh = self.prepare_model(request_id)
        self.assertTrue(fresh["reuse"])
        self.assertEqual((len(self.calls), len(self.paid)), before)

    def model_history(self):
        """Enable real memfile history; production checkpoints run on desktop only."""
        preferences = bpy.context.preferences.edit
        settings = preferences.use_global_undo, preferences.undo_steps
        preferences.use_global_undo, preferences.undo_steps = True, 32

        def restore():
            preferences.use_global_undo, preferences.undo_steps = settings

        self.addCleanup(restore)
        # Force eligibility to exercise real undo operators in the background runner.
        return patch.object(
            submodule("blender.model_application"), "_undo_enabled", return_value=True
        )

    def test_model_native_undo_removes_only_the_import_and_redo_restores_it(self):
        request_id = self.recovered_model()
        history = self.model_history()
        scene_name = bpy.context.scene.name

        def scene():
            # History replaces RNA wrappers; resolve the scene again by name.
            restored = bpy.data.scenes[scene_name]
            bpy.context.window.scene = restored
            return restored

        self.assertEqual(bpy.ops.ed.undo_push(message="Fixture prior state"), {"FINISHED"})
        # The user's neighbouring step, then a script edit without its own step.
        scene()["recorded_user_edit"] = "kept"
        self.assertEqual(bpy.ops.ed.undo_push(message="Fixture user edit"), {"FINISHED"})
        scene()["unrecorded_user_edit"] = "kept"
        before = {obj.name for obj in bpy.data.objects}
        with history:
            status = self.finish_application(self.prepare_model(request_id))
        self.assertEqual(status["status"], "applied", status)
        after = {obj.name for obj in bpy.data.objects}
        # The new group adds its root empty beside the two imported objects.
        self.assertEqual(len(after - before), 3)
        self.assertLess(set(status["objects"]), after - before)
        record = self.store.get(request_id)
        calls = len(self.calls), len(self.paid), len(self.downloads)

        self.assertEqual(bpy.ops.ed.undo(), {"FINISHED"})
        self.assertEqual({obj.name for obj in bpy.data.objects}, before)
        self.assertEqual(scene().get("recorded_user_edit"), "kept")
        self.assertEqual(scene().get("unrecorded_user_edit"), "kept")
        self.assertEqual(self.store.get(request_id), record)
        self.assertTrue(self.prepare_model(request_id)["reuse"])

        self.assertEqual(bpy.ops.ed.redo(), {"FINISHED"})
        self.assertEqual({obj.name for obj in bpy.data.objects}, after)
        self.assertEqual(scene().get("recorded_user_edit"), "kept")
        self.assertEqual(scene().get("unrecorded_user_edit"), "kept")
        self.assertFalse(
            any(item.name.startswith("Scenario import staging") for item in bpy.data.scenes)
        )
        self.assertEqual(self.store.get(request_id), record)
        self.assertEqual((len(self.calls), len(self.paid), len(self.downloads)), calls)

    def test_model_failed_undo_preparation_imports_nothing_and_allows_review(self):
        request_id = self.recovered_model()
        module = submodule("blender.model_application")
        before, calls = set(bpy.data.objects), (len(self.calls), len(self.paid))
        with (
            patch.object(module, "_undo_enabled", return_value=True),
            patch.object(
                module, "_undo_push", side_effect=RuntimeError("fixture unavailable history")
            ),
        ):
            status = self.finish_application(self.prepare_model(request_id))
        self.assertEqual(status["status"], "apply_failed", status)
        self.assertEqual(set(bpy.data.objects), before)
        self.assertIn("import_model", status["actions"])
        self.assertEqual((len(self.calls), len(self.paid)), calls)

    def test_model_failed_final_undo_checkpoint_keeps_import_without_replay(self):
        request_id = self.recovered_model()
        module = submodule("blender.model_application")
        with (
            patch.object(module, "_undo_enabled", return_value=True),
            patch.object(
                module,
                "_undo_push",
                side_effect=[None, RuntimeError("fixture unavailable history")],
            ),
            self.assertLogs("blender_master.jobs", "WARNING") as logs,
        ):
            status = self.finish_application(self.prepare_model(request_id))
        self.assertEqual(status["status"], "applied", status)
        self.assertEqual(len(status["objects"]), 2)
        self.assertNotIn("retry_receipt", status["actions"])
        self.assertIn("undo could not be recorded", "\n".join(logs.output))

    def test_model_background_import_records_no_desktop_history(self):
        request_id = self.recovered_model()
        module = submodule("blender.model_application")
        with patch.object(
            module, "_undo_push", side_effect=AssertionError("Background history checkpoint")
        ):
            status = self.finish_application(self.prepare_model(request_id))
        self.assertEqual(status["status"], "applied", status)
        self.assertEqual(len(status["objects"]), 2)

    def recovered_package(self, files):
        """Save one finished job whose results are (media type, bytes, metadata) by asset ID."""
        module = submodule("blender.model_application")
        names = module._PACKAGE_DATA
        before = {name: {value.name for value in getattr(bpy.data, name)} for name in names}

        def cleanup():
            for name in names:
                if name == "images":
                    continue  # Existing fixture cleanup owns images after session shutdown.
                values = getattr(bpy.data, name)
                for value in tuple(values):
                    if value.name not in before[name]:
                        values.remove(value, do_unlink=True)

        self.addCleanup(cleanup)
        self.asset_files, self.remote_status = dict(files), "success"
        result = self.mcp_submit(self.mcp_quote())
        owner = self.runtime.state.model_jobs
        owner.submissions[result["local_id"]].result(5)
        owner.session.invalidate_all()  # Undo: the automatic image import stops for review
        self.deliver_results()
        self.runtime.state.reset()
        self.runtime.inspect_model_jobs()
        self.assertEqual(self.store.get(result["local_id"]).state, self.storemod.JobState.READY)
        return result["local_id"]

    def package_exports(self):
        return textured_model_exports(Path(self.enterContext(tempfile.TemporaryDirectory())))

    def obj_package(self, *, copies=False):
        """A legacy OBJ package beside a GLB alias: OBJ, MTL with a missing map, albedo.

        With `copies`, the OBJ, MTL and albedo name the GLB as their parent, like the
        format copies Meshy returns, so the job's download leaves them for a fetch.
        """
        from helpers import FIXTURES

        exports = self.package_exports()
        obj = exports["obj"].read_text().replace("mtllib cube.mtl", "mtllib result-obj.mtl")
        mtl = exports["mtl"].read_text().replace("map_Kd tex.png", "map_Kd result-obj_albedo.png")
        glb = (FIXTURES / "synthetic/static-triangle.glb").read_bytes()
        lineage = {"parentId": "result-glb"} if copies else {}
        return self.recovered_package(
            {
                "result-obj": ("model/obj", obj.encode(), {"type": "txt23d", **lineage}),
                "result-mtl": (
                    "model/mtl",
                    (mtl + "map_Pm result-obj_metallic.png\n").encode(),
                    {"type": "3d-texture-mtl", **lineage},
                ),
                "result-albedo": (
                    "image/png",
                    exports["png"].read_bytes(),
                    {"type": "3d-texture-albedo", **lineage},
                ),
                "result-glb": ("model/glb", glb, {"type": "txt23d"}),
            }
        )

    def prepare_package(self, request_id, key, **options):
        args = self.recovery_args(request_id, "import_model")
        del args["action"]
        args["asset_id"] = key
        return self.tools.prepare_result_application(dict(args, **options))

    def saved_file(self, request_id, asset_id):
        item = next(i for i in self.store.get(request_id).results if i.asset.asset_id == asset_id)
        (path,) = self.runtime.paths().state_dir.rglob(item.receipt.name)
        return path

    def test_obj_package_imports_and_reuses_with_every_member_claimed(self):
        request_id = self.obj_package()
        owner = self.runtime.state.model_jobs
        status = self.tools.job_status({"job_id": request_id})
        self.assertEqual(
            [unit["key"] for unit in status["import_units"]], ["result-glb", "result-obj"]
        )
        glb, obj = status["import_units"]
        self.assertEqual((glb["format"], glb["primary"], glb["importable"]), ("glb", True, True))
        self.assertEqual((obj["format"], obj["primary"], obj["kind"]), ("obj", False, "mesh"))
        members = [
            {"asset_id": "result-obj", "role": "model", "media_type": "model/obj"},
            {"asset_id": "result-mtl", "role": "material", "media_type": "model/mtl"},
            {"asset_id": "result-albedo", "role": "albedo", "media_type": "image/png"},
        ]
        self.assertEqual(obj["members"], members)
        self.assertEqual(status["import_findings"], [])
        # Both units import as a new group or apply in place, the GLB alias included.
        self.assertIn("import_model", status["actions"])
        self.assertIn("apply_mesh", status["actions"])
        recovery = submodule("blender.job_recovery")
        labels = [
            item.label
            for item in recovery.result_actions(owner.views[request_id])
            if item.action in {"import_model", "apply_mesh"}
        ]
        self.assertEqual(
            labels,
            [
                "Import GLB model (4)",
                "Import alternate: OBJ (1)",
                "Apply mesh edit (4)",
                "Apply alternate mesh edit: OBJ (1)",
            ],
        )
        before = len(self.calls), len(self.paid), len(self.downloads)
        bpy.context.scene.cursor.location = (4, 5, 6)
        approval = self.prepare_package(request_id, "result-obj")
        self.assertEqual((approval["kind"], approval["format"]), ("model", "obj"))
        self.assertFalse(approval["primary"])
        self.assertEqual(approval["members"], members)
        self.assertIn("dropped_references", approval["note"])
        status = self.finish_application(approval)
        self.assertEqual(status["status"], "applied", status)
        summary = dict(status["model_import"])
        size = {key: summary.pop(key) for key in SIZE_FIELDS}
        self.assertEqual(
            summary,
            {
                "unit": "result-obj",
                "format": "obj",
                "members": ["result-obj", "result-mtl", "result-albedo"],
                "dropped_references": 1,
                "frame_rate_mismatch": False,
                "splat": None,
            },
        )
        (name,) = status["objects"]
        root = bpy.data.objects[name].parent
        self.assertEqual(
            (size["root"], size["target_size_m"], size["scale"], size["bottom_z_m"]),
            (root.name, None, 1.0, 6.0),
        )
        low, high = self.group_bounds(status["objects"])
        self.assertEqual(
            [round(hi - lo, 4) for lo, hi in zip(low, high, strict=True)], size["dimensions_m"]
        )
        self.assertEqual(root["scenario_assets"], "result-obj,result-mtl,result-albedo")
        approval = self.prepare_package(request_id, "result-obj")
        self.assertTrue(approval["reuse"])
        status = self.finish_application(approval)
        self.assertEqual(status["local_applications"][-1]["state"], "applied")
        self.assertEqual(
            status["local_applications"][-1]["asset_ids"],
            ["result-obj", "result-mtl", "result-albedo"],
        )
        self.assertEqual(len(status["objects"]), 2)
        self.assertEqual((len(self.calls), len(self.paid), len(self.downloads)), before)
        with self.assertRaises(self.request_error):
            self.tools.apply_result_application(self.import_args(approval))

    def test_glb_format_copies_download_when_a_result_needs_them(self):
        request_id = self.obj_package(copies=True)
        saved = {
            item.asset.asset_id: (item.asset.on_demand, item.receipt is not None)
            for item in self.store.get(request_id).results
        }
        self.assertEqual(
            saved,
            {
                "result-obj": (True, False),
                "result-mtl": (True, False),
                "result-albedo": (True, False),
                "result-glb": (False, True),
            },
        )
        status = self.tools.job_status({"job_id": request_id})
        self.assertEqual(status["status"], "ready")
        self.assertEqual(
            [unit["key"] for unit in status["import_units"]], ["result-glb", "result-obj"]
        )
        for action in ("import_model", "apply_mesh", "apply_material"):
            self.assertIn(action, status["actions"])
        jobs = submodule("blender.model_jobs")
        # The material needs its one map, then the OBJ unit its OBJ and MTL.
        bpy.ops.mesh.primitive_cube_add()
        steps = (
            (lambda: self.prepare_material(request_id), "file", 1),
            (lambda: self.prepare_package(request_id, "result-obj"), "2 files", 2),
        )
        for prepare, files, count in steps:
            before = len(self.downloads)
            with self.assertRaises(jobs.FilesDownloading) as caught:
                prepare()
            self.assertIn(f"Downloading the {files} this result needs", str(caught.exception))
            self.deliver_results()
            self.assertEqual(len(self.downloads), before + count)
            status = self.tools.job_status({"job_id": request_id})
            self.assertEqual((status["status"], status["error"]), ("ready", None), status)
            self.assertNotIn(jobs.FILES_FETCHING, status["status_notes"])
        self.assertTrue(all(item["downloaded"] for item in status["results"]), status)
        before = len(self.downloads)
        approval = self.prepare_package(request_id, "result-obj")
        self.assertEqual((approval["kind"], approval["format"]), ("model", "obj"))
        status = self.finish_application(approval)
        self.assertEqual(status["status"], "applied", status)
        self.assertEqual(
            status["model_import"]["members"], ["result-obj", "result-mtl", "result-albedo"]
        )
        self.assertEqual(len(self.downloads), before)

    def test_package_member_changed_after_verification_keeps_the_job_unclaimed(self):
        request_id = self.obj_package()
        approval = self.prepare_package(request_id, "result-obj")
        record, objects = self.store.get(request_id), set(bpy.data.objects)
        deferred = self.tools.apply_result_application(self.import_args(approval))
        result = deferred.run()
        path = self.saved_file(request_id, "result-mtl")
        path.write_bytes(path.read_bytes() + b"# changed after verification\n")
        status = deferred.finish(result)
        self.assertEqual(status["status"], "ready", status)
        self.assertTrue(status["error"].startswith("Nothing was imported:"), status["error"])
        self.assertEqual((status["local_applications"], status["model_import"]), ([], None))
        self.assertEqual(self.store.get(request_id), record)
        self.assertEqual(set(bpy.data.objects), objects)

    def test_obj_package_import_is_one_native_undo_step(self):
        # Every saved format imports through import_snapshot, which records the
        # same two checkpoints as the GLB import.
        request_id = self.obj_package()
        module = submodule("blender.model_application")
        history = self.model_history()
        scene_name = bpy.context.scene.name

        def scene():
            # History replaces RNA wrappers; resolve the scene again by name.
            restored = bpy.data.scenes[scene_name]
            bpy.context.window.scene = restored
            return restored

        self.assertEqual(bpy.ops.ed.undo_push(message="Fixture prior state"), {"FINISHED"})
        scene()["unrecorded_user_edit"] = "kept"
        before = {obj.name for obj in bpy.data.objects}
        approval = self.prepare_package(request_id, "result-obj")
        pushes = []
        push = module._undo_push

        def record_push(message):
            pushes.append(message)
            push(message)

        with history, patch.object(module, "_undo_push", side_effect=record_push):
            status = self.finish_application(approval)
        self.assertEqual(status["status"], "applied", status)
        self.assertEqual(pushes, ["Before Scenario model import", "Scenario model import"])
        after = {obj.name for obj in bpy.data.objects}
        # The new group's root empty and the OBJ mesh.
        self.assertEqual(len(after - before), 2)
        record = self.store.get(request_id)
        calls = len(self.calls), len(self.paid), len(self.downloads)

        self.assertEqual(bpy.ops.ed.undo(), {"FINISHED"})
        self.assertEqual({obj.name for obj in bpy.data.objects}, before)
        self.assertEqual(scene().get("unrecorded_user_edit"), "kept")
        self.assertEqual(self.store.get(request_id), record)

        self.assertEqual(bpy.ops.ed.redo(), {"FINISHED"})
        self.assertEqual({obj.name for obj in bpy.data.objects}, after)
        self.assertFalse(
            any(item.name.startswith("Scenario import staging") for item in bpy.data.scenes)
        )
        self.assertEqual(self.store.get(request_id), record)
        self.assertEqual((len(self.calls), len(self.paid), len(self.downloads)), calls)

    def test_changed_glb_after_verification_now_stays_ready_before_a_claim(self):
        request_id = self.recovered_model()
        approval = self.prepare_model(request_id)
        record = self.store.get(request_id)
        deferred = self.tools.apply_result_application(self.import_args(approval))
        result = deferred.run()
        path = self.saved_file(request_id, "result-image")
        path.write_bytes(path.read_bytes() + b"changed")
        status = deferred.finish(result)
        # The preflight runs before the claim: no apply_failed transition is recorded.
        self.assertEqual(status["status"], "ready", status)
        self.assertIn("changed", status["error"])
        self.assertEqual(self.store.get(request_id), record)

    def test_fbx_package_reports_a_scene_frame_rate_mismatch_without_retiming(self):
        exports = self.package_exports()
        request_id = self.recovered_package(
            {"result-fbx": ("application/vnd.autodesk.fbx", exports["fbx"].read_bytes(), {})}
        )
        scene = bpy.context.scene
        scene.render.fps, scene.render.fps_base = 30, 1.0
        approval = self.prepare_package(request_id, "result-fbx")
        self.assertEqual((approval["format"], approval["primary"]), ("fbx", True))
        self.assertIn("frame_rate_mismatch", approval["note"])
        status = self.finish_application(approval)
        self.assertEqual(status["status"], "applied", status)
        self.assertTrue(status["model_import"]["frame_rate_mismatch"])
        self.assertEqual((scene.render.fps, scene.render.fps_base), (30, 1.0))
        view = self.runtime.state.model_jobs.views[request_id]
        rows = [item.label for item in submodule("blender.job_recovery").result_actions(view)]
        self.assertIn("Clips keep the file's frame rate, which differs from the scene's", rows)
        images = [
            image
            for name in status["objects"]
            for slot in bpy.data.objects[name].material_slots
            for node in slot.material.node_tree.nodes
            if node.type == "TEX_IMAGE"
            for image in (node.image,)
        ]
        self.assertTrue(images)
        self.assertTrue(all(image.packed_file and image.filepath == "" for image in images))

    def test_fbx_and_obj_units_apply_in_place_through_mcp_and_the_native_review(self):
        # Tencent UV Unwrapping's shape: an FBX first, OBJ alternates and a map.
        exports = self.package_exports()
        obj = exports["obj"].read_text().replace("mtllib cube.mtl", "mtllib result-obj.mtl")
        request_id = self.recovered_package(
            {
                "result-fbx": ("model/x-fbx", exports["fbx"].read_bytes(), {"type": "3d23d"}),
                "result-obj": ("model/obj", obj.encode(), {"type": "3d23d"}),
                "result-mtl": ("model/mtl", exports["mtl"].read_bytes(), {}),
                "result-albedo": ("image/png", exports["png"].read_bytes(), {}),
            }
        )
        owner = self.runtime.state.model_jobs
        status = self.tools.job_status({"job_id": request_id})
        self.assertIn("apply_mesh", status["actions"])
        numbers = {key: index for index, key in enumerate(owner.views[request_id].asset_ids, 1)}
        recovery = submodule("blender.job_recovery")
        labels = [
            item.label
            for item in recovery.result_actions(owner.views[request_id])
            if item.action == "apply_mesh"
        ]
        self.assertEqual(
            labels,
            [
                f"Apply mesh edit: FBX ({numbers['result-fbx']})",
                f"Apply alternate mesh edit: OBJ ({numbers['result-obj']})",
            ],
        )
        bpy.ops.mesh.primitive_cube_add()
        source = bpy.context.view_layer.objects.active
        op, ticket = self.mesh_dialog(request_id, "result-fbx")
        self.assertEqual((op.result_format, op.result_role), ("FBX", "primary"))
        self.assertEqual((ticket.format, ticket.primary), ("fbx", True))
        # A unit's MTL or map is not a result of its own.
        with self.assertRaises(self.request_error):
            self.prepare_mesh_edit(request_id, asset_id="result-mtl")
        before = len(self.calls), len(self.paid), len(self.downloads)
        old_mesh = source.data
        approval = self.prepare_mesh_edit(request_id, asset_id="result-obj")
        self.assertEqual((approval["format"], approval["primary"]), ("obj", False))
        status = self.finish_application(approval)
        self.assertEqual(status["status"], "applied", status)
        self.assertNotEqual(source.data, old_mesh)
        self.assertEqual(status["mesh_edit"]["policy"], "REMESH")
        approval = self.prepare_mesh_edit(request_id, asset_id="result-fbx")
        self.assertTrue(approval["reuse"])
        status = self.finish_application(approval)
        self.assertEqual(status["local_applications"][-1]["asset_ids"], ["result-fbx"])
        self.assertEqual((len(self.calls), len(self.paid), len(self.downloads)), before)

    def test_a_splat_unit_is_not_offered_for_a_mesh_edit(self):
        request_id = self.splat_job()
        bpy.ops.mesh.primitive_cube_add()
        record = self.store.get(request_id)
        with self.assertRaises(self.request_error):
            self.prepare_mesh_edit(request_id, asset_id="result-spz")
        self.assertEqual(self.store.get(request_id), record)
        approval = self.prepare_mesh_edit(request_id, asset_id="result-glb")
        self.assertEqual((approval["format"], approval["primary"]), ("glb", True))

    def test_splat_results_are_offered_and_unsupported_models_are_not(self):
        request_id = self.recovered_package(
            {
                "result-spz": ("model/spz", b"\x1f\x8b" + bytes(30), {"type": "img2splat"}),
                "result-stl": ("model/stl", b"solid fixture\n", {}),
            }
        )
        status = self.tools.job_status({"job_id": request_id})
        self.assertEqual(
            [(u["key"], u["format"], u["kind"], u["importable"]) for u in status["import_units"]],
            [("result-spz", "spz", "splat", True)],
        )
        self.assertEqual(
            status["import_findings"], [{"asset_id": "result-stl", "reason": "unsupported-format"}]
        )
        self.assertIn("import_model", status["actions"])
        recovery = submodule("blender.job_recovery")
        view = self.runtime.state.model_jobs.views[request_id]
        labels = [i.label for i in recovery.result_actions(view) if i.action == "import_model"]
        self.assertEqual(labels, ["Import splats: SPZ (1)"])
        with self.assertRaises(self.request_error):
            self.prepare_package(request_id, "result-stl")

    def test_native_package_review_names_the_files_and_cancel_discards(self):
        request_id = self.obj_package()
        args = self.recovery_args(request_id, "import_model")
        operator = submodule("blender.job_recovery").SCENARIO_OT_import_saved_model
        fake = SimpleNamespace(
            context_id=args["context_id"],
            request_id=request_id,
            expected_revision=args["expected_revision"],
            asset_id="result-obj",
            layout=MagicMock(),
            report=MagicMock(),
        )
        wm = MagicMock()
        wm.invoke_props_dialog.return_value = {"RUNNING_MODAL"}
        context = SimpleNamespace(scene=bpy.context.scene, window_manager=wm)
        self.assertEqual(operator.invoke(fake, context, None), {"RUNNING_MODAL"})
        owner = self.runtime.state.model_jobs
        self.assertIn(fake.application_id, owner._application_approvals)
        snapshot = dict(vars(fake))
        operator.draw(fake, context)
        self.assertEqual(vars(fake), snapshot)  # Drawing only displays prepared text.
        labels = [call.kwargs.get("text") for call in fake.layout.label.call_args_list]
        self.assertIn("Selected: OBJ + MTL + 1 map (alternate result)", labels)
        self.assertIn("Leave out maps that were not saved with this job.", labels)
        # The existing 480 px model dialog was verified with 66-character lines.
        self.assertLessEqual(max(len(label) for label in labels), 66)
        recovery = submodule("blender.job_recovery")
        for lines in (*recovery.MODEL_REVIEW.values(), recovery.SPLAT_REVIEW):
            self.assertLessEqual(max(len(line) for line in lines), 66)
        operator.cancel(fake, context)
        self.assertNotIn(fake.application_id, owner._application_approvals)
        objects = set(bpy.data.objects)
        self.assertEqual(self.store.get(request_id).state, self.storemod.JobState.READY)
        self.assertEqual(set(bpy.data.objects), objects)
        self.assertEqual(len(self.paid), 1)

    def splat_job(self, files=None):
        """A finished job with a primary GLB and an alternate SPZ splat world."""
        from helpers import FIXTURES

        points = [(index % 4, 1, -(index // 4)) for index in range(12)]
        glb = (FIXTURES / "synthetic/static-triangle.glb").read_bytes()
        return self.recovered_package(
            files
            or {
                "result-spz": ("model/spz", spz_bytes(points), {"type": "img2splat"}),
                "result-glb": ("model/gltf-binary", glb, {"type": "img23d"}),
            }
        )

    def test_spz_imports_as_points_under_reviewed_options_without_requests(self):
        request_id = self.splat_job()
        owner = self.runtime.state.model_jobs
        status = self.tools.job_status({"job_id": request_id})
        self.assertEqual(
            [(u["key"], u["format"], u["kind"], u["primary"]) for u in status["import_units"]],
            [("result-glb", "glb", "mesh", True), ("result-spz", "spz", "splat", False)],
        )
        recovery = submodule("blender.job_recovery")
        labels = [
            item.label
            for item in recovery.result_actions(owner.views[request_id])
            if item.action == "import_model"
        ]
        self.assertEqual(labels, ["Import GLB model (2)", "Import alternate splats: SPZ (1)"])
        # Splat options belong to SPZ, PLY and .splat units only.
        with self.assertRaises(self.request_error):
            self.prepare_package(request_id, "result-glb", splat_axes="OPENCV")
        args = self.recovery_args(request_id, "import_model")
        del args["action"]
        with self.assertRaises(ValueError):
            self.tools.prepare_result_application(dict(args, splat_max_points=250000))
        with self.assertRaises(ValueError):
            self.tools.prepare_result_application(
                dict(args, purpose="world", asset_id="result-spz", splat_axes="OPENGL")
            )
        with self.assertRaises(self.request_error):
            self.prepare_package(request_id, "result-spz", splat_max_points=1234)
        before = len(self.calls), len(self.paid), len(self.downloads)
        bpy.context.scene.cursor.location = (1, 2, 3)
        default = self.prepare_package(request_id, "result-spz")
        self.assertEqual(default["splat_options"], {"max_points": 1000000, "axes": "OPENGL"})
        self.assertIn("point cloud", default["note"])
        approval = self.prepare_package(
            request_id, "result-spz", splat_max_points=250000, splat_axes="OPENCV"
        )
        self.assertEqual(approval["splat_options"], {"max_points": 250000, "axes": "OPENCV"})
        self.assertEqual(
            approval["members"],
            [{"asset_id": "result-spz", "role": "model", "media_type": "model/spz"}],
        )
        splats = submodule("core.scene.splats")
        threads = []
        decode = splats.decode

        def record(*args, **kwargs):
            threads.append(threading.current_thread() is threading.main_thread())
            return decode(*args, **kwargs)

        with patch.object(splats, "decode", side_effect=record):
            status = self.finish_application(approval)
        self.assertEqual(threads, [False])
        self.assertEqual(status["status"], "applied", status)
        summary = dict(status["model_import"])
        size = {key: summary.pop(key) for key in SIZE_FIELDS}
        self.assertEqual(
            summary,
            {
                "unit": "result-spz",
                "format": "spz",
                "members": ["result-spz"],
                "dropped_references": 0,
                "frame_rate_mismatch": False,
                "splat": {
                    "points_total": 12,
                    "points_kept": 12,
                    "step": 1,
                    "axes": "OPENCV",
                    "spz_extensions": False,
                },
            },
        )
        (name,) = status["objects"]
        obj = bpy.data.objects[name]
        self.assertEqual(len(obj.data.vertices), 12)
        self.assertEqual(obj.parent["scenario_assets"], "result-spz")
        self.assertEqual(
            (size["root"], size["target_size_m"], size["scale"]), (obj.parent.name, None, 1.0)
        )
        self.assertEqual(len(size["dimensions_m"]), 3)
        self.assertEqual(obj.modifiers[0].type, "NODES")
        rows = [item.label for item in recovery.result_actions(owner.views[request_id])]
        self.assertIn("Shown as points: 12 of 12 splats", rows)
        with self.assertRaises(self.request_error):
            self.tools.apply_result_application(self.import_args(approval))
        # A review of the earlier saved revision cannot be used after the import.
        with self.assertRaises(self.request_error):
            self.tools.apply_result_application(self.import_args(default))
        reuse = self.prepare_package(request_id, "result-spz")
        self.assertTrue(reuse["reuse"])
        status = self.finish_application(reuse)
        self.assertEqual(status["local_applications"][-1]["asset_ids"], ["result-spz"])
        self.assertEqual(status["local_applications"][-1]["state"], "applied")
        self.assertEqual(status["model_import"]["splat"]["axes"], "OPENGL")
        self.assertEqual(len(status["objects"]), 2)
        self.assertEqual((len(self.calls), len(self.paid), len(self.downloads)), before)

    def test_spz_extension_flag_is_reported_after_import(self):
        points = [(index, 0, 0) for index in range(3)]
        request_id = self.splat_job(
            {"result-spz": ("model/spz", spz_bytes(points, flags=0x3), {"type": "img2splat"})}
        )
        status = self.finish_application(self.prepare_package(request_id, "result-spz"))
        self.assertEqual(status["status"], "applied", status)
        self.assertTrue(status["model_import"]["splat"]["spz_extensions"])
        view = self.runtime.state.model_jobs.views[request_id]
        rows = [item.label for item in submodule("blender.job_recovery").result_actions(view)]
        self.assertIn("This SPZ declares extensions; check its axes", rows)
        # A history change (undo, redo or file load) retires the summary and its notices.
        self.runtime.state.model_jobs.session.invalidate_all()
        self.runtime.state.model_jobs.poll()
        self.assertEqual(view.meta["import_notices"], ())
        self.assertIsNone(self.tools.job_status({"job_id": request_id})["model_import"])

    def test_ply_is_read_on_a_worker_and_imports_as_a_mesh_or_points(self):
        exports = self.package_exports()
        rows = [(float(i), 0.0, 0.0, 1.0, 0.0, -1.0, 2.0, -3.0, -3.0, -3.0) for i in range(5)]
        request_id = self.recovered_package(
            {
                "result-mesh": ("model/ply", exports["ply"].read_bytes(), {}),
                "result-points": ("application/x-ply", splat_ply_bytes(rows), {}),
            }
        )
        status = self.tools.job_status({"job_id": request_id})
        self.assertEqual({unit["kind"] for unit in status["import_units"]}, {"ply"})
        before = len(self.calls), len(self.paid), len(self.downloads)
        approval = self.prepare_package(request_id, "result-mesh")
        self.assertEqual(approval["splat_options"], {"max_points": 1000000, "axes": "OPENCV"})
        status = self.finish_application(approval)
        self.assertEqual(status["status"], "applied", status)
        self.assertEqual(
            (status["model_import"]["format"], status["model_import"]["splat"]), ("ply", None)
        )
        (mesh,) = status["objects"]
        self.assertEqual(bpy.data.objects[mesh].type, "MESH")
        self.assertFalse(bpy.data.objects[mesh].modifiers)
        status = self.finish_application(self.prepare_package(request_id, "result-points"))
        self.assertEqual(status["local_applications"][-1]["state"], "applied")
        self.assertEqual(status["model_import"]["splat"]["points_total"], 5)
        points = next(name for name in status["objects"] if name != mesh)
        self.assertEqual(len(bpy.data.objects[points].data.vertices), 5)
        self.assertEqual((len(self.calls), len(self.paid), len(self.downloads)), before)

    def test_undecodable_splats_stop_before_a_claim(self):
        request_id = self.splat_job(
            {"result-spz": ("model/spz", b"NGSP" + bytes(60), {"type": "img2splat"})}
        )
        record, objects = self.store.get(request_id), set(bpy.data.objects)
        status = self.finish_application(self.prepare_package(request_id, "result-spz"))
        self.assertEqual(status["status"], "ready", status)
        self.assertEqual(
            status["error"],
            "Nothing was imported: SPZ v4 (ZSTD) cannot be decoded in this release; "
            "the saved file is kept",
        )
        self.assertEqual((status["local_applications"], status["model_import"]), ([], None))
        self.assertEqual((self.store.get(request_id), set(bpy.data.objects)), (record, objects))

    def test_splats_changed_after_review_stop_before_a_claim(self):
        request_id = self.splat_job()
        approval = self.prepare_package(request_id, "result-spz")
        record, objects = self.store.get(request_id), set(bpy.data.objects)
        path = self.saved_file(request_id, "result-spz")
        path.write_bytes(path.read_bytes() + b"changed after review")
        status = self.finish_application(approval)
        self.assertEqual(status["status"], "ready", status)
        self.assertTrue(status["error"].startswith("Nothing was imported:"), status["error"])
        self.assertEqual((status["local_applications"], status["model_import"]), ([], None))
        self.assertEqual((self.store.get(request_id), set(bpy.data.objects)), (record, objects))

    def test_busy_local_slot_rejects_splat_import_without_changes(self):
        request_id = self.splat_job()
        owner = self.runtime.state.model_jobs
        approval = self.prepare_package(request_id, "result-spz")
        record = self.store.get(request_id)
        workers = submodule("core.jobs.workers")
        busy = workers.WorkerError("Wait for the current local media operation to finish")
        with patch.object(owner.session, "prepare_model_import", side_effect=busy):
            with self.assertRaisesRegex(
                self.request_error, "current local media operation to finish; review the import"
            ):
                self.tools.apply_result_application(self.import_args(approval))
        self.assertEqual(self.store.get(request_id), record)
        self.assertNotIn(request_id, owner._commands)

    def hold_local_slot(self):
        """Occupy the workers' single local-operation slot, like a local render."""
        workers = self.runtime.state.model_jobs.session._workers
        task = workers._enqueue_local(lambda *, cancel: cancel.wait(30))

        def release():
            workers.cancel_local(task)
            task.result(5)

        self.addCleanup(release)
        return release

    def test_busy_local_slot_keeps_mesh_ply_imports_and_stops_splat_ply_before_a_claim(self):
        exports = self.package_exports()
        rows = [(float(i), 0.0, 0.0, 1.0, 0.0, -1.0, 2.0, -3.0, -3.0, -3.0) for i in range(5)]
        request_id = self.recovered_package(
            {
                "result-mesh": ("model/ply", exports["ply"].read_bytes(), {}),
                "result-points": ("application/x-ply", splat_ply_bytes(rows), {}),
            }
        )
        before = len(self.calls), len(self.paid), len(self.downloads)
        release = self.hold_local_slot()
        # Only a splat decode needs the slot: a mesh PLY still imports.
        status = self.finish_application(self.prepare_package(request_id, "result-mesh"))
        self.assertEqual(status["status"], "applied", status)
        self.assertIsNone(status["model_import"]["splat"])
        (mesh,) = status["objects"]
        self.assertEqual(bpy.data.objects[mesh].type, "MESH")
        record, objects = self.store.get(request_id), set(bpy.data.objects)
        claims = status["local_applications"]
        status = self.finish_application(self.prepare_package(request_id, "result-points"))
        self.assertEqual(
            status["error"],
            "Nothing was imported: This PLY holds Gaussian splat data; wait for the current "
            "local media operation to finish, then review the import again",
        )
        self.assertEqual(status["local_applications"], claims)
        self.assertEqual((self.store.get(request_id), set(bpy.data.objects)), (record, objects))
        release()
        status = self.finish_application(self.prepare_package(request_id, "result-points"))
        self.assertEqual(status["local_applications"][-1]["state"], "applied")
        self.assertEqual(status["model_import"]["splat"]["points_total"], 5)
        self.assertEqual((len(self.calls), len(self.paid), len(self.downloads)), before)

    def test_native_splat_import_reports_why_it_did_not_start(self):
        request_id = self.splat_job()
        args = self.recovery_args(request_id, "import_model")
        recovery = submodule("blender.job_recovery")
        operator = recovery.SCENARIO_OT_import_saved_model
        fake = SimpleNamespace(
            context_id=args["context_id"],
            request_id=request_id,
            expected_revision=args["expected_revision"],
            asset_id="result-spz",
            layout=MagicMock(),
            report=MagicMock(),
            splat_points="1000000",
            splat_axes="OPENGL",
        )
        fake._sync_options = lambda: operator._sync_options(fake)
        fake.cancel = lambda context: operator.cancel(fake, context)
        wm = MagicMock()
        wm.invoke_props_dialog.return_value = {"RUNNING_MODAL"}
        context = SimpleNamespace(scene=bpy.context.scene, window_manager=wm)
        self.assertEqual(operator.invoke(fake, context, None), {"RUNNING_MODAL"})
        owner = self.runtime.state.model_jobs
        record, objects = self.store.get(request_id), set(bpy.data.objects)
        self.hold_local_slot()
        self.assertEqual(operator.execute(fake, context), {"CANCELLED"})
        fake.report.assert_called_once_with(
            {"ERROR"},
            "Model import was not started: Wait for the current local media operation "
            "to finish; review the import again",
        )
        self.assertNotIn(fake.application_id, owner._application_approvals)
        self.assertNotIn(request_id, owner._commands)
        self.assertEqual((self.store.get(request_id), set(bpy.data.objects)), (record, objects))

    def test_splat_receipt_retry_never_rebuilds_points(self):
        request_id = self.splat_job()
        approval = self.prepare_package(request_id, "result-spz")
        deferred = self.tools.apply_result_application(self.import_args(approval))
        result = deferred.run()
        store = self.runtime.state.model_jobs.store
        original = store.transition

        def fail_receipt(*args, **kwargs):
            if kwargs.get("state") == self.storemod.JobState.APPLIED:
                raise OSError("synthetic receipt failure")
            return original(*args, **kwargs)

        with patch.object(store, "transition", side_effect=fail_receipt):
            status = deferred.finish(result)
        self.assertEqual(status["status"], "applying", status)
        self.assertIn("retry_receipt", status["actions"])
        before = set(bpy.data.objects)
        with patch.object(
            submodule("blender.job_session"),
            "import_splat",
            side_effect=AssertionError("Repeated splat build"),
        ):
            status = self.tools.recover_local_job(self.recovery_args(request_id, "retry_receipt"))
        self.assertEqual(status["status"], "applied", status)
        self.assertEqual(set(bpy.data.objects), before)

    def test_splat_import_is_one_native_undo_step(self):
        # The saved splat import records the same checkpoints as a model import.
        request_id = self.splat_job()
        module = submodule("blender.model_application")
        history = self.model_history()
        scene_name = bpy.context.scene.name

        def scene():
            # History replaces RNA wrappers; resolve the scene again by name.
            restored = bpy.data.scenes[scene_name]
            bpy.context.window.scene = restored
            return restored

        self.assertEqual(bpy.ops.ed.undo_push(message="Fixture prior state"), {"FINISHED"})
        scene()["unrecorded_user_edit"] = "kept"
        before = {obj.name for obj in bpy.data.objects}
        groups = {group.name for group in bpy.data.node_groups}
        approval = self.prepare_package(request_id, "result-spz")
        pushes = []
        push = module._undo_push

        def record_push(message):
            pushes.append(message)
            push(message)

        with history, patch.object(module, "_undo_push", side_effect=record_push):
            status = self.finish_application(approval)
        self.assertEqual(status["status"], "applied", status)
        self.assertEqual(pushes, ["Before Scenario model import", "Scenario model import"])
        after = {obj.name for obj in bpy.data.objects}
        # The new group's root empty and the point-cloud object.
        self.assertEqual(len(after - before), 2)
        record = self.store.get(request_id)
        calls = len(self.calls), len(self.paid), len(self.downloads)

        self.assertEqual(bpy.ops.ed.undo(), {"FINISHED"})
        self.assertEqual({obj.name for obj in bpy.data.objects}, before)
        self.assertEqual({group.name for group in bpy.data.node_groups}, groups)
        self.assertEqual(scene().get("unrecorded_user_edit"), "kept")
        self.assertEqual(self.store.get(request_id), record)

        self.assertEqual(bpy.ops.ed.redo(), {"FINISHED"})
        self.assertEqual({obj.name for obj in bpy.data.objects}, after)
        (name,) = status["objects"]
        self.assertEqual(len(bpy.data.objects[name].data.vertices), 12)
        self.assertIsNotNone(bpy.data.objects[name].modifiers[0].node_group)
        self.assertEqual(self.store.get(request_id), record)
        self.assertEqual((len(self.calls), len(self.paid), len(self.downloads)), calls)

    def test_splat_failed_undo_preparation_builds_nothing_and_allows_review(self):
        request_id = self.splat_job()
        module = submodule("blender.model_application")
        before, calls = set(bpy.data.objects), (len(self.calls), len(self.paid))
        with (
            patch.object(module, "_undo_enabled", return_value=True),
            patch.object(
                module, "_undo_push", side_effect=RuntimeError("fixture unavailable history")
            ),
        ):
            status = self.finish_application(self.prepare_package(request_id, "result-spz"))
        self.assertEqual(status["status"], "apply_failed", status)
        self.assertEqual(set(bpy.data.objects), before)
        self.assertIn("import_model", status["actions"])
        self.assertEqual((len(self.calls), len(self.paid)), calls)

    def test_native_splat_review_revises_options_under_a_new_handle(self):
        request_id = self.splat_job()
        args = self.recovery_args(request_id, "import_model")
        recovery = submodule("blender.job_recovery")
        operator = recovery.SCENARIO_OT_import_saved_model
        fake = SimpleNamespace(
            context_id=args["context_id"],
            request_id=request_id,
            expected_revision=args["expected_revision"],
            asset_id="result-spz",
            layout=MagicMock(),
            report=MagicMock(),
            splat_points="1000000",
            splat_axes="OPENGL",
        )
        fake._sync_options = lambda: operator._sync_options(fake)
        fake.cancel = lambda context: operator.cancel(fake, context)
        wm = MagicMock()
        wm.invoke_props_dialog.return_value = {"RUNNING_MODAL"}
        context = SimpleNamespace(scene=bpy.context.scene, window_manager=wm)
        self.assertEqual(operator.invoke(fake, context, None), {"RUNNING_MODAL"})
        owner = self.runtime.state.model_jobs
        original = owner._application_approvals[fake.application_id]
        self.assertTrue(fake.is_splat)
        self.assertEqual((fake.splat_points, fake.splat_axes), ("1000000", "OPENGL"))
        snapshot = dict(vars(fake))
        operator.draw(fake, context)
        self.assertEqual(vars(fake), snapshot)  # Drawing only displays prepared values.
        labels = [call.kwargs.get("text") for call in fake.layout.label.call_args_list]
        self.assertIn("Selected: SPZ (alternate result)", labels)
        for line in recovery.SPLAT_REVIEW:
            self.assertIn(line, labels)
        self.assertLessEqual(max(len(label) for label in labels), 66)
        self.assertEqual(
            [call.args[1] for call in fake.layout.prop.call_args_list],
            ["splat_points", "splat_axes"],
        )
        first = fake.application_id
        self.assertTrue(operator.check(fake, context))
        self.assertEqual(fake.application_id, first)  # Unchanged options keep the handle.
        fake.splat_points, fake.splat_axes = "250000", "OPENCV"
        self.assertTrue(operator.check(fake, context))
        self.assertNotEqual(fake.application_id, first)
        self.assertNotIn(first, owner._application_approvals)
        revised = owner._application_approvals[fake.application_id]
        self.assertEqual((revised.max_points, revised.axes), (250000, "OPENCV"))
        self.assertEqual(
            (revised.destination, revised.cursor, revised.unit),
            (original.destination, original.cursor, original.unit),
        )
        with self.assertRaises(self.request_error):
            self.runtime.apply_saved_result(args["context_id"], first)
        self.assertEqual(operator.execute(fake, context), {"FINISHED"})
        self.deliver_results()
        status = self.tools.job_status({"job_id": request_id})
        self.assertEqual(status["status"], "applied", status)
        self.assertEqual(status["model_import"]["splat"]["axes"], "OPENCV")
        operator.cancel(fake, context)
        self.assertEqual(len(self.paid), 1)

    def image_bytes(self, width, height, *, jpeg=False):
        """A Blender-written PNG or JPEG of the given size."""
        image = bpy.data.images.new("Synthetic panorama", width=width, height=height)
        try:
            image.pixels[:] = [0.25, 0.5, 0.75, 1.0] * (width * height)
            image.file_format = "JPEG" if jpeg else "PNG"
            path = self.runtime.paths().state_dir / ("panorama.jpg" if jpeg else "panorama.png")
            image.filepath_raw = str(path)
            image.save()
            return path.read_bytes()
        finally:
            bpy.data.images.remove(image)

    def recovered_panorama(self, *, jpeg=False, media_type=None, data=None, width=8, height=4):
        before_worlds = set(bpy.data.worlds)

        def cleanup():
            for world in set(bpy.data.worlds) - before_worlds:
                bpy.data.worlds.remove(world, do_unlink=True)

        self.addCleanup(cleanup)
        if data is None:
            data = self.image_bytes(width, height, jpeg=jpeg)
        self.result_bytes = data
        self.result_media_type = media_type or ("image/jpeg" if jpeg else "image/png")
        self.remote_status = "success"
        with patch.object(self, "result_fixture", return_value=None):
            return self.recovered_images()

    def prepare_world(self, request_id, *, restore=False):
        args = self.recovery_args(request_id, "restore_world" if restore else "apply_world")
        del args["action"]
        args["purpose"] = "restore_world" if restore else "world"
        if not restore:
            args["asset_id"] = "result-image"
        return self.tools.prepare_result_application(args)

    def test_world_application_and_restore_share_approval_without_new_requests(self):
        request_id = self.recovered_panorama()
        scene, previous = bpy.context.scene, bpy.context.scene.world
        before = len(self.calls), len(self.paid)
        approval = self.prepare_world(request_id)
        self.assertEqual(approval["purpose"], "world")
        self.assertEqual(scene.world, previous)
        deferred = self.tools.apply_result_application(self.import_args(approval))
        status = deferred.finish(deferred.run())
        self.assertEqual(status["status"], "applied", status)
        self.assertNotEqual(scene.world, previous)
        self.assertIn("restore_world", status["actions"])
        restore = self.prepare_world(request_id, restore=True)
        status = self.tools.apply_result_application(self.import_args(restore))
        self.assertEqual(scene.world, previous)
        self.assertEqual(status["status"], "applied")
        self.assertNotIn("restore_world", status["actions"])
        self.assertEqual((len(self.calls), len(self.paid)), before)
        with self.assertRaises(self.request_error):
            self.tools.apply_result_application(self.import_args(restore))

    def test_world_changed_during_verification_keeps_saved_panorama_unapplied(self):
        request_id = self.recovered_panorama()
        approval = self.prepare_world(request_id)
        deferred = self.tools.apply_result_application(self.import_args(approval))
        result = deferred.run()
        changed = bpy.data.worlds.new("Changed destination")
        bpy.context.scene.world = changed
        status = deferred.finish(result)
        self.assertEqual(status["status"], "ready", status)
        self.assertTrue(status["error"])
        self.assertEqual(bpy.context.scene.world, changed)

    def assert_world_reuse_restores_each_scene(self, *, lose_receipt=False):
        request_id = self.recovered_panorama()
        first, previous = bpy.context.scene, bpy.context.scene.world
        second = bpy.data.scenes.new("Second panorama destination")
        before = len(self.calls), len(self.paid), len(self.downloads)
        try:
            self.finish_application(self.prepare_world(request_id))
            first_applied = first.world
            bpy.context.window.scene = second
            deferred = self.tools.apply_result_application(
                self.import_args(self.prepare_world(request_id))
            )
            result = deferred.run()
            if lose_receipt:
                owner = self.runtime.state.model_jobs
                with patch.object(
                    owner.store,
                    "finish_local_application",
                    side_effect=OSError("synthetic World receipt failure"),
                ):
                    status = deferred.finish(result)
                self.assertEqual(status["actions"], ("retry_receipt",))
                bpy.context.window.scene = first
                with patch.object(
                    submodule("blender.job_session"),
                    "apply_world",
                    side_effect=AssertionError("Repeated World assignment"),
                ):
                    self.recover(request_id, "retry_receipt")
            else:
                deferred.finish(result)
            second_applied = second.world
            saved = self.store.get(request_id)
            self.assertEqual(saved.local_applications[0].state.value, "applied")
            self.assertNotEqual(first_applied, second_applied)
            second.name = "Renamed panorama destination"
            bpy.context.window.scene = first
            approval = self.prepare_world(request_id, restore=True)
            status = self.tools.apply_result_application(self.import_args(approval))
            self.assertEqual(first.world, previous)
            self.assertEqual(second.world, second_applied)
            self.assertIn("restore_world", status["actions"])
            with self.assertRaises(self.request_error):
                self.tools.apply_result_application(self.import_args(approval))
            bpy.context.window.scene = second
            status = self.tools.apply_result_application(
                self.import_args(self.prepare_world(request_id, restore=True))
            )
            self.assertIsNone(second.world)
            self.assertNotIn("restore_world", status["actions"])
            self.assertEqual(self.store.get(request_id), saved)
            self.assertEqual((len(self.calls), len(self.paid), len(self.downloads)), before)
        finally:
            bpy.context.window.scene = first
            bpy.data.scenes.remove(second)

    def test_reused_panorama_keeps_independent_restore_handles_after_scene_rename(self):
        self.assert_world_reuse_restores_each_scene()

    def test_reused_panorama_receipt_retry_keeps_both_scene_restore_handles(self):
        self.assert_world_reuse_restores_each_scene(lose_receipt=True)

    def test_world_restore_rejects_recreated_scene_without_losing_other_destination(self):
        request_id = self.recovered_panorama()
        first, previous = bpy.context.scene, bpy.context.scene.world
        second = bpy.data.scenes.new("Temporary panorama destination")
        try:
            self.finish_application(self.prepare_world(request_id))
            bpy.context.window.scene = second
            self.finish_application(self.prepare_world(request_id))
            name = second.name
            bpy.context.window.scene = first
            bpy.data.scenes.remove(second)
            self.runtime.state.job_session.prune_missing_scenes()
            second = bpy.data.scenes.new(name)
            bpy.context.window.scene = second
            with self.assertRaises(self.request_error):
                self.prepare_world(request_id, restore=True)
            self.assertIsNone(second.world)
            bpy.context.window.scene = first
            self.tools.apply_result_application(
                self.import_args(self.prepare_world(request_id, restore=True))
            )
            self.assertEqual(first.world, previous)
            owner = self.runtime.state.model_jobs
            self.assertNotIn("restore_world", owner.status(request_id)["actions"])
            owner.poll()
            self.assertNotIn(request_id, owner._worlds)
        finally:
            bpy.context.window.scene = first
            bpy.data.scenes.remove(second)

    def test_world_restore_survives_render_thread_revision_reset(self):
        request_id = self.recovered_panorama()
        scene, previous = bpy.context.scene, bpy.context.scene.world
        self.finish_application(self.prepare_world(request_id))
        before = len(self.calls), len(self.paid), len(self.downloads)
        callback = submodule("blender.job_session")._scene_changed
        with ThreadPoolExecutor(max_workers=1) as pool:
            pool.submit(callback, None).result(5)
        self.tools.apply_result_application(
            self.import_args(self.prepare_world(request_id, restore=True))
        )
        self.assertEqual(scene.world, previous)
        self.assertEqual((len(self.calls), len(self.paid), len(self.downloads)), before)

    def test_history_invalidation_retires_world_restore_without_renewing_authority(self):
        request_id = self.recovered_panorama()
        self.finish_application(self.prepare_world(request_id))
        approval = self.prepare_world(request_id, restore=True)
        world = bpy.context.scene.world
        owner = self.runtime.state.model_jobs
        before = self.store.get(request_id), len(self.calls), len(self.paid), len(self.downloads)
        submodule("blender.job_session")._history_pre(None)
        self.assertNotIn("restore_world", owner.status(request_id)["actions"])
        with self.assertRaises(self.request_error):
            self.tools.apply_result_application(self.import_args(approval))
        with self.assertRaises(self.request_error):
            self.prepare_world(request_id, restore=True)
        owner.poll()
        self.assertNotIn(request_id, owner._worlds)
        self.assertEqual(bpy.context.scene.world, world)
        self.assertEqual(
            (self.store.get(request_id), len(self.calls), len(self.paid), len(self.downloads)),
            before,
        )

    def test_world_restore_preserves_edited_world_data(self):
        request_id = self.recovered_panorama()
        deferred = self.tools.apply_result_application(
            self.import_args(self.prepare_world(request_id))
        )
        deferred.finish(deferred.run())
        world = bpy.context.scene.world
        world.node_tree.nodes.get("Background").inputs["Strength"].default_value = 2
        approval = self.prepare_world(request_id, restore=True)
        with self.assertRaises(submodule("blender.world_application").WorldApplicationError):
            self.tools.apply_result_application(self.import_args(approval))
        self.assertEqual(bpy.context.scene.world, world)
        self.assertEqual(
            world.node_tree.nodes.get("Background").inputs["Strength"].default_value, 2
        )

    def test_saved_jpeg_panorama_states_format_applies_and_restores(self):
        request_id = self.recovered_panorama(jpeg=True)
        owner = self.runtime.state.model_jobs
        actions = owner.status(request_id)["actions"]
        self.assertIn("apply_world", actions)
        self.assertNotIn("import_images", actions)
        scene, previous = bpy.context.scene, bpy.context.scene.world
        before = len(self.calls), len(self.paid)
        approval = self.prepare_world(request_id)
        self.assertEqual(approval["format"], "JPEG (LDR)")
        self.assertIn("JPEG", approval["note"])
        self.assertEqual(scene.world, previous)
        deferred = self.tools.apply_result_application(self.import_args(approval))
        status = deferred.finish(deferred.run())
        self.assertEqual(status["status"], "applied", status)
        image = next(n for n in scene.world.node_tree.nodes if n.type == "TEX_ENVIRONMENT").image
        self.assertEqual((image.file_format, image.is_float), ("JPEG", False))
        restore = self.prepare_world(request_id, restore=True)
        self.assertIsNone(restore["format"])
        self.tools.apply_result_application(self.import_args(restore))
        self.assertEqual(scene.world, previous)
        self.assertEqual((len(self.calls), len(self.paid)), before)

    def test_aces_labelled_saved_exr_applies_with_aces2065_1(self):
        request_id = self.recovered_panorama(
            media_type="image/aces", data=scanline_exr(8, 4, ACES_AP0)
        )
        self.assertIn("apply_world", self.runtime.state.model_jobs.status(request_id)["actions"])
        approval = self.prepare_world(request_id)
        self.assertTrue(approval["format"].startswith("ACES-labelled OpenEXR"))
        deferred = self.tools.apply_result_application(self.import_args(approval))
        status = deferred.finish(deferred.run())
        self.assertEqual(status["status"], "applied", status)
        world = bpy.context.scene.world
        image = next(n for n in world.node_tree.nodes if n.type == "TEX_ENVIRONMENT").image
        self.assertTrue(image.is_float)
        self.assertEqual(image.colorspace_settings.name, "ACES2065-1")
        self.assertEqual(len(self.paid), 1)

    def assert_local_world_failure_keeps_retry_state(self, request_id):
        previous = bpy.context.scene.world
        before = len(self.calls), len(self.paid)
        deferred = self.tools.apply_result_application(
            self.import_args(self.prepare_world(request_id))
        )
        status = deferred.finish(deferred.run())
        self.assertEqual(status["status"], "apply_failed", status)
        self.assertIn("apply_world", status["actions"])
        self.assertEqual(bpy.context.scene.world, previous)
        self.assertEqual((len(self.calls), len(self.paid)), before)

    def world_buttons(self, request_id):
        """World buttons as drawn: from the projected offer, without a store read or a size read."""
        owner = self.runtime.state.model_jobs
        view = owner.views[request_id]
        with (
            patch.object(owner.store, "get", side_effect=AssertionError("store read in draw")),
            patch.object(owner.session, "world_sizes", side_effect=AssertionError("read in draw")),
        ):
            drawn = self.drawn_controls(view)
        return [text for idname, text, _ in drawn if idname == "scenario.apply_saved_world"]

    def assert_world_offer(self, request_id, size, offered):
        """Native buttons and MCP job_status follow the size the saved header declares."""
        owner = self.runtime.state.model_jobs
        self.assertEqual(owner._world_sizes[(request_id, "result-image")][1], size)
        status = self.tools.job_status({"job_id": request_id})
        self.assertEqual("apply_world" in status["actions"], offered)
        expected = ["Set panorama as World (1)"] if offered else []
        self.assertEqual(self.world_buttons(request_id), expected)
        before = self.store.get(request_id), len(self.calls), len(self.paid)
        if offered:
            self.assertEqual(self.prepare_world(request_id)["purpose"], "world")
        else:
            with self.assertRaisesRegex(self.request_error, "not a 2:1 panorama"):
                self.prepare_world(request_id)
            self.assertFalse(owner._application_approvals)
        self.assertEqual((self.store.get(request_id), len(self.calls), len(self.paid)), before)

    def test_saved_2_to_1_png_is_offered_as_world(self):
        request_id = self.recovered_panorama(width=8, height=4)
        self.assert_world_offer(request_id, (8, 4), True)

    def test_saved_2_to_1_jpeg_is_offered_as_world(self):
        request_id = self.recovered_panorama(jpeg=True, width=16, height=8)
        self.assert_world_offer(request_id, (16, 8), True)

    def test_saved_square_jpeg_is_not_offered_as_world(self):
        request_id = self.recovered_panorama(jpeg=True, width=4, height=4)
        self.assert_world_offer(request_id, (4, 4), False)

    def test_saved_16_by_9_png_is_not_offered_as_world(self):
        request_id = self.recovered_panorama(width=16, height=9)
        self.assert_world_offer(request_id, (16, 9), False)

    def test_world_sizes_follow_the_shown_jobs_without_reading_again(self):
        # Sizes stay in memory only for jobs in the views: a poll forgets the
        # others, while a shown job keeps its size and is not read again.
        request_id = self.recovered_panorama(width=8, height=4)
        owner = self.runtime.state.model_jobs
        shown = owner._world_sizes[(request_id, "result-image")]
        self.assertEqual(shown[1], (8, 4))
        owner._world_sizes[("hidden-request", "result-image")] = ("a" * 64, (4, 4))
        reads = self.enterContext(patch.object(owner.session, "world_sizes"))
        for _ in range(3):
            owner.poll()
        self.assertEqual(owner._world_sizes, {(request_id, "result-image"): shown})
        reads.assert_not_called()
        self.assertIsNone(owner._world_read)

    def test_world_size_reads_take_one_preview_batch_and_continue_later(self):
        # One read holds the preview lane for at most a preview batch; the next
        # poll queues the rest instead of dropping them.
        self.result_assets = {f"result-{index}": {} for index in range(5)}
        request_id = self.recovered_panorama(width=8, height=4)
        owner = self.runtime.state.model_jobs
        self.enterContext(patch.object(submodule("blender.model_jobs"), "BATCH_LIMIT", 2))
        owner._world_sizes.clear()
        batches = []
        for _ in range(10):
            owner.poll()
            if owner._world_read is None:
                break
            task, targets = owner._world_read
            batches.append([asset_id for _, asset_id, _ in targets])
            task.result(5)
        self.assertEqual(
            batches, [["result-0", "result-1"], ["result-2", "result-3"], ["result-4"]]
        )
        self.assertEqual(
            {key: value[1] for key, value in owner._world_sizes.items()},
            {(request_id, f"result-{index}"): (8, 4) for index in range(5)},
        )
        self.assertEqual(len(owner.views[request_id].meta["world_assets"]), 5)

    def test_unread_world_size_keeps_the_offer_and_application_refuses_the_image(self):
        # Until this session reads the header, a 1:1 JPEG stays offered; the
        # confirmation-time preflight of the actual bytes remains the authority.
        request_id = self.recovered_panorama(jpeg=True, width=4, height=4)
        self.hold_world_sizes()
        self.assertEqual(self.world_buttons(request_id), ["Set panorama as World (1)"])
        self.assert_local_world_failure_keeps_retry_state(request_id)
        self.assertNotIn((request_id, "result-image"), self.runtime.state.model_jobs._world_sizes)

    def test_header_without_a_readable_size_keeps_the_offer_for_application(self):
        # Metadata segments push a 1:1 JPEG's frame header past the bytes the offer reads.
        limit = submodule("core.jobs.results").WORLD_HEADER_BYTES
        filler = b"\xff\xef\xff\xff" + b"\x00" * 0xFFFD
        data = self.image_bytes(4, 4, jpeg=True)
        padded = data[:2] + filler * (limit // len(filler) + 1) + data[2:]
        request_id = self.recovered_panorama(media_type="image/jpeg", data=padded)
        owner = self.runtime.state.model_jobs
        self.assertIsNone(owner._world_sizes[(request_id, "result-image")][1])
        self.assertIn("apply_world", self.tools.job_status({"job_id": request_id})["actions"])
        self.assertEqual(self.world_buttons(request_id), ["Set panorama as World (1)"])
        self.assert_local_world_failure_keeps_retry_state(request_id)

    def test_mislabelled_saved_panorama_fails_locally_with_retry_state(self):
        # PNG bytes saved as image/jpeg must not be described or applied as JPEG.
        self.assert_local_world_failure_keeps_retry_state(
            self.recovered_panorama(media_type="image/jpeg")
        )

    def test_native_world_dialog_states_selected_format_and_cancel_discards(self):
        request_id = self.recovered_panorama(jpeg=True)
        args = self.recovery_args(request_id, "apply_world")
        operator = submodule("blender.job_recovery").SCENARIO_OT_apply_saved_world
        fake = SimpleNamespace(
            context_id=args["context_id"],
            request_id=request_id,
            expected_revision=args["expected_revision"],
            asset_id="result-image",
            purpose="world",
            layout=MagicMock(),
            report=MagicMock(),
        )
        wm = MagicMock()
        wm.invoke_props_dialog.return_value = {"RUNNING_MODAL"}
        context = SimpleNamespace(scene=bpy.context.scene, window_manager=wm)
        previous = bpy.context.scene.world
        self.assertEqual(operator.invoke(fake, context, None), {"RUNNING_MODAL"})
        owner = self.runtime.state.model_jobs
        self.assertIn(fake.application_id, owner._application_approvals)
        snapshot = dict(vars(fake))
        operator.draw(fake, context)
        self.assertEqual(vars(fake), snapshot)  # Drawing only displays prepared text.
        labels = [call.kwargs.get("text") for call in fake.layout.label.call_args_list]
        self.assertIn("Selected: JPEG (LDR)", labels)
        self.assertIn("Use this 2:1 image as an equirectangular environment.", labels)
        self.assertIn("Rendered viewport shading shows the new World.", labels)
        # The 520 px dialog was verified on the desktop with 59-character lines.
        self.assertLessEqual(max(len(label) for label in labels), 59)
        operator.cancel(fake, context)
        self.assertNotIn(fake.application_id, owner._application_approvals)
        self.assertEqual(bpy.context.scene.world, previous)
        self.assertEqual(len(self.paid), 1)

    def test_nonpanoramic_saved_image_is_refused_before_review_without_replacing_world(self):
        request_id = self.recovered_images()  # a 3 x 5 PNG
        owner = self.runtime.state.model_jobs
        previous = bpy.context.scene.world
        before = self.store.get(request_id), len(self.calls), len(self.paid)
        self.assertEqual(self.world_buttons(request_id), [])
        with self.assertRaisesRegex(self.request_error, "not a 2:1 panorama"):
            self.prepare_world(request_id)
        # The native operator refuses the same asset before its confirmation opens.
        args = self.recovery_args(request_id, "apply_world")
        operator = submodule("blender.job_recovery").SCENARIO_OT_apply_saved_world
        fake = SimpleNamespace(
            context_id=args["context_id"],
            request_id=request_id,
            expected_revision=args["expected_revision"],
            asset_id="result-image",
            purpose="world",
            layout=MagicMock(),
            report=MagicMock(),
        )
        wm = MagicMock()
        context = SimpleNamespace(scene=bpy.context.scene, window_manager=wm)
        self.assertEqual(operator.invoke(fake, context, None), {"CANCELLED"})
        wm.invoke_props_dialog.assert_not_called()
        self.assertFalse(owner._application_approvals)
        self.assertEqual(bpy.context.scene.world, previous)
        self.assertEqual((self.store.get(request_id), len(self.calls), len(self.paid)), before)

    def test_native_world_operator_uses_prepared_mcp_approval_for_apply_and_restore(self):
        request_id = self.recovered_panorama()
        previous = bpy.context.scene.world
        for restore in (False, True):
            approval = self.prepare_world(request_id, restore=restore)
            args = self.import_args(approval)
            args.update(
                request_id=request_id,
                expected_revision=approval["revision"],
                asset_id=approval["asset_id"],
                purpose=approval["purpose"],
            )
            self.assertEqual(bpy.ops.scenario.apply_saved_world(**args), {"FINISHED"})
            self.deliver_results()
            self.assertEqual(bpy.context.scene.world == previous, restore)
        self.assertEqual(len(self.paid), 1)

    def test_world_receipt_retry_preserves_one_assignment(self):
        request_id = self.recovered_panorama()
        deferred = self.tools.apply_result_application(
            self.import_args(self.prepare_world(request_id))
        )
        result = deferred.run()
        owner = self.runtime.state.model_jobs
        transition = owner.store.transition

        def fail_receipt(*args, **kwargs):
            if kwargs.get("state") == self.storemod.JobState.APPLIED:
                raise OSError("synthetic World receipt failure")
            return transition(*args, **kwargs)

        with patch.object(owner.store, "transition", side_effect=fail_receipt):
            status = deferred.finish(result)
        self.assertEqual(status["status"], "applying", status)
        world = bpy.context.scene.world
        with patch.object(
            submodule("blender.job_session"),
            "apply_world",
            side_effect=AssertionError("Repeated assignment"),
        ):
            status = self.tools.recover_local_job(self.recovery_args(request_id, "retry_receipt"))
        self.assertEqual(status["status"], "applied")
        self.assertEqual(bpy.context.scene.world, world)

    def recovered_material(self, metadata_types=None):
        before = set(bpy.data.materials)

        def cleanup():
            for material in set(bpy.data.materials) - before:
                bpy.data.materials.remove(material, do_unlink=True)

        self.addCleanup(cleanup)
        self.result_metadata = {"type": "texture-albedo"}
        if metadata_types is not None:
            self.result_assets = {
                f"result-map-{index}": {"type": kind} for index, kind in enumerate(metadata_types)
            }
        bpy.ops.mesh.primitive_cube_add()
        return self.recovered_images()

    def prepare_material(self, request_id, **options):
        args = self.recovery_args(request_id, "apply_material")
        del args["action"]
        args["purpose"] = "material"
        args.update(options)
        return self.tools.prepare_result_application(args)

    @staticmethod
    def plane_without_uvs(size=40.0):
        bpy.ops.mesh.primitive_plane_add(size=size, calc_uvs=False)
        plane = bpy.context.active_object
        bpy.context.view_layer.update()
        return plane

    @staticmethod
    def mapping_scale(material):
        (mapping,) = [node for node in material.node_tree.nodes if node.type == "MAPPING"]
        return tuple(round(value, 5) for value in mapping.inputs["Scale"].default_value)

    def test_material_actions_require_the_same_supported_texture_set_as_approval(self):
        request_id = self.recovered_material()
        owner = self.runtime.state.model_jobs
        record = self.store.get(request_id)
        albedo = record.results[0]
        before = len(self.calls), len(self.paid), len(self.downloads)
        for media_type in ("image/png", "image/exr", "image/x-exr", "image/jpeg", "image/webp"):
            with self.subTest(media_type=media_type):
                changed = replace(albedo, asset=replace(albedo.asset, media_type=media_type))
                proposed = replace(record, results=(changed,))
                self.assertEqual(
                    "apply_material" in owner.actions(proposed),
                    media_type in {"image/png", "image/jpeg", "image/exr", "image/x-exr"},
                )
        invalid_sets = (
            (replace(albedo, receipt=None),),
            (albedo, replace(albedo, asset=replace(albedo.asset, asset_id="second-albedo"))),
            (
                albedo,
                replace(
                    albedo,
                    asset=replace(
                        albedo.asset,
                        asset_id="normal",
                        texture_role="normal",
                        media_type="image/webp",
                    ),
                ),
            ),
        )
        for results in invalid_sets:
            with self.subTest(results=tuple(item.asset.asset_id for item in results)):
                self.assertNotIn("apply_material", owner.actions(replace(record, results=results)))
        self.assertEqual(self.store.get(request_id), record)
        self.assertEqual((len(self.calls), len(self.paid), len(self.downloads)), before)

    def test_saved_webp_texture_does_not_offer_an_unusable_material_action(self):
        self.result_media_type = "image/webp"
        request_id = self.recovered_material()
        owner = self.runtime.state.model_jobs
        before = self.store.get(request_id)
        self.assertNotIn("apply_material", owner.status(request_id)["actions"])
        with patch.object(owner.session, "verify_results") as verify:
            with self.assertRaises(self.request_error):
                self.prepare_material(request_id)
        verify.assert_not_called()
        self.assertEqual(self.store.get(request_id), before)
        self.assertFalse(owner._application_approvals)

    @staticmethod
    def drawn_controls(view):
        """(operator, text, properties) for each saved-job button draw_controls creates."""
        buttons = []

        def operator(idname, text="", icon="NONE"):
            properties = SimpleNamespace()
            buttons.append((idname, text, properties))
            return properties

        layout = SimpleNamespace(label=lambda **_: None, operator=operator)
        submodule("blender.job_recovery").draw_controls(layout, view)
        return buttons

    def prepare_saved_world(self, request_id, asset_id):
        args = self.recovery_args(request_id, "apply_world")
        del args["action"]
        args.update(purpose="world", asset_id=asset_id)
        return self.tools.prepare_result_application(args)

    def test_world_offers_only_unmapped_images_numbered_like_import_buttons(self):
        # The live Meshy package shape: GLB first, then PBR maps declared by role.
        self.result_assets = {
            "result-model": {"type": "txt23d"},
            "result-albedo": {"type": "3d-texture-albedo"},
            "result-panorama": {},
            "result-normal": {"type": "3d-texture-normal"},
        }
        self.result_mime_types = {"result-model": "model/gltf-binary"}
        request_id = self.recovered_panorama()
        owner = self.runtime.state.model_jobs
        view = owner.views[request_id]
        self.assertEqual(view.asset_ids, list(self.result_assets))
        actions = owner.status(request_id)["actions"]
        self.assertIn("import_model", actions)
        self.assertIn("apply_world", actions)
        buttons = {
            text: properties.asset_id
            for idname, text, properties in self.drawn_controls(view)
            if idname in {"scenario.import_saved_model", "scenario.apply_saved_world"}
        }
        # Both numbers name the result's position in the job, not among candidates.
        self.assertEqual(
            buttons,
            {
                "Import GLB model (1)": "result-model",
                "Set panorama as World (3)": "result-panorama",
            },
        )
        before = self.store.get(request_id), len(self.calls), len(self.paid)
        for texture in ("result-albedo", "result-normal"):
            with self.subTest(texture=texture), self.assertRaises(self.request_error):
                self.prepare_saved_world(request_id, texture)
        self.assertFalse(owner._application_approvals)
        approval = self.prepare_saved_world(request_id, "result-panorama")
        self.assertEqual(approval["purpose"], "world")
        self.assertEqual((self.store.get(request_id), len(self.calls), len(self.paid)), before)

    def test_texture_set_maps_offer_no_world_action(self):
        request_id = self.recovered_material(("texture-albedo", "texture-normal", "texture-ao"))
        owner = self.runtime.state.model_jobs
        before = self.store.get(request_id)
        status = owner.status(request_id)
        self.assertEqual([item["media_type"] for item in status["results"]], ["image/png"] * 3)
        self.assertIn("apply_material", status["actions"])
        self.assertNotIn("apply_world", status["actions"])
        texts = [text for _, text, _ in self.drawn_controls(owner.views[request_id])]
        self.assertIn("Apply saved material", texts)
        self.assertFalse([text for text in texts if "World" in text])
        with self.assertRaises(self.request_error):
            self.prepare_saved_world(request_id, "result-map-0")
        self.assertEqual(self.store.get(request_id), before)
        self.assertFalse(owner._application_approvals)

    def test_one_jpeg_base_texture_lands_as_a_material_not_an_image_import(self):
        # A seamless texture model's single JPEG: Apply saved material is its landing.
        self.result_bytes = self.image_bytes(4, 4, jpeg=True)
        self.result_media_type, self.remote_status = "image/jpeg", "success"
        with patch.object(self, "result_fixture", return_value=None):
            request_id = self.recovered_material(("inference-txt2img-texture",))
        owner = self.runtime.state.model_jobs
        status = owner.status(request_id)
        self.assertEqual([item["media_type"] for item in status["results"]], ["image/jpeg"])
        self.assertIn("apply_material", status["actions"])
        self.assertNotIn("import_images", status["actions"])
        self.assertNotIn("apply_world", status["actions"])
        before = len(self.calls), len(self.paid)
        approval = self.prepare_material(request_id)
        self.assertEqual(approval["roles"], ["base"])
        deferred = self.tools.apply_result_application(self.import_args(approval))
        status = deferred.finish(deferred.run())
        self.assertEqual(status["status"], "applied", status)
        self.assertEqual((len(self.calls), len(self.paid)), before)
        tree = bpy.context.active_object.active_material.node_tree
        (texture,) = [node for node in tree.nodes if node.type == "TEX_IMAGE"]
        self.assertEqual((texture.label, texture.image.file_format), ("Base", "JPEG"))

    def test_material_mcp_applies_to_captured_mesh_without_additional_requests(self):
        request_id = self.recovered_material()
        target = bpy.context.active_object
        bpy.ops.mesh.primitive_cube_add(location=(3, 0, 0))
        other = bpy.context.active_object
        bpy.context.view_layer.objects.active = target
        before = len(self.calls), len(self.paid)
        approval = self.prepare_material(request_id)
        self.assertEqual(approval["roles"], ["albedo"])
        deferred = self.tools.apply_result_application(self.import_args(approval))
        result = deferred.run()
        bpy.context.view_layer.objects.active = other
        status = deferred.finish(result)
        self.assertEqual(status["status"], "applied", status)
        self.assertEqual(status["materials"], [target.active_material.name])
        self.assertIsNone(other.active_material)
        self.assertEqual((len(self.calls), len(self.paid)), before)
        with self.assertRaises(self.request_error):
            self.tools.apply_result_application(self.import_args(approval))

    def test_material_slot_change_during_verification_keeps_ready_job(self):
        request_id = self.recovered_material()
        approval = self.prepare_material(request_id)
        deferred = self.tools.apply_result_application(self.import_args(approval))
        result = deferred.run()
        chosen = bpy.data.materials.new("Changed slot")
        bpy.context.active_object.data.materials.append(chosen)
        status = deferred.finish(result)
        self.assertEqual(status["status"], "ready", status)
        self.assertEqual(bpy.context.active_object.active_material, chosen)

    def test_complete_material_job_uses_albedo_and_preserves_saved_preview(self):
        request_id = self.recovered_material(
            (
                "inference-txt2img-texture",
                "texture-albedo",
                "texture-normal",
                "texture-smoothness",
                "texture-metallic",
                "texture-height",
                "texture-ao",
                "texture-edge",
            )
        )
        saved = self.store.get(request_id).results
        self.assertEqual(
            [item.asset.texture_role for item in saved],
            ["base", "albedo", "normal", "smoothness", "metallic", "height", "ao", "edge"],
        )
        before = len(self.calls), len(self.paid)
        approval = self.prepare_material(request_id)
        self.assertEqual(
            approval["roles"],
            ["albedo", "normal", "smoothness", "metallic", "height", "ao", "edge"],
        )
        deferred = self.tools.apply_result_application(self.import_args(approval))
        status = deferred.finish(deferred.run())
        self.assertEqual(status["status"], "applied", status)
        self.assertEqual(self.store.get(request_id).results, saved)
        self.assertEqual((len(self.calls), len(self.paid)), before)
        tree = bpy.context.active_object.active_material.node_tree
        bsdf = next(node for node in tree.nodes if node.type == "BSDF_PRINCIPLED")
        self.assertEqual(bsdf.inputs["Base Color"].links[0].from_node.label, "Albedo")
        self.assertEqual(len([node for node in tree.nodes if node.type == "TEX_IMAGE"]), 7)

    def test_material_failed_assignment_preserves_files_and_allows_local_review(self):
        request_id = self.recovered_material()
        target = bpy.context.active_object
        deferred = self.tools.apply_result_application(
            self.import_args(self.prepare_material(request_id))
        )
        result = deferred.run()
        module = submodule("blender.material_application")
        original = module._assign

        def fail(*args):
            original(*args)
            raise RuntimeError("synthetic assignment failure")

        with patch.object(module, "_assign", side_effect=fail):
            status = deferred.finish(result)
        self.assertEqual(status["status"], "apply_failed", status)
        self.assertIn("apply_material", status["actions"])
        self.assertIsNone(target.active_material)
        self.assertTrue(all(item.receipt for item in self.store.get(request_id).results))

    def test_material_receipt_retry_does_not_repeat_assignment(self):
        request_id = self.recovered_material()
        deferred = self.tools.apply_result_application(
            self.import_args(self.prepare_material(request_id))
        )
        result = deferred.run()
        owner = self.runtime.state.model_jobs
        transition = owner.store.transition

        def fail_receipt(*args, **kwargs):
            if kwargs.get("state") == self.storemod.JobState.APPLIED:
                raise OSError("synthetic material receipt failure")
            return transition(*args, **kwargs)

        with patch.object(owner.store, "transition", side_effect=fail_receipt):
            status = deferred.finish(result)
        self.assertEqual(status["status"], "applying", status)
        material = bpy.context.active_object.active_material
        with patch.object(
            submodule("blender.job_session"),
            "apply_material",
            side_effect=AssertionError("Repeated assignment"),
        ):
            status = self.tools.recover_local_job(self.recovery_args(request_id, "retry_receipt"))
        self.assertEqual(status["status"], "applied")
        self.assertEqual(bpy.context.active_object.active_material, material)
        self.assertEqual(status["materials"], [material.name])

    def test_material_shutdown_rejects_pending_receipt_retry(self):
        request_id = self.recovered_material()
        deferred = self.tools.apply_result_application(
            self.import_args(self.prepare_material(request_id))
        )
        result = deferred.run()
        owner = self.runtime.state.model_jobs
        transition = owner.store.transition

        def fail_receipt(*args, **kwargs):
            if kwargs.get("state") == self.storemod.JobState.APPLIED:
                raise OSError("synthetic material receipt failure")
            return transition(*args, **kwargs)

        with patch.object(owner.store, "transition", side_effect=fail_receipt):
            deferred.finish(result)
        pending = owner._receipts[request_id]
        before = owner.store.get(request_id), bpy.context.active_object.active_material
        owner.session.shutdown()
        with self.assertRaises(self.origin_error):
            owner.session.retry_material_receipt(pending)
        self.assertEqual(
            (owner.store.get(request_id), bpy.context.active_object.active_material), before
        )

    def test_native_material_operator_consumes_the_same_single_approval(self):
        request_id = self.recovered_material(("texture-albedo", "inference-txt2img-texture"))
        approval = self.prepare_material(request_id)
        self.assertEqual(approval["roles"], ["albedo"])
        args = self.import_args(approval)
        args.update(request_id=request_id, expected_revision=approval["revision"])
        self.assertEqual(bpy.ops.scenario.apply_saved_material(**args), {"FINISHED"})
        self.deliver_results()
        self.assertEqual(self.store.get(request_id).state, self.storemod.JobState.APPLIED)
        with self.assertRaisesRegex(RuntimeError, "Material assignment was not started"):
            bpy.ops.scenario.apply_saved_material(**args)

    def test_mcp_material_review_names_the_projection_and_applies_box_mapping(self):
        request_id = self.recovered_material()
        cube = bpy.context.active_object
        uv_approval = self.prepare_material(request_id)
        self.assertEqual((uv_approval["projection"], uv_approval["tile_size_m"]), ("UV", 2.0))
        plane = self.plane_without_uvs()
        before = len(self.calls), len(self.paid), len(self.downloads)
        approval = self.prepare_material(request_id)
        self.assertEqual((approval["projection"], approval["tile_size_m"]), ("BOX", 2.0))
        self.assertEqual(approval["target"], plane.name)
        self.assertIn("box projection", approval["note"])
        status = self.finish_application(approval)
        self.assertEqual(status["status"], "applied", status)
        # A 40 m plane at the default 2 m tiles: 20 repeats over its 40 object units.
        self.assertEqual(self.mapping_scale(plane.active_material), (0.5, 0.5, 0.5))
        self.assertFalse(plane.data.uv_layers)
        self.assertIsNone(cube.active_material)
        self.assertEqual((len(self.calls), len(self.paid), len(self.downloads)), before)

    def test_mcp_material_tile_size_sets_the_repeat_length(self):
        request_id = self.recovered_material()
        plane = self.plane_without_uvs()
        approval = self.prepare_material(request_id, tile_size_m=5)
        self.assertEqual(approval["tile_size_m"], 5.0)
        self.finish_application(approval)
        self.assertEqual(self.mapping_scale(plane.active_material), (0.2, 0.2, 0.2))
        # The tile size follows the object's scale: the same 40 m plane, scaled, tiles alike.
        scaled = self.plane_without_uvs(2.0)
        scaled.scale = (20.0, 20.0, 1.0)
        bpy.context.view_layer.update()
        self.finish_application(self.prepare_material(request_id, tile_size_m=2))
        self.assertEqual(self.mapping_scale(scaled.active_material), (10.0, 10.0, 0.5))

    def test_mcp_material_tile_size_is_refused_before_any_capture_and_only_for_materials(self):
        request_id = self.recovered_material()
        self.plane_without_uvs()
        record, owner = self.store.get(request_id), self.runtime.state.model_jobs
        approvals, materials = dict(owner._application_approvals), set(bpy.data.materials)
        for value in (0, -1, 0.001, 1000.5, float("inf"), float("nan"), True, "2"):
            with self.subTest(value=value):
                with self.assertRaisesRegex(self.request_error, "tile_size_m must be"):
                    self.prepare_material(request_id, tile_size_m=value)
        args = self.recovery_args(request_id, "import_images")
        del args["action"]
        with self.assertRaisesRegex(ValueError, "tile_size_m applies only to purpose material"):
            self.tools.prepare_result_application(dict(args, tile_size_m=2.0))
        self.assertEqual(owner._application_approvals, approvals)
        self.assertEqual((self.store.get(request_id), set(bpy.data.materials)), (record, materials))
        self.assertEqual(self.prepare_material(request_id, tile_size_m=0.01)["tile_size_m"], 0.01)

    def native_material_dialog(self, request_id):
        """An operator stand-in the dialog's own methods run on, as the plane test does."""
        args = self.recovery_args(request_id, "apply_material")
        operator = submodule("blender.job_recovery").SCENARIO_OT_apply_saved_material
        fake = SimpleNamespace(
            context_id=args["context_id"],
            request_id=request_id,
            expected_revision=args["expected_revision"],
            layout=MagicMock(),
            report=MagicMock(),
            tile_size=2.0,
        )
        fake._sync_options = lambda: operator._sync_options(fake)
        fake.cancel = lambda context: operator.cancel(fake, context)
        wm = MagicMock()
        wm.invoke_props_dialog.return_value = {"RUNNING_MODAL"}
        context = SimpleNamespace(
            scene=bpy.context.scene, view_layer=bpy.context.view_layer, window_manager=wm
        )
        self.assertEqual(operator.invoke(fake, context, None), {"RUNNING_MODAL"})
        return operator, fake, context

    def test_native_material_dialog_draw_does_not_change_properties_or_approvals(self):
        request_id = self.recovered_material()
        owner = self.runtime.state.model_jobs
        for projection, make_target in (
            ("UV", lambda: bpy.context.active_object),
            ("BOX", self.plane_without_uvs),
        ):
            with self.subTest(projection=projection):
                make_target()
                operator, fake, context = self.native_material_dialog(request_id)
                self.assertEqual((fake.projection, fake.tile_size), (projection, 2.0))
                fake.tile_size = 7.5
                properties = dict(vars(fake))
                approvals = dict(owner._application_approvals)
                materials, images = set(bpy.data.materials), set(bpy.data.images)
                with patch.object(
                    self.runtime, "revise_material_application", side_effect=AssertionError
                ):
                    operator.draw(fake, context)
                    operator.draw(fake, context)
                self.assertEqual(vars(fake), properties)
                self.assertEqual(owner._application_approvals, approvals)
                self.assertEqual(
                    (set(bpy.data.materials), set(bpy.data.images)), (materials, images)
                )
                fake.layout.prop.assert_called_with(fake, "tile_size")
                texts = [call.kwargs.get("text", "") for call in fake.layout.label.call_args_list]
                self.assertEqual(
                    any("box projection" in text for text in texts), projection == "BOX"
                )
                self.assertTrue(any("tile size" in text for text in texts))
                operator.cancel(fake, context)

    def test_native_material_dialog_ok_applies_the_tile_size_shown_after_a_failed_check(self):
        request_id = self.recovered_material()
        plane = self.plane_without_uvs()
        operator, fake, context = self.native_material_dialog(request_id)
        owner = self.runtime.state.model_jobs
        fake.tile_size = 5.0
        self.assertTrue(operator.check(fake, context))
        self.assertEqual(owner._application_approvals[fake.application_id].tile_size, 5.0)
        # Changing the size back to 3 m while the exchange fails leaves 5 m approved.
        fake.tile_size = 3.0
        with patch.object(
            self.runtime, "revise_material_application", side_effect=RuntimeError("synthetic")
        ):
            self.assertTrue(operator.check(fake, context))
        self.assertTrue(fake.review_error)
        self.assertEqual(owner._application_approvals[fake.application_id].tile_size, 5.0)
        self.assertEqual(operator.execute(fake, context), {"FINISHED"})
        self.deliver_results()
        status = self.tools.job_status({"job_id": request_id})
        self.assertEqual(status["status"], "applied", status)
        self.assertEqual(self.mapping_scale(plane.active_material), (0.33333,) * 3)

    def test_native_material_dialog_ok_is_refused_after_the_mesh_changed_under_review(self):
        request_id = self.recovered_material()
        plane = self.plane_without_uvs()
        operator, fake, context = self.native_material_dialog(request_id)
        plane.data.materials.append(bpy.data.materials.new("Added during review"))
        fake.tile_size = 4.0
        self.assertTrue(operator.check(fake, context))
        self.assertTrue(fake.review_error)
        self.assertEqual(operator.execute(fake, context), {"CANCELLED"})
        self.assertEqual(self.store.get(request_id).state, self.storemod.JobState.READY)
        self.assertEqual(plane.active_material.name, "Added during review")

    def test_material_scene_edit_during_verification_keeps_job_ready(self):
        request_id = self.recovered_material()
        deferred = self.tools.apply_result_application(
            self.import_args(self.prepare_material(request_id))
        )
        result = deferred.run()
        bpy.ops.mesh.primitive_cube_add(location=(3, 0, 0))
        status = deferred.finish(result)
        self.assertEqual(status["status"], "ready", status)
        self.assertFalse(status["materials"])

    def test_material_incomplete_rollback_retains_uncertain_claim(self):
        request_id = self.recovered_material()
        deferred = self.tools.apply_result_application(
            self.import_args(self.prepare_material(request_id))
        )
        result = deferred.run()
        module = submodule("blender.material_application")
        original = module._assign

        def fail(*args):
            original(*args)
            raise RuntimeError("synthetic assignment failure")

        with (
            patch.object(module, "_assign", side_effect=fail),
            patch.object(
                module,
                "_restore_slots",
                side_effect=module.MaterialApplicationError("synthetic cleanup failure"),
            ),
        ):
            status = deferred.finish(result)
        self.assertEqual(status["status"], "applying", status)
        self.assertNotIn("retry_receipt", status["actions"])
        self.assertNotIn("apply_material", status["actions"])
        self.assertIsNotNone(bpy.context.active_object.active_material)

    def finish_application(self, approval):
        deferred = self.tools.apply_result_application(self.import_args(approval))
        return deferred.finish(deferred.run())

    def test_completed_image_reuses_as_world_after_restart_without_network(self):
        request_id = self.recovered_panorama()
        self.finish_application(self.prepare_import(request_id))
        original = self.store.get(request_id)
        images = set(bpy.data.images)
        previous = bpy.context.scene.world
        self.runtime.state.reset()
        self.runtime.inspect_model_jobs()
        before = len(self.calls), len(self.paid), len(self.downloads)
        approval = self.prepare_world(request_id)
        self.assertTrue(approval["reuse"])
        self.assertEqual(bpy.context.scene.world, previous)
        self.assertEqual(self.store.get(request_id), original)
        status = self.finish_application(approval)
        self.assertEqual(status["status"], "applied", status)
        self.assertEqual(status["local_applications"][0]["state"], "applied")
        self.assertEqual(status["local_applications"][0]["purpose"], "world")
        self.assertEqual(status["local_applications"][0]["asset_ids"], ["result-image"])
        self.assertNotEqual(bpy.context.scene.world, previous)
        self.assertLessEqual(images, set(bpy.data.images))
        saved = self.store.get(request_id)
        self.assertEqual(
            (saved.intent, saved.application_origin, saved.results),
            (original.intent, original.application_origin, original.results),
        )
        restore = self.prepare_world(request_id, restore=True)
        self.assertFalse(restore["reuse"])
        self.tools.apply_result_application(self.import_args(restore))
        self.assertEqual(bpy.context.scene.world, previous)
        self.assertEqual(self.store.get(request_id), saved)
        self.assertEqual((len(self.calls), len(self.paid), len(self.downloads)), before)

    def test_completed_image_can_apply_saved_material_to_captured_mesh(self):
        request_id = self.recovered_material()
        self.finish_application(self.prepare_import(request_id))
        before = len(self.calls), len(self.paid), len(self.downloads)
        target = bpy.context.active_object
        approval = self.prepare_material(request_id)
        self.assertTrue(approval["reuse"])
        status = self.finish_application(approval)
        self.assertEqual(status["local_applications"][0]["purpose"], "material")
        self.assertEqual(status["local_applications"][0]["state"], "applied")
        first_material = target.active_material
        bpy.ops.mesh.primitive_cube_add(location=(3, 0, 0))
        second = bpy.context.active_object
        approval = self.prepare_material(request_id)
        deferred = self.tools.apply_result_application(self.import_args(approval))
        result = deferred.run()
        bpy.context.view_layer.objects.active = target
        status = deferred.finish(result)
        self.assertIsNotNone(second.active_material)
        self.assertEqual(target.active_material, first_material)
        self.assertEqual(len(status["local_applications"]), 2)
        self.assertCountEqual(
            status["materials"], [first_material.name, second.active_material.name]
        )
        bpy.data.materials.remove(first_material, do_unlink=True)
        self.assertEqual(
            self.runtime.state.model_jobs.status(request_id)["materials"],
            [second.active_material.name],
        )
        self.assertEqual((len(self.calls), len(self.paid), len(self.downloads)), before)

    def test_material_reuse_scene_switch_before_admission_requires_fresh_approval(self):
        self.assert_material_reuse_scene_switch_requires_fresh_approval("admission")

    def test_material_reuse_scene_switch_during_verification_requires_fresh_approval(self):
        self.assert_material_reuse_scene_switch_requires_fresh_approval("verification")

    def assert_material_reuse_scene_switch_requires_fresh_approval(self, phase):
        request_id = self.recovered_material()
        self.finish_application(self.prepare_import(request_id))
        original = self.store.get(request_id)
        scene, target = bpy.context.scene, bpy.context.active_object
        other_scene = bpy.data.scenes.new("Unapproved reuse scene")
        try:
            approval = self.prepare_material(request_id)
            before = (
                set(bpy.data.materials),
                set(bpy.data.images),
                len(self.calls),
                len(self.paid),
                len(self.downloads),
            )
            if phase == "verification":
                deferred = self.tools.apply_result_application(self.import_args(approval))
                result = deferred.run()
            bpy.context.window.scene = other_scene
            if phase == "admission":
                args = self.import_args(approval)
                args.update(request_id=request_id, expected_revision=approval["revision"])
                with self.assertRaisesRegex(RuntimeError, "Material assignment was not started"):
                    bpy.ops.scenario.apply_saved_material(**args)
            else:
                status = deferred.finish(result)
                self.assertTrue(status["error"])
                self.assertFalse(status["local_applications"])
            self.assertEqual(self.store.get(request_id), original)
            self.assertIsNone(target.active_material)
            self.assertEqual(bpy.context.scene, other_scene)
            self.assertFalse(tuple(other_scene.objects))
            self.assertEqual(
                (
                    set(bpy.data.materials),
                    set(bpy.data.images),
                    len(self.calls),
                    len(self.paid),
                    len(self.downloads),
                ),
                before,
            )
            bpy.context.window.scene = scene
            with self.assertRaises(self.request_error):
                self.tools.apply_result_application(self.import_args(approval))
            fresh = self.prepare_material(request_id)
            args = self.import_args(fresh)
            args.update(request_id=request_id, expected_revision=fresh["revision"])
            self.assertEqual(bpy.ops.scenario.apply_saved_material(**args), {"FINISHED"})
            self.deliver_results()
            saved = self.store.get(request_id)
            self.assertEqual(saved.state, self.storemod.JobState.APPLIED)
            self.assertEqual(len(saved.local_applications), 1)
            self.assertEqual(saved.local_applications[0].state.value, "applied")
            self.assertEqual(
                (saved.intent, saved.application_origin, saved.results),
                (original.intent, original.application_origin, original.results),
            )
            self.assertIsNotNone(target.active_material)
            self.assertEqual((len(self.calls), len(self.paid), len(self.downloads)), before[2:])
        finally:
            bpy.context.window.scene = scene
            bpy.data.scenes.remove(other_scene)

    def test_completed_audio_can_be_reused_at_another_approved_frame(self):
        request_id = self.recovered_media()
        self.finish_application(self.prepare_media(request_id))
        before = len(self.calls), len(self.paid), len(self.downloads)
        strips = tuple(bpy.context.scene.sequence_editor.strips)
        bpy.context.scene.frame_set(30)
        approval = self.prepare_media(request_id)
        self.assertTrue(approval["reuse"])
        status = self.finish_application(approval)
        added = [strip for strip in bpy.context.scene.sequence_editor.strips if strip not in strips]
        self.assertEqual(len(added), 1)
        self.assertEqual(added[0].frame_start, 30)
        self.assertEqual(status["local_applications"][0]["purpose"], "media")
        self.assertEqual(status["local_applications"][0]["state"], "applied")
        self.assertEqual((len(self.calls), len(self.paid), len(self.downloads)), before)

    def test_completed_model_reuse_creates_another_group_only_after_new_approval(self):
        request_id = self.recovered_model()
        original_status = self.finish_application(self.prepare_model(request_id))
        before = len(self.calls), len(self.paid), len(self.downloads)
        objects = set(bpy.data.objects)
        bpy.context.scene.cursor.location = (5, 0, 0)
        approval = self.prepare_model(request_id)
        self.assertTrue(approval["reuse"])
        self.assertEqual(set(bpy.data.objects), objects)
        status = self.finish_application(approval)
        added = set(bpy.data.objects) - objects
        self.assertEqual(len(added), 3)  # Two GLB nodes plus the placement group.
        self.assertCountEqual(
            status["objects"],
            [
                *original_status["objects"],
                *(obj.name for obj in added if obj.type == "MESH" or obj.parent in added),
            ],
        )
        self.assertEqual(len(status["objects"]), 4)
        self.assertEqual(sum(obj.parent not in added for obj in added), 1)
        self.assertEqual(status["local_applications"][0]["state"], "applied")
        with self.assertRaises(self.request_error):
            self.tools.apply_result_application(self.import_args(approval))
        removed = original_status["objects"][0]
        bpy.data.objects.remove(bpy.data.objects[removed], do_unlink=True)
        self.assertCountEqual(
            self.runtime.state.model_jobs.status(request_id)["objects"],
            [name for name in status["objects"] if name != removed],
        )
        self.assertEqual((len(self.calls), len(self.paid), len(self.downloads)), before)

    def test_completed_image_reuse_rejects_other_prepared_approval_after_claim(self):
        request_id = self.recovered_images()
        self.finish_application(self.prepare_import(request_id))
        first, second = self.prepare_import(request_id), self.prepare_import(request_id)
        before = len(self.calls), len(self.paid), len(self.downloads)
        status = self.finish_application(first)
        images = set(bpy.data.images)
        self.assertEqual(len(status["local_applications"]), 1)
        with self.assertRaises(self.request_error):
            self.tools.apply_result_application(self.import_args(second))
        self.assertEqual(set(bpy.data.images), images)
        self.assertEqual((len(self.calls), len(self.paid), len(self.downloads)), before)

    def test_uncertain_local_application_blocks_reuse_after_restart(self):
        request_id = self.recovered_images()
        self.finish_application(self.prepare_import(request_id))
        deferred = self.tools.apply_result_application(
            self.import_args(self.prepare_import(request_id))
        )
        result = deferred.run()
        with patch.object(
            submodule("blender.job_session"),
            "apply_images",
            side_effect=RuntimeError("synthetic uncertain application"),
        ):
            status = deferred.finish(result)
        self.assertEqual(status["status"], "applied")
        self.assertEqual(status["local_applications"][0]["state"], "applying")
        self.assertEqual(status["actions"], ())
        self.runtime.state.reset()
        self.runtime.inspect_model_jobs()
        before = len(self.calls), len(self.paid), len(self.downloads), set(bpy.data.images)
        status = self.runtime.state.model_jobs.status(request_id)
        self.assertEqual(status["actions"], ())
        self.assertIn("do not repeat", status["error"])
        with self.assertRaises(self.request_error):
            self.prepare_import(request_id)
        self.assertEqual(
            (len(self.calls), len(self.paid), len(self.downloads), set(bpy.data.images)), before
        )

    def test_local_receipt_retry_recognizes_committed_success_without_another_import(self):
        request_id = self.recovered_images()
        original_status = self.finish_application(self.prepare_import(request_id))
        deferred = self.tools.apply_result_application(
            self.import_args(self.prepare_import(request_id))
        )
        result = deferred.run()
        owner = self.runtime.state.model_jobs
        finish = owner.store.finish_local_application

        def lose_receipt(*args, **kwargs):
            finish(*args, **kwargs)
            raise OSError("synthetic lost receipt response")

        with patch.object(owner.store, "finish_local_application", side_effect=lose_receipt):
            status = deferred.finish(result)
        self.assertEqual(status["status"], "applied")
        self.assertEqual(status["local_applications"][0]["state"], "applied")
        self.assertEqual(status["actions"], ("retry_receipt",))
        self.assertEqual(len(status["images"]), 2)
        self.assertIn(original_status["images"][0], status["images"])
        imported_names = status["images"]
        before = set(bpy.data.images), len(self.calls), len(self.paid), len(self.downloads)
        with patch.object(
            submodule("blender.job_session"),
            "apply_images",
            side_effect=AssertionError("Repeated scene mutation"),
        ):
            status = self.recover(request_id, "retry_receipt")
        self.assertEqual(status["local_applications"][0]["state"], "applied")
        self.assertIn("import_images", status["actions"])
        self.assertEqual(status["images"], imported_names)
        self.assertEqual(
            (set(bpy.data.images), len(self.calls), len(self.paid), len(self.downloads)), before
        )
        removed = original_status["images"][0]
        bpy.data.images.remove(bpy.data.images[removed], do_unlink=True)
        self.assertEqual(
            owner.status(request_id)["images"], [name for name in imported_names if name != removed]
        )
        status = self.finish_application(self.prepare_import(request_id))
        self.assertEqual(len(status["images"]), 2)
        self.assertIn(next(name for name in imported_names if name != removed), status["images"])
        self.assertEqual((len(self.calls), len(self.paid), len(self.downloads)), before[1:])

    def test_failed_reuse_keeps_completed_generation_and_original_images(self):
        request_id = self.recovered_images()
        self.finish_application(self.prepare_import(request_id))
        # An unread size keeps the 3 x 5 PNG offered, so its World reuse fails locally.
        self.hold_world_sizes()
        before = set(bpy.data.images), bpy.context.scene.world, len(self.calls), len(self.paid)
        status = self.finish_application(self.prepare_world(request_id))
        self.assertEqual(status["status"], "applied")
        self.assertEqual(status["local_applications"][0]["state"], "failed")
        self.assertIn("apply_world", status["actions"])
        self.assertEqual(
            (set(bpy.data.images), bpy.context.scene.world, len(self.calls), len(self.paid)), before
        )

    def recovered_mesh_edit(self, body=None):
        request_id = self.recovered_model(body)
        bpy.ops.mesh.primitive_cube_add()
        return request_id

    def prepare_mesh_edit(self, request_id, **options):
        return self.tools.prepare_result_application(
            {
                "context_id": self.runtime.state.job_context_id,
                "request_id": request_id,
                "expected_revision": self.store.get(request_id).revision,
                "purpose": "mesh_edit",
                "asset_id": "result-image",
                **options,
            }
        )

    def test_saved_mesh_edit_requires_explicit_target_review_before_replacement(self):
        request_id = self.recovered_mesh_edit()
        source = bpy.context.view_layer.objects.active
        old_mesh = source.data
        before = len(self.calls), len(self.paid), len(self.downloads)
        approval = self.prepare_mesh_edit(request_id)
        self.assertEqual(approval["target"], source.name)
        # The fixture model is in no Edit 3D task, so REMESH is not the job's.
        self.assertEqual(approval["mesh_policy"], "REMESH")
        self.assertEqual(approval["mesh_policy_source"], "default")
        self.assertIsNone(approval["edit3d_task"])
        self.assertEqual(approval["mesh_placement"], "WORLD")
        self.assertTrue(approval["keep_original"])
        self.assertEqual(source.data, old_mesh)
        self.assertEqual((len(self.calls), len(self.paid), len(self.downloads)), before)
        status = self.finish_application(approval)
        self.assertEqual(status["status"], "applied", status)
        self.assertNotEqual(source.data, old_mesh)
        self.assertEqual(status["mesh_edit"]["target"], source.name)
        self.assertEqual(bpy.data.objects[status["mesh_edit"]["original"]].data, old_mesh)
        self.assertFalse(bpy.data.objects[status["mesh_edit"]["original"]].select_get())
        self.assertIsNone(status["mesh_edit"]["fitted_from"])
        self.assertEqual(status["mesh_edit"]["result_to_source"], approval["result_to_source"])
        self.assertEqual((len(self.calls), len(self.paid), len(self.downloads)), before)
        with self.assertRaises(self.request_error):
            self.tools.apply_result_application(self.import_args(approval))

    def mesh_dialog(self, request_id, asset_id="result-image", *, original_source=False, **chosen):
        """Invoke the native mesh review as a saved-job button does, plus any chosen options."""
        dialog = Mock(return_value={"RUNNING_MODAL"})
        context = SimpleNamespace(
            scene=bpy.context.scene,
            view_layer=bpy.context.view_layer,
            window_manager=SimpleNamespace(invoke_props_dialog=dialog),
        )
        op = SimpleNamespace(
            context_id=self.runtime.state.job_context_id,
            request_id=request_id,
            expected_revision=self.store.get(request_id).revision,
            asset_id=asset_id,
            policy=chosen.get("policy", "REMESH"),
            placement="WORLD",
            keep_original=True,
            original_source=original_source,
            properties=SimpleNamespace(is_property_set=lambda name: name in chosen),
            report=Mock(),
        )
        operator = submodule("blender.job_recovery").SCENARIO_OT_apply_saved_mesh
        self.assertEqual(operator.invoke(op, context, None), {"RUNNING_MODAL"})
        op.report.assert_not_called()
        self.addCleanup(operator.cancel, op, context)
        return op, self.runtime.state.model_jobs._application_approvals[op.application_id]

    def test_saved_mesh_review_starts_from_the_jobs_edit3d_task(self):
        # Restarted jobs keep no submitted task: the model's only task decides.
        cases = (
            ("model_tripo-retopology", "REMESH", "edit3d_task", "REMESH", "Remesh"),
            ("model_meshy-7-retexture", "RETEXTURE", "edit3d_task", "RETEXTURE", "Retexture"),
            ("model_meshy-uv-unwrap", "UV", "edit3d_task", "UV", "UV Unwrap"),
            ("model_meshy-rigging", "RIG", "edit3d_task", "RIG", "Rigging"),
            ("model_tripo-segmentation-v2", "PARTS", "edit3d_task", "PARTS", "Parts"),
            # Animate attaches the returned rig to an unskinned mesh; a model in
            # two tasks names neither.
            ("model_meshy-animation", "RIG", "edit3d_task", "ANIMATE", "Animate"),
            ("model_rodin-hyper3d-bang", "REMESH", "default", None, None),
        )
        for model_id, policy, source, task, label in cases:
            with self.subTest(model=model_id):
                self.model = dict(self.model, id=model_id)
                self.use_model(self.model)
                request_id = self.recovered_mesh_edit()
                saved = self.store.get(request_id)
                before = len(self.calls), len(self.paid), len(self.downloads)
                approval = self.prepare_mesh_edit(request_id)
                self.assertEqual(
                    (approval["mesh_policy"], approval["mesh_policy_source"]), (policy, source)
                )
                self.assertEqual(approval["edit3d_task"], task)
                self.assertIs(approval["primary"], True)
                # Coordinates follow the derived policy unless chosen: a fit, except
                # for a REMESH fallback the job did not choose.
                placement = "WORLD" if source == "default" else "FIT"
                self.assertEqual(approval["mesh_placement"], placement)
                # A requested REMESH fits only for the job's own Remesh task.
                requested = self.prepare_mesh_edit(request_id, mesh_policy="REMESH")
                self.assertEqual(
                    requested["mesh_placement"], "FIT" if task == "REMESH" else "WORLD"
                )
                explicit = self.prepare_mesh_edit(request_id, mesh_policy="UV")
                self.assertEqual(
                    (explicit["mesh_policy"], explicit["mesh_policy_source"]), ("UV", "requested")
                )
                op, ticket = self.mesh_dialog(request_id)
                self.assertEqual(
                    (op.policy, ticket.policy, ticket.policy_source), (policy, policy, source)
                )
                self.assertEqual((op.placement, ticket.placement), (placement, placement))
                if task == "ANIMATE":
                    note = "This mesh has no rig, so the Animate result starts on Attach rig."
                elif label:
                    note = f"Default edit follows this job's {label} task."
                else:
                    note = "Default edit is not from this job's task; check it."
                self.assertEqual(op.policy_note, note)
                self.assertEqual(op.result_role, "primary")
                # Choosing REMESH in the dialog fits only for the job's Remesh task.
                op.policy = "REMESH"
                submodule("blender.job_recovery")._mesh_policy_changed(op, None)
                self.assertEqual(op.placement, "FIT" if task == "REMESH" else "WORLD")
                op, ticket = self.mesh_dialog(request_id, policy="RETEXTURE")
                self.assertEqual((op.policy, ticket.policy_source), ("RETEXTURE", "requested"))
                self.assertEqual(op.policy_note, "")
                self.assertEqual(self.store.get(request_id), saved)
                self.assertEqual((len(self.calls), len(self.paid), len(self.downloads)), before)

    def test_captured_source_review_starts_from_the_submitted_edit3d_task(self):
        # Rodin Bang retextures and splits into parts; only the submitted task decides.
        from helpers import parts_glb

        self.model["id"] = "model_rodin-hyper3d-bang"
        bpy.context.scene.scenario.edit3d_task = "PARTS"
        request_id, source = self.captured_source_result(parts_glb())
        bpy.ops.mesh.primitive_cube_add(location=(9, 0, 0))
        approval = self.prepare_mesh_edit(request_id, purpose="mesh_source")
        self.assertEqual(approval["target"], source.name)
        self.assertEqual(
            (approval["mesh_policy"], approval["mesh_policy_source"], approval["edit3d_task"]),
            ("PARTS", "edit3d_task", "PARTS"),
        )
        self.assertEqual(approval["mesh_placement"], "FIT")
        op, ticket = self.mesh_dialog(request_id, original_source=True)
        self.assertIs(ticket.target.obj, source)
        self.assertEqual((op.policy, ticket.policy), ("PARTS", "PARTS"))
        self.assertEqual(op.policy_note, "Default edit follows this job's Parts task.")
        # The fixture's parts are not this source's surface: apply them in place.
        approval = self.prepare_mesh_edit(request_id, purpose="mesh_source", mesh_placement="WORLD")
        status = self.finish_application(approval)
        self.assertEqual(status["status"], "applied", status)
        self.assertEqual(status["mesh_edit"]["policy"], "PARTS")
        # The submitted task is not saved: after a restart the model is ambiguous.
        self.runtime.state.reset()
        self.runtime.inspect_model_jobs()
        approval = self.prepare_mesh_edit(request_id)
        self.assertEqual(
            (approval["mesh_policy"], approval["mesh_policy_source"], approval["edit3d_task"]),
            ("REMESH", "default", None),
        )

    def test_mesh_review_names_an_alternate_glb_like_its_import(self):
        glb = (FIXTURES / "synthetic/static-triangle.glb").read_bytes()
        request_id = self.recovered_package(
            {"mesh-a": ("model/gltf-binary", glb, {}), "mesh-b": ("model/gltf-binary", glb, {})}
        )
        bpy.ops.mesh.primitive_cube_add()
        status = self.tools.job_status({"job_id": request_id})
        self.assertEqual(
            [(unit["key"], unit["primary"]) for unit in status["import_units"]],
            [("mesh-a", True), ("mesh-b", False)],
        )
        view = self.runtime.state.model_jobs.views[request_id]
        labels = [item.label for item in submodule("blender.job_recovery").result_actions(view)]
        self.assertIn("Apply mesh edit (1)", labels)
        self.assertIn("Apply alternate mesh edit: GLB (2)", labels)
        self.assertNotIn("Apply mesh edit (2)", labels)
        primary = self.prepare_mesh_edit(request_id, asset_id="mesh-a")
        alternate = self.prepare_mesh_edit(request_id, asset_id="mesh-b")
        self.assertEqual((primary["primary"], alternate["primary"]), (True, False))
        op, ticket = self.mesh_dialog(request_id, "mesh-b")
        self.assertEqual((op.result_role, ticket.asset_id), ("alternate", "mesh-b"))

    def test_surface_mesh_policies_default_to_a_verified_fit_and_report_mismatch(self):
        request_id = self.recovered_mesh_edit()
        source = bpy.context.view_layer.objects.active
        old_mesh = source.data
        # A REMESH fallback the job did not choose starts on scene coordinates,
        # but may be fitted on request.
        self.assertEqual(self.prepare_mesh_edit(request_id)["mesh_placement"], "WORLD")
        fitted = self.prepare_mesh_edit(request_id, mesh_placement="FIT")
        self.assertEqual(
            (fitted["mesh_policy"], fitted["fit_bases"]), ("REMESH", ["WORLD", "LOCAL"])
        )
        approval = self.prepare_mesh_edit(request_id, mesh_policy="UV")
        self.assertEqual(approval["mesh_placement"], "FIT")
        self.assertIsNone(approval["result_to_source"])
        self.assertEqual(approval["fit_bases"], ["WORLD", "LOCAL"])
        strict = self.prepare_mesh_edit(request_id, mesh_policy="UV", mesh_placement="WORLD")
        self.assertEqual((strict["mesh_placement"], strict["fit_bases"]), ("WORLD", None))
        status = self.finish_application(approval)
        self.assertEqual(status["status"], "apply_failed", status)
        self.assertIn("UV result does not match the source mesh after fitting", status["error"])
        self.assertEqual(source.data, old_mesh)

    def test_mcp_parts_split_a_matching_source_and_report_their_path(self):
        from helpers import cube_result_glb

        request_id = self.recovered_mesh_edit(cube_result_glb(parts=2))
        source = bpy.context.view_layer.objects.active
        approval = self.prepare_mesh_edit(request_id, mesh_policy="PARTS")
        self.assertEqual(approval["mesh_placement"], "FIT")
        status = self.finish_application(approval)
        self.assertEqual(status["status"], "applied", status)
        edit = status["mesh_edit"]
        self.assertEqual(
            (edit["parts_from"], edit["fitted_from"], edit["fit_residual"], edit["joined_meshes"]),
            ("source_faces", "WORLD", None, None),
        )
        parts = [bpy.data.objects[name] for name in edit["parts"]]
        self.assertEqual([len(part.data.polygons) for part in parts], [3, 3])
        # The cube's own UVs stay on its parts; the result carried none.
        self.assertTrue(all(part.data.uv_layers for part in parts))
        self.assertTrue(all(part.parent == source for part in parts))

    def test_native_remesh_review_fits_a_normalized_result_and_reports_residual(self):
        from helpers import cube_result_glb

        request_id = self.recovered_mesh_edit(cube_result_glb(subdivide=2))
        source = bpy.context.view_layer.objects.active
        op, ticket = self.mesh_dialog(request_id, policy="REMESH")
        # Not this job's own Remesh task: scene coordinates until a fit is chosen.
        self.assertEqual((op.placement, ticket.placement), ("WORLD", "WORLD"))
        approval = self.prepare_mesh_edit(request_id, mesh_policy="REMESH", mesh_placement="FIT")
        # The operator confirms its own reviewed options, as the dialog's OK does.
        args = dict(self.import_args(approval), policy="REMESH", placement="FIT")
        self.assertEqual(bpy.ops.scenario.apply_saved_mesh(**args), {"FINISHED"})
        jobs = self.runtime.state.model_jobs
        jobs._commands[request_id][1].result(5)
        status = jobs.status(request_id)
        self.assertEqual(status["status"], "applied", status)
        edit = status["mesh_edit"]
        self.assertEqual((edit["fitted_from"], edit["joined_meshes"]), ("WORLD", 1))
        self.assertIsNone(edit["parts_from"])
        self.assertLess(edit["fit_residual"]["max_distance"], 1e-4)
        self.assertEqual(edit["fit_residual"]["beyond_tolerance"], 0)
        # The exported result comes back as triangles: 6 faces x 9 quads x 2.
        self.assertEqual(len(source.data.polygons), 108)
        self.assertAlmostEqual(max(abs(v.co.x) for v in source.data.vertices), 1, places=4)

    def test_mesh_edit_world_placement_preserves_imported_positions_with_transformed_source(self):
        request_id = self.recovered_mesh_edit()
        source = bpy.context.view_layer.objects.active
        source.location.x = 10
        source.scale = (2, 2, 2)
        approval = self.prepare_mesh_edit(request_id, keep_original=False)
        status = self.finish_application(approval)
        self.assertEqual(status["status"], "applied", status)
        self.assertIsNone(status["mesh_edit"]["original"])
        self.assertEqual(min((source.matrix_world @ v.co).x for v in source.data.vertices), 2)
        self.assertEqual(source.location.x, 10)
        self.assertEqual(tuple(source.scale), (2, 2, 2))

    def test_mesh_edit_rejects_geometry_changed_after_approval(self):
        request_id = self.recovered_mesh_edit()
        approval = self.prepare_mesh_edit(request_id)
        source = bpy.context.view_layer.objects.active
        source.data.vertices[0].co.x += 1
        old = self.store.get(request_id)
        with self.assertRaises(submodule("blender.mesh_application").MeshApplicationError):
            self.tools.apply_result_application(self.import_args(approval))
        self.assertEqual(self.store.get(request_id), old)

    def test_mesh_dialog_fits_surface_policies_and_restores_scene_coordinates(self):
        request_id = self.recovered_mesh_edit()
        recovery = submodule("blender.job_recovery")
        jobs = self.runtime.state.model_jobs
        dialog = Mock(return_value={"RUNNING_MODAL"})
        context = SimpleNamespace(
            scene=bpy.context.scene,
            view_layer=bpy.context.view_layer,
            window_manager=SimpleNamespace(invoke_props_dialog=dialog),
        )
        op = SimpleNamespace(
            context_id=self.runtime.state.job_context_id,
            request_id=request_id,
            expected_revision=self.store.get(request_id).revision,
            asset_id="result-image",
            policy="UV",
            placement="WORLD",
            keep_original=True,
            original_source=False,
            # Only the policy is chosen: the coordinates follow it.
            properties=SimpleNamespace(is_property_set=lambda name: name == "policy"),
            report=Mock(),
        )
        operator = recovery.SCENARIO_OT_apply_saved_mesh
        self.assertEqual(operator.invoke(op, context, None), {"RUNNING_MODAL"})
        self.assertEqual(op.placement, "FIT")
        self.assertEqual(jobs._application_approvals[op.application_id].placement, "FIT")
        op._sync_options = lambda op=op: operator._sync_options(op)
        # This job has no Remesh task, so a chosen REMESH starts on scene coordinates.
        for policy, placement in (("REMESH", "WORLD"), ("RIG", "FIT"), ("PARTS", "FIT")):
            op.policy = policy
            recovery._mesh_policy_changed(op, context)
            self.assertEqual(op.placement, placement)
            operator.check(op, context)
            self.assertFalse(op.review_error)
            self.assertEqual(jobs._application_approvals[op.application_id].placement, placement)
        # ANIMATE uses no coordinates: leaving a fit restores scene coordinates.
        op.policy, op.placement = "ANIMATE", "FIT"
        recovery._mesh_policy_changed(op, context)
        self.assertEqual(op.placement, "WORLD")
        operator.cancel(op, context)

    def test_mesh_dialog_reviews_local_coordinates_for_mirrored_or_zero_scale_sources(self):
        request_id = self.recovered_mesh_edit()
        source = bpy.context.view_layer.objects.active
        operator = submodule("blender.job_recovery").SCENARIO_OT_apply_saved_mesh
        jobs = self.runtime.state.model_jobs
        before = self.store.get(request_id)
        requests = len(self.calls), len(self.paid), len(self.downloads)
        for scale, placement in (
            ((-1, 1, 1), "LOCAL"),
            ((0, 1, 1), "LOCAL"),
            ((-1, -1, 1), "WORLD"),
        ):
            with self.subTest(scale=scale):
                source.scale = scale
                dialog = Mock(return_value={"RUNNING_MODAL"})
                context = SimpleNamespace(
                    scene=bpy.context.scene,
                    view_layer=bpy.context.view_layer,
                    window_manager=SimpleNamespace(invoke_props_dialog=dialog),
                )
                op = SimpleNamespace(
                    context_id=self.runtime.state.job_context_id,
                    request_id=request_id,
                    expected_revision=before.revision,
                    asset_id="result-image",
                    policy="REMESH",
                    placement="WORLD",
                    keep_original=True,
                    original_source=False,
                    properties=SimpleNamespace(is_property_set=lambda name: False),
                    report=Mock(),
                )
                self.assertEqual(operator.invoke(op, context, None), {"RUNNING_MODAL"})
                dialog.assert_called_once_with(op, width=580)
                op.report.assert_not_called()
                ticket = jobs._application_approvals[op.application_id]
                self.assertEqual(op.placement, placement)
                self.assertEqual(ticket.placement, placement)
                self.assertEqual(ticket.target.obj, source)
                self.assertEqual(op.local_placement_required, placement == "LOCAL")
                if placement == "LOCAL":
                    op._sync_options = lambda op=op: operator._sync_options(op)
                    op.placement = "WORLD"
                    operator.check(op, context)
                    self.assertTrue(op.review_error)
                    self.assertIs(jobs._application_approvals[op.application_id], ticket)
                    op.placement = "LOCAL"
                    operator.check(op, context)
                    self.assertFalse(op.review_error)
                operator.cancel(op, context)
                self.assertFalse(jobs._application_approvals)
        self.assertEqual(self.store.get(request_id), before)
        self.assertEqual((len(self.calls), len(self.paid), len(self.downloads)), requests)
        self.assertFalse(jobs._commands)

    def test_mirrored_mesh_requires_explicit_local_mapping_and_preserves_source_transform(self):
        request_id = self.recovered_mesh_edit()
        source = bpy.context.view_layer.objects.active
        source.scale = (-1, 2, 1)
        bpy.context.view_layer.update()
        transform = source.matrix_world.copy()
        with self.assertRaises(submodule("blender.mesh_application").MeshApplicationError):
            self.prepare_mesh_edit(request_id, mesh_placement="WORLD")
        jobs = self.runtime.state.model_jobs
        self.assertFalse(jobs._application_approvals)
        self.assertFalse(jobs._commands)
        status = self.finish_application(self.prepare_mesh_edit(request_id, mesh_placement="LOCAL"))
        self.assertEqual(status["status"], "applied", status)
        self.assertEqual(source.matrix_world, transform)
        self.assertEqual(len(source.data.vertices), 3)
        self.assertEqual(min(v.co.x for v in source.data.vertices), 2)

    def test_retired_mesh_approval_cannot_queue_verification_or_change_the_scene(self):
        request_id = self.recovered_mesh_edit()
        approval = self.prepare_mesh_edit(request_id)
        owner = self.runtime.state.model_jobs
        before = self.store.get(request_id)
        source = bpy.context.view_layer.objects.active
        mesh = source.data
        objects = set(bpy.data.objects)
        requests = len(self.calls), len(self.paid), len(self.downloads)
        owner.session.deactivate()
        with patch.object(owner.session, "verify_results") as verify:
            with self.assertRaises(self.origin_error):
                owner.apply_saved_result(approval["application_id"])
        verify.assert_not_called()
        self.assertNotIn(approval["application_id"], owner._application_approvals)
        self.assertNotIn(request_id, owner._commands)
        self.assertEqual(self.store.get(request_id), before)
        self.assertEqual(source.data, mesh)
        self.assertEqual(set(bpy.data.objects), objects)
        self.assertEqual((len(self.calls), len(self.paid), len(self.downloads)), requests)

    def test_mesh_edit_options_keep_same_captured_target_and_invalidate_old_ticket(self):
        request_id = self.recovered_mesh_edit()
        source = bpy.context.view_layer.objects.active
        approval = self.prepare_mesh_edit(request_id)
        jobs = self.runtime.state.model_jobs
        ticket = jobs._application_approvals[approval["application_id"]]
        updated = self.runtime.revise_mesh_application(
            self.runtime.state.job_context_id,
            ticket.identifier,
            policy="REMESH",
            placement="LOCAL",
            keep_original=False,
        )
        self.assertEqual(updated.target, ticket.target)
        self.assertEqual(updated.destination, ticket.destination)
        self.assertNotEqual(updated.identifier, ticket.identifier)
        with self.assertRaises(self.request_error):
            self.tools.apply_result_application(self.import_args(approval))
        approval["application_id"] = updated.identifier
        status = self.finish_application(approval)
        self.assertEqual(status["status"], "applied", status)
        self.assertEqual(status["mesh_edit"]["target"], source.name)
        self.assertEqual(bpy.context.view_layer.objects.active, source)

    def test_mesh_edit_uv_mismatch_is_a_known_local_failure(self):
        request_id = self.recovered_mesh_edit()
        source = bpy.context.view_layer.objects.active
        mesh = source.data
        status = self.finish_application(self.prepare_mesh_edit(request_id, mesh_policy="UV"))
        self.assertEqual(status["status"], "apply_failed", status)
        self.assertEqual(source.data, mesh)
        self.assertIn("apply_mesh", status["actions"])

    def test_mesh_edit_wrong_part_count_reports_a_paused_failure_without_replay(self):
        request_id = self.recovered_mesh_edit()
        source = bpy.context.view_layer.objects.active
        before = (
            source.data,
            set(bpy.data.objects),
            len(self.calls),
            len(self.paid),
            len(self.downloads),
        )
        status = self.finish_application(self.prepare_mesh_edit(request_id, mesh_policy="PARTS"))
        self.assertEqual(status["status"], "apply_failed", status)
        self.assertTrue(status["delivery_paused"])
        self.assertEqual(
            status["error"],
            "Mesh application stopped; inspect the saved result, source and edit policy",
        )
        saved = self.store.get(request_id)
        for _ in range(3):
            self.runtime.state.model_jobs.poll()
        self.assertEqual(self.store.get(request_id), saved)
        self.assertEqual(
            (
                source.data,
                set(bpy.data.objects),
                len(self.calls),
                len(self.paid),
                len(self.downloads),
            ),
            before,
        )
        self.assertIn("apply_mesh", status["actions"])

    def test_mesh_edit_retexture_mismatch_is_a_known_local_failure(self):
        request_id = self.recovered_mesh_edit()
        source = bpy.context.view_layer.objects.active
        before = source.data, len(self.calls), len(self.paid), len(self.downloads)
        approval = self.prepare_mesh_edit(request_id, mesh_policy="RETEXTURE")
        self.assertEqual(approval["mesh_policy"], "RETEXTURE")
        status = self.finish_application(approval)
        self.assertEqual(status["status"], "apply_failed", status)
        self.assertEqual(
            (source.data, len(self.calls), len(self.paid), len(self.downloads)), before
        )
        self.assertIn("apply_mesh", status["actions"])

    def test_mesh_edit_retexture_shared_approval_preserves_geometry_and_records_success(self):
        request_id = self.recovered_mesh_edit()
        source = bpy.context.view_layer.objects.active
        # Establish exact GLB indexing with the existing explicitly approved remesh.
        self.assertEqual(
            self.finish_application(self.prepare_mesh_edit(request_id))["status"], "applied"
        )
        material = bpy.data.materials.new("Retexture source material")
        source.data.materials.clear()
        source.data.materials.append(material)
        old_mesh = source.data
        geometry = [tuple(vertex.co) for vertex in old_mesh.vertices]
        calls = len(self.calls), len(self.paid), len(self.downloads)
        approval = self.prepare_mesh_edit(request_id, mesh_policy="RETEXTURE")
        self.assertTrue(approval["reuse"])
        status = self.finish_application(approval)
        self.assertEqual(status["status"], "applied", status)
        self.assertEqual(status["mesh_edit"]["policy"], "RETEXTURE")
        self.assertEqual(status["local_applications"][-1]["state"], "applied")
        self.assertEqual([tuple(vertex.co) for vertex in source.data.vertices], geometry)
        self.assertNotEqual(source.data.materials[0], material)
        self.assertEqual(list(old_mesh.materials), [material])
        self.assertEqual((len(self.calls), len(self.paid), len(self.downloads)), calls)
        with self.assertRaises(self.request_error):
            self.tools.apply_result_application(self.import_args(approval))

    def test_retexture_review_keeps_the_selected_faces_and_says_when_no_head_is_found(self):
        request_id = self.recovered_mesh_edit()
        source = bpy.context.view_layer.objects.active
        # A cube is no standing character: the review starts on keeping nothing.
        approval = self.prepare_mesh_edit(request_id, mesh_policy="RETEXTURE")
        self.assertEqual(
            (approval["keep_texture"], approval["kept_faces"], approval["kept_note"]),
            ("NONE", 0, "The whole surface takes the new texture"),
        )
        head = self.prepare_mesh_edit(request_id, mesh_policy="RETEXTURE", keep_texture="HEAD")
        self.assertEqual((head["keep_texture"], head["kept_faces"]), ("HEAD", 0))
        self.assertTrue(head["kept_note"].startswith("No head found on this mesh"))
        for polygon in source.data.polygons:
            polygon.select = polygon.index < 2
        approval = self.prepare_mesh_edit(request_id, mesh_policy="RETEXTURE")
        self.assertEqual((approval["keep_texture"], approval["kept_faces"]), ("SELECTED", 2))
        # Other edits keep no texture.
        remesh = self.prepare_mesh_edit(request_id, mesh_policy="REMESH")
        self.assertEqual(
            (remesh["keep_texture"], remesh["kept_faces"], remesh["kept_note"]), (None, 0, None)
        )
        with self.assertRaises(self.request_error):
            self.prepare_mesh_edit(request_id, mesh_policy="REMESH", keep_texture="HEAD")
        operator = submodule("blender.job_recovery").SCENARIO_OT_apply_saved_mesh
        op, ticket = self.mesh_dialog(request_id, policy="RETEXTURE")
        self.assertEqual((op.keep_texture, ticket.keep_texture), ("SELECTED", "SELECTED"))
        self.assertEqual(op.kept_note, "The selected faces keep their texture (2)")
        op.keep_texture = "NONE"
        operator._sync_options(op)
        ticket = self.runtime.state.model_jobs._application_approvals[op.application_id]
        self.assertEqual(ticket.keep_texture, "NONE")
        self.assertFalse(ticket.kept.kept)
        self.assertEqual(op.kept_note, "The whole surface takes the new texture")

    def mesh_native_history(self, policy, *, keep_original):
        from helpers import parts_glb

        request_id = self.recovered_mesh_edit(parts_glb() if policy == "PARTS" else None)
        source = bpy.context.view_layer.objects.active
        if policy not in {"REMESH", "PARTS"}:
            self.finish_application(self.prepare_mesh_edit(request_id, keep_original=False))
        names = bpy.context.scene.name, source.name
        source["retain_user_value"] = "before application"
        source.location = (0, 0, 0)
        before = [tuple(vertex.co) for vertex in source.data.vertices]
        material = bpy.data.materials.new("History original material")
        source.data.materials.clear()
        source.data.materials.append(material)
        before_materials = [item.name for item in source.data.materials]
        module = submodule("blender.mesh_result_application")
        preferences = bpy.context.preferences.edit
        settings = preferences.use_global_undo, preferences.undo_steps
        preferences.use_global_undo, preferences.undo_steps = True, 32
        try:
            # Exercise real native memfile history in the installed background
            # runner; production enables automatic checkpoints on desktop only.
            with patch.object(module, "_undo_enabled", return_value=True):
                # The fixture is not the source surface: place geometry as given.
                placement = {"mesh_placement": "WORLD"} if policy in {"REMESH", "PARTS"} else {}
                status = self.finish_application(
                    self.prepare_mesh_edit(
                        request_id, mesh_policy=policy, keep_original=keep_original, **placement
                    )
                )
            self.assertEqual(status["status"], "applied", status)
            self.assertTrue(status["mesh_edit"]["undo_available"])
            after = [tuple(vertex.co) for vertex in source.data.vertices]
            after_materials = [item.name for item in source.data.materials]
            original_name = status["mesh_edit"]["original"]
            part_names = status["mesh_edit"]["parts"]
            record = self.store.get(request_id)
            pending = self.prepare_mesh_edit(request_id)
            calls = len(self.calls), len(self.paid), len(self.downloads)
            self.assertEqual(bpy.ops.ed.undo(), {"FINISHED"})
            scene = bpy.data.scenes[names[0]]
            source = bpy.data.objects[names[1]]
            bpy.context.window.scene = scene
            self.assertEqual([tuple(vertex.co) for vertex in source.data.vertices], before)
            self.assertEqual([item.name for item in source.data.materials], before_materials)
            self.assertEqual(source["retain_user_value"], "before application")
            if original_name:
                self.assertNotIn(original_name, bpy.data.objects)
            self.assertTrue(all(name not in bpy.data.objects for name in part_names))
            self.assertEqual(self.store.get(request_id), record)
            self.assertIsNone(self.tools.job_status({"job_id": request_id})["mesh_edit"])
            with self.assertRaises(
                (
                    self.origin_error,
                    self.request_error,
                    submodule("blender.mesh_application").MeshApplicationError,
                )
            ):
                self.tools.apply_result_application(self.import_args(pending))
            self.assertEqual(bpy.ops.ed.redo(), {"FINISHED"})
            source = bpy.data.objects[names[1]]
            self.assertEqual([tuple(vertex.co) for vertex in source.data.vertices], after)
            self.assertEqual([item.name for item in source.data.materials], after_materials)
            if original_name:
                self.assertIn(original_name, bpy.data.objects)
            self.assertTrue(all(bpy.data.objects[name].parent == source for name in part_names))
            self.assertEqual(self.store.get(request_id), record)
            self.assertEqual((len(self.calls), len(self.paid), len(self.downloads)), calls)
            self.assertIsNone(self.tools.job_status({"job_id": request_id})["mesh_edit"])
            self.assertFalse(
                any(scene.name.startswith("Scenario import staging") for scene in bpy.data.scenes)
            )
            self.assertFalse(
                any(obj.name.startswith("Scenario rollback") for obj in bpy.data.objects)
            )
        finally:
            preferences.use_global_undo, preferences.undo_steps = settings

    def test_mesh_native_undo_redo_preserves_job_without_replaying_remesh(self):
        self.mesh_native_history("REMESH", keep_original=False)

    def test_mesh_native_undo_redo_restores_uv_edit_and_original_copy(self):
        self.mesh_native_history("UV", keep_original=True)

    def test_mesh_native_undo_redo_restores_grouped_parts_and_original_copy(self):
        self.mesh_native_history("PARTS", keep_original=True)

    def test_mesh_native_undo_redo_restores_retexture_materials(self):
        self.mesh_native_history("RETEXTURE", keep_original=True)

    def test_mesh_failed_undo_preparation_preserves_source_and_allows_local_review(self):
        request_id = self.recovered_mesh_edit()
        source = bpy.context.view_layer.objects.active
        before = source.data
        module = submodule("blender.mesh_result_application")
        with (
            patch.object(module, "_undo_enabled", return_value=True),
            patch.object(
                module, "_undo_push", side_effect=RuntimeError("fixture unavailable history")
            ),
        ):
            status = self.finish_application(self.prepare_mesh_edit(request_id))
        self.assertEqual(status["status"], "apply_failed", status)
        self.assertEqual(source.data, before)
        self.assertIn("apply_mesh", status["actions"])

    def test_mesh_failed_import_does_not_automatically_undo_latest_user_state(self):
        request_id = self.recovered_mesh_edit()
        source = bpy.context.view_layer.objects.active
        source_name = source.name
        before = source.data
        module = submodule("blender.mesh_result_application")
        preferences = bpy.context.preferences.edit
        settings = preferences.use_global_undo, preferences.undo_steps
        preferences.use_global_undo, preferences.undo_steps = True, 32
        try:
            self.assertEqual(bpy.ops.ed.undo_push(message="Fixture prior state"), {"FINISHED"})
            source["latest_user_edit"] = "must survive failed application"
            with (
                patch.object(module, "_undo_enabled", return_value=True),
                patch.object(
                    module.model_application,
                    "_import",
                    side_effect=RuntimeError("fixture decode failure"),
                ),
            ):
                status = self.finish_application(self.prepare_mesh_edit(request_id))
            self.assertEqual(status["status"], "apply_failed", status)
            self.assertEqual(source.data, before)
            self.assertEqual(source["latest_user_edit"], "must survive failed application")
            record = self.store.get(request_id)
            calls = len(self.calls), len(self.paid), len(self.downloads)
            # Only the user's explicit undo traverses history and retires guards.
            self.assertEqual(bpy.ops.ed.undo(), {"FINISHED"})
            self.assertNotIn("latest_user_edit", bpy.data.objects[source_name])
            self.assertEqual(self.store.get(request_id), record)
            self.assertEqual((len(self.calls), len(self.paid), len(self.downloads)), calls)
        finally:
            preferences.use_global_undo, preferences.undo_steps = settings

    def test_mesh_failed_final_undo_checkpoint_keeps_success_without_replay(self):
        request_id = self.recovered_mesh_edit()
        source = bpy.context.view_layer.objects.active
        module = submodule("blender.mesh_result_application")
        with (
            patch.object(module, "_undo_enabled", return_value=True),
            patch.object(
                module,
                "_undo_push",
                side_effect=[None, RuntimeError("fixture unavailable history")],
            ),
        ):
            status = self.finish_application(self.prepare_mesh_edit(request_id))
        self.assertEqual(status["status"], "applied", status)
        self.assertFalse(status["mesh_edit"]["undo_available"])
        self.assertEqual(len(source.data.vertices), 3)
        self.assertNotIn("retry_receipt", status["actions"])

    def test_mesh_edit_receipt_recovery_saves_success_without_replacement(self):
        request_id = self.recovered_mesh_edit()
        approval = self.prepare_mesh_edit(request_id)
        deferred = self.tools.apply_result_application(self.import_args(approval))
        result = deferred.run()
        store = self.runtime.state.job_store
        transition = store.transition

        def fail_receipt(*args, **kwargs):
            if kwargs.get("state") == self.storemod.JobState.APPLIED:
                raise OSError("synthetic receipt failure")
            return transition(*args, **kwargs)

        with patch.object(store, "transition", side_effect=fail_receipt):
            status = deferred.finish(result)
        self.assertEqual(status["status"], "applying", status)
        self.assertEqual(status["actions"], ("retry_receipt",))
        mesh = bpy.context.view_layer.objects.active.data
        self.assertEqual(status["mesh_edit"]["policy"], "REMESH")
        self.runtime.state.model_jobs.session.invalidate_all()
        self.assertIsNone(self.tools.job_status({"job_id": request_id})["mesh_edit"])
        with patch.object(
            submodule("blender.job_session"),
            "apply_saved_mesh",
            side_effect=AssertionError("repeated"),
        ):
            status = self.recover(request_id, "retry_receipt")
        self.assertEqual(status["status"], "applied", status)
        self.assertIsNone(status["mesh_edit"])
        self.assertEqual(bpy.context.view_layer.objects.active.data, mesh)

    def test_completed_mesh_can_be_reused_for_an_explicit_mesh_edit(self):
        request_id = self.recovered_mesh_edit()
        self.finish_application(self.prepare_model(request_id))
        original = self.store.get(request_id)
        approval = self.prepare_mesh_edit(request_id, mesh_placement="LOCAL")
        self.assertTrue(approval["reuse"])
        status = self.finish_application(approval)
        saved = self.store.get(request_id)
        self.assertEqual(saved.intent, original.intent)
        self.assertEqual(saved.application_origin, original.application_origin)
        self.assertEqual(status["local_applications"][0]["state"], "applied")
        self.assertEqual(status["local_applications"][0]["purpose"], "mesh_edit")
        self.assertEqual(status["mesh_edit"]["target"], bpy.context.view_layer.objects.active.name)
        reopened = self.storemod.JobStore(self.store._path, self.store.scope)
        self.assertEqual(reopened.get(request_id), saved)
        self.finish_application(self.prepare_model(request_id))
        purposes = [item.purpose for item in reopened.get(request_id).local_applications]
        self.assertEqual(purposes, ["mesh_edit", "model"])

    def test_mesh_edit_unknown_outcome_blocks_another_application(self):
        request_id = self.recovered_mesh_edit()
        deferred = self.tools.apply_result_application(
            self.import_args(self.prepare_mesh_edit(request_id))
        )
        result = deferred.run()
        with patch.object(
            submodule("blender.job_session"),
            "apply_saved_mesh",
            side_effect=RuntimeError("uncertain"),
        ):
            status = deferred.finish(result)
        self.assertEqual(status["status"], "applying", status)
        self.assertEqual(status["actions"], ())
        with self.assertRaises(self.request_error):
            self.prepare_mesh_edit(request_id)

    def test_mesh_edit_invalid_keep_original_is_rejected_before_verification(self):
        request_id = self.recovered_mesh_edit()
        before = len(self.calls), len(self.paid), len(self.downloads), self.store.get(request_id)
        with self.assertRaises(
            submodule("blender.mesh_result_application").MeshResultApplicationError
        ):
            self.prepare_mesh_edit(request_id, keep_original=1)
        self.assertEqual(
            (len(self.calls), len(self.paid), len(self.downloads), self.store.get(request_id)),
            before,
        )

    def test_mesh_operator_uses_prepared_approval_and_consumes_it_once(self):
        request_id = self.recovered_mesh_edit()
        approval = self.prepare_mesh_edit(request_id)
        source = bpy.context.view_layer.objects.active
        previous = source.data
        args = self.import_args(approval)
        self.assertEqual(bpy.ops.scenario.apply_saved_mesh(**args), {"FINISHED"})
        jobs = self.runtime.state.model_jobs
        jobs._commands[request_id][1].result(5)
        status = jobs.status(request_id)
        self.assertEqual(status["status"], "applied", status)
        self.assertNotEqual(source.data, previous)
        with self.assertRaisesRegex(RuntimeError, "Mesh edit was not started"):
            bpy.ops.scenario.apply_saved_mesh(**args)

    def test_mesh_edit_target_changed_during_verification_is_not_claimed(self):
        request_id = self.recovered_mesh_edit()
        approval = self.prepare_mesh_edit(request_id)
        source = bpy.context.view_layer.objects.active
        previous = source.data
        before = self.store.get(request_id)
        deferred = self.tools.apply_result_application(self.import_args(approval))
        verified = deferred.run()
        source.data.vertices[0].co.x += 1
        status = deferred.finish(verified)
        self.assertEqual(self.store.get(request_id), before)
        self.assertEqual(status["status"], "ready", status)
        self.assertEqual(source.data, previous)
        self.assertTrue(status["delivery_paused"])
        self.assertIn("Mesh application stopped", status["error"])

    def test_mesh_edit_scene_switch_rejects_a_native_review(self):
        self.assert_mesh_edit_scene_switch_requires_fresh_review("review")

    def test_mesh_edit_scene_switch_rejects_an_mcp_approval_at_admission(self):
        self.assert_mesh_edit_scene_switch_requires_fresh_review("admission")

    def test_mesh_edit_scene_switch_during_verification_is_not_claimed(self):
        self.assert_mesh_edit_scene_switch_requires_fresh_review("verification")

    def assert_mesh_edit_scene_switch_requires_fresh_review(self, phase):
        request_id = self.recovered_mesh_edit()
        scene, source = bpy.context.scene, bpy.context.view_layer.objects.active
        mesh, original = source.data, self.store.get(request_id)
        jobs = self.runtime.state.model_jobs
        directory = jobs.session._coordinator._results._directory(original, create=False)
        files = sorted(directory.iterdir())
        other_scene = bpy.data.scenes.new("Unapproved mesh edit scene")
        try:
            if phase == "review":
                # The dialog's own review, then its OK after the window shows another scene.
                operator = submodule("blender.job_recovery").SCENARIO_OT_apply_saved_mesh
                context = SimpleNamespace(
                    scene=scene,
                    view_layer=bpy.context.view_layer,
                    window_manager=SimpleNamespace(
                        invoke_props_dialog=Mock(return_value={"RUNNING_MODAL"})
                    ),
                )
                op = SimpleNamespace(
                    context_id=self.runtime.state.job_context_id,
                    request_id=request_id,
                    expected_revision=original.revision,
                    asset_id="result-image",
                    policy="REMESH",
                    placement="WORLD",
                    keep_original=True,
                    original_source=False,
                    properties=SimpleNamespace(is_property_set=lambda name: name == "policy"),
                    report=Mock(),
                )
                op._sync_options = lambda: operator._sync_options(op)
                op.cancel = lambda context: operator.cancel(op, context)
                self.assertEqual(operator.invoke(op, context, None), {"RUNNING_MODAL"})
                approval = {"context_id": op.context_id, "application_id": op.application_id}
            else:
                approval = self.prepare_mesh_edit(request_id)
            objects = set(bpy.data.objects)
            requests = len(self.calls), len(self.paid), len(self.downloads)
            if phase == "verification":
                deferred = self.tools.apply_result_application(self.import_args(approval))
                verified = deferred.run()
            bpy.context.window.scene = other_scene
            if phase == "review":
                self.assertEqual(operator.execute(op, context), {"CANCELLED"})
                op.report.assert_called_once()
            elif phase == "admission":
                with self.assertRaises(submodule("blender.mesh_application").MeshApplicationError):
                    self.tools.apply_result_application(self.import_args(approval))
            else:
                status = deferred.finish(verified)
                self.assertEqual(status["status"], "ready", status)
                self.assertTrue(status["delivery_paused"])
                self.assertTrue(status["error"])
                self.assertFalse(status["local_applications"])
            self.assertFalse(jobs._application_approvals)
            self.assertFalse(jobs._commands)
            self.assertEqual(self.store.get(request_id), original)
            self.assertEqual(source.data, mesh)
            self.assertEqual(set(bpy.data.objects), objects)
            self.assertFalse(tuple(other_scene.objects))
            self.assertEqual(sorted(directory.iterdir()), files)
            self.assertEqual((len(self.calls), len(self.paid), len(self.downloads)), requests)
            bpy.context.window.scene = scene
            with self.assertRaises(self.request_error):
                self.tools.apply_result_application(self.import_args(approval))
            status = self.finish_application(self.prepare_mesh_edit(request_id))
            self.assertEqual(status["status"], "applied", status)
            self.assertNotEqual(source.data, mesh)
            self.assertEqual((len(self.calls), len(self.paid), len(self.downloads)), requests)
        finally:
            bpy.context.window.scene = scene
            bpy.data.scenes.remove(other_scene)

    def test_file_load_retires_mesh_edit_review_and_keeps_job_for_a_fresh_one(self):
        request_id = self.recovered_mesh_edit()
        source = bpy.context.view_layer.objects.active
        name, geometry = source.name, [tuple(vertex.co) for vertex in source.data.vertices]
        approval = self.prepare_mesh_edit(request_id)
        original = self.store.get(request_id)
        requests = len(self.calls), len(self.paid), len(self.downloads)
        path = self.runtime.paths().state_dir / "mesh-edit-review.blend"
        bpy.ops.wm.save_as_mainfile(filepath=str(path))
        bpy.ops.wm.open_mainfile(filepath=str(path))
        # The loaded file has a same-named, unchanged mesh; nothing rebinds to it.
        reloaded = bpy.data.objects[name]
        with self.assertRaises(self.request_error):
            self.tools.apply_result_application(self.import_args(approval))
        # That first use retired the deactivated session; its approval has no new owner.
        current = dict(approval, context_id=self.runtime.state.job_context_id)
        self.assertNotEqual(current["context_id"], approval["context_id"])
        with self.assertRaises(self.request_error):
            self.tools.apply_result_application(self.import_args(current))
        self.assertEqual(self.store.get(request_id), original)
        self.assertEqual([tuple(vertex.co) for vertex in reloaded.data.vertices], geometry)
        bpy.context.view_layer.objects.active = reloaded
        status = self.finish_application(self.prepare_mesh_edit(request_id))
        self.assertEqual(status["status"], "applied", status)
        self.assertEqual(status["mesh_edit"]["target"], name)
        self.assertEqual(len(reloaded.data.vertices), 3)
        self.assertEqual((len(self.calls), len(self.paid), len(self.downloads)), requests)

    def captured_mesh_upload(self, *, live=False, objects=None):
        session = self.runtime.ensure_job_session()
        origin = session.capture(bpy.context.scene, bpy.context.object)
        source_types = submodule("core.jobs.mesh_source")
        uploads = submodule("core.jobs.upload_store")
        source = source_types.MeshSource(
            "a" * 64,
            (
                source_types.MeshSourceObject(
                    origin.target_id,
                    "b" * 64,
                    tuple(tuple(row) for row in bpy.context.object.matrix_world),
                ),
            ),
        )
        size, digest = 11, "a" * 64
        if live:
            with tempfile.TemporaryDirectory(dir=bpy.utils.resource_path("USER")) as directory:
                path = Path(directory) / "source.glb"
                origin, source = submodule("blender.mesh_provenance").export_with_source(
                    bpy.context, objects or (bpy.context.object,), path, session
                )
                size, digest = path.stat().st_size, source.file_sha256
        store = session._coordinator._uploads._store
        record = store.create(
            uploads.UploadIntent(
                "captured-mesh",
                store.scope,
                origin,
                "3d",
                "source.glb",
                "model/gltf-binary",
                size,
                digest,
                size,
                (digest,),
                source,
            )
        )

        def advance(state, **changes):
            nonlocal record
            record = store.transition(
                record.intent.request_id, expected_revision=record.revision, state=state, **changes
            )

        advance(uploads.UploadState.INITIALIZING)
        advance(uploads.UploadState.UPLOADING, upload_id="remote-upload")
        record = store.claim_part(record.intent.request_id, expected_revision=record.revision)
        record = store.record_part(
            record.intent.request_id,
            uploads.UploadedPart(1, size, digest),
            expected_revision=record.revision,
        )
        advance(uploads.UploadState.FINALIZING)
        advance(uploads.UploadState.PROCESSING)
        advance(uploads.UploadState.IMPORTED, asset_id="uploaded-mesh")
        return record

    def test_ui_and_mcp_persist_same_captured_mesh_binding_without_sending_it(self):
        self.configure_ui_lane("edit3d")
        upload = self.captured_mesh_upload()
        self.ui_quote("edit3d")
        self.assertEqual(bpy.ops.scenario.generate(lane="edit3d"), {"FINISHED"})
        self.settle()
        ui = self.store.records()[0]
        self.assertEqual(ui.state, self.storemod.JobState.REMOTE)
        self.assertEqual(ui.intent.mesh_sources[0].mesh_source, upload.intent.mesh_source)
        self.assertEqual(ui.intent.mesh_sources[0].origin, upload.intent.origin)
        args = {
            "lane": "edit3d",
            "model_id": self.model["id"],
            "parameters": {"prompt": "a teapot", "mesh": "uploaded-mesh"},
        }
        deferred = self.tools.estimate_cost(args)
        quote = deferred.finish(deferred.run())
        self.assertEqual(
            quote["mesh_sources"], [asdict(source) for source in ui.intent.mesh_sources]
        )
        result = self.tools.generate(
            dict(args, quote_id=quote["quote_id"], approved_cost=quote["cu_cost_exact"])
        )
        self.settle()
        saved = self.store.get(result["local_id"])
        self.assertEqual(saved.intent.mesh_sources, ui.intent.mesh_sources)
        status = self.tools.job_status({"job_id": result["local_id"]})
        self.assertEqual(status["mesh_sources"], quote["mesh_sources"])
        self.assertEqual(len(self.paid), 2)
        self.assertEqual(self.paid[0].content, self.paid[1].content)
        self.assertNotIn("mesh_sources", json.loads(self.paid[0].content))
        self.runtime.state.reset()
        self.assertEqual(
            self.runtime.ensure_job_store().get(result["local_id"]).intent.mesh_sources,
            saved.intent.mesh_sources,
        )

    def captured_source_result(
        self, body=None, *, source_geometry=None, scale=(1, 1, 1), rigged=False
    ):
        from helpers import FIXTURES, skin_to_new_rig

        self.configure_ui_lane("edit3d")
        source = bpy.context.object
        if source_geometry is not None:
            data = bpy.data.meshes.new("Captured source geometry")
            data.from_pydata(source_geometry, [], [(0, 1, 2)])
            data.update()
            source.data = data
        source.scale = scale
        if rigged:
            skin_to_new_rig(bpy.context.scene, source)
        bpy.context.view_layer.update()
        self.captured_mesh_upload(live=True)
        self.result_bytes = (
            body if body is not None else (FIXTURES / "synthetic/static-triangle.glb").read_bytes()
        )
        self.result_media_type, self.remote_status = "model/gltf-binary", "success"
        self.ui_quote("edit3d")
        result = self.generation.submit_generation(bpy.context, "edit3d")
        self.deliver_results()
        self.assertEqual(self.store.get(result.local_id).state, self.storemod.JobState.READY)
        return result.local_id, source

    def captured_source_dialog(self, source_scale, selected_scale, placement):
        request_id, source = self.captured_source_result(scale=source_scale)
        bpy.ops.mesh.primitive_cube_add(location=(9, 0, 0))
        selected = bpy.context.object
        selected.scale = selected_scale
        before = self.store.get(request_id)
        requests = len(self.calls), len(self.paid), len(self.downloads)
        objects = set(bpy.data.objects)
        meshes = source.data, selected.data
        if placement == "LOCAL":
            with self.assertRaises(
                (submodule("blender.mesh_application").MeshApplicationError, self.request_error)
            ):
                self.prepare_mesh_edit(request_id, purpose="mesh_source", mesh_placement="WORLD")
        dialog = Mock(return_value={"RUNNING_MODAL"})
        context = SimpleNamespace(
            scene=bpy.context.scene,
            view_layer=bpy.context.view_layer,
            window_manager=SimpleNamespace(invoke_props_dialog=dialog),
        )
        op = SimpleNamespace(
            context_id=self.runtime.state.job_context_id,
            request_id=request_id,
            expected_revision=before.revision,
            asset_id="result-image",
            policy="REMESH",
            placement="WORLD",
            keep_original=True,
            original_source=True,
            properties=SimpleNamespace(is_property_set=lambda name: False),
            report=Mock(),
        )
        operator = submodule("blender.job_recovery").SCENARIO_OT_apply_saved_mesh
        self.assertEqual(operator.invoke(op, context, None), {"RUNNING_MODAL"})
        dialog.assert_called_once_with(op, width=580)
        op.report.assert_not_called()
        jobs = self.runtime.state.model_jobs
        ticket = jobs._application_approvals[op.application_id]
        self.assertIs(ticket.target.obj, source)
        self.assertEqual((op.placement, ticket.placement), (placement, placement))
        self.assertEqual(op.local_placement_required, placement == "LOCAL")
        self.assertEqual(op.target_name, source.name)
        operator.cancel(op, context)
        self.assertFalse(jobs._application_approvals)
        self.assertFalse(jobs._commands)
        self.assertEqual(self.store.get(request_id), before)
        self.assertEqual((len(self.calls), len(self.paid), len(self.downloads)), requests)
        self.assertEqual(set(bpy.data.objects), objects)
        self.assertEqual((source.data, selected.data), meshes)
        self.assertIs(bpy.context.object, selected)

    def test_captured_mirrored_source_dialog_ignores_positive_selected_transform(self):
        self.captured_source_dialog((-1, 2, 1), (1, 1, 1), "LOCAL")

    def test_captured_zero_scale_dialog_ignores_positive_selected_transform(self):
        self.captured_source_dialog((0, 1, 1), (1, 1, 1), "LOCAL")

    def test_captured_positive_source_dialog_ignores_mirrored_selected_transform(self):
        self.captured_source_dialog((1, 2, 1), (-1, 1, 1), "WORLD")

    def captured_rig_result(self, *, rigged=False):
        return self.captured_source_result(
            animated_glb(morph=False),
            source_geometry=[(0, 0, 0), (1, 0, 0), (0, 0, 1)],
            rigged=rigged,
        )

    def test_captured_rig_uses_original_source_and_native_history_without_new_spending(self):
        request_id, source = self.captured_rig_result()
        source_name = source.name
        bpy.ops.mesh.primitive_cube_add(location=(9, 0, 0))
        other_name = bpy.context.object.name
        calls = len(self.calls), len(self.paid), len(self.downloads)
        approval = self.prepare_mesh_edit(request_id, purpose="mesh_source", mesh_policy="RIG")
        self.assertEqual(approval["target"], source_name)
        module = submodule("blender.mesh_result_application")
        prefs = bpy.context.preferences.edit
        settings = prefs.use_global_undo, prefs.undo_steps
        prefs.use_global_undo, prefs.undo_steps = True, 32
        try:
            with patch.object(module, "_undo_enabled", return_value=True):
                status = self.finish_application(approval)
            self.assertEqual(status["status"], "applied", status)
            rig_name = status["mesh_edit"]["rig"]
            self.assertEqual(source.modifiers[0].object.name, rig_name)
            self.assertEqual(bpy.context.object.name, other_name)
            self.assertEqual(bpy.ops.ed.undo(), {"FINISHED"})
            source = bpy.data.objects[source_name]
            self.assertFalse(source.modifiers)
            self.assertFalse(source.vertex_groups)
            self.assertNotIn(rig_name, bpy.data.objects)
            self.assertIsNone(self.tools.job_status({"job_id": request_id})["mesh_edit"])
            self.assertEqual(bpy.ops.ed.redo(), {"FINISHED"})
            self.assertEqual(bpy.data.objects[source_name].modifiers[0].object.name, rig_name)
            self.assertEqual(self.store.get(request_id).state, self.storemod.JobState.APPLIED)
            self.assertEqual((len(self.calls), len(self.paid), len(self.downloads)), calls)
        finally:
            prefs.use_global_undo, prefs.undo_steps = settings

    def test_native_rig_command_uses_the_shared_captured_source_approval(self):
        request_id, source = self.captured_rig_result()
        approval = self.prepare_mesh_edit(request_id, purpose="mesh_source", mesh_policy="RIG")
        args = self.import_args(approval)
        args.update(
            request_id=request_id,
            expected_revision=approval["revision"],
            asset_id=approval["asset_id"],
            original_source=True,
            policy="RIG",
        )
        before = len(self.calls), len(self.paid)
        self.assertEqual(bpy.ops.scenario.apply_saved_mesh(**args), {"FINISHED"})
        self.deliver_results()
        self.assertEqual(self.store.get(request_id).state, self.storemod.JobState.APPLIED)
        self.assertEqual(source.modifiers[0].type, "ARMATURE")
        self.assertEqual((len(self.calls), len(self.paid)), before)

    def test_rig_receipt_retry_does_not_attach_another_armature(self):
        request_id, source = self.captured_rig_result()
        approval = self.prepare_mesh_edit(request_id, purpose="mesh_source", mesh_policy="RIG")
        deferred = self.tools.apply_result_application(self.import_args(approval))
        result = deferred.run()
        owner = self.runtime.state.model_jobs
        transition = owner.store.transition

        def fail(*args, **kwargs):
            if kwargs.get("state") == self.storemod.JobState.APPLIED:
                raise OSError("synthetic rig receipt persistence failure")
            return transition(*args, **kwargs)

        with patch.object(owner.store, "transition", side_effect=fail):
            status = deferred.finish(result)
        self.assertEqual(status["status"], "applying", status)
        rig = source.modifiers[0].object
        before = len(self.calls), len(self.paid), set(bpy.data.armatures)
        with patch.object(
            submodule("blender.mesh_result_application"),
            "apply_saved_mesh",
            side_effect=AssertionError("Repeated rig application"),
        ):
            status = self.tools.recover_local_job(self.recovery_args(request_id, "retry_receipt"))
        self.assertEqual(status["status"], "applied", status)
        self.assertEqual(source.modifiers[0].object, rig)
        self.assertEqual((len(self.calls), len(self.paid), set(bpy.data.armatures)), before)

    def test_captured_rigged_source_replaces_skin_with_native_history(self):
        request_id, source = self.captured_rig_result(rigged=True)
        source_name, old_rig = source.name, source.modifiers[0].object
        old_skin = ("Old skin", old_rig.name, ("Old bone",))

        def skin(obj):
            modifier = obj.modifiers[0]
            return modifier.name, modifier.object.name, tuple(g.name for g in obj.vertex_groups)

        self.assertTrue(self.runtime.ensure_job_session()._mesh_sources)
        calls = len(self.calls), len(self.paid), len(self.downloads)
        approval = self.prepare_mesh_edit(request_id, purpose="mesh_source", mesh_policy="RIG")
        self.assertEqual((approval["target"], approval["mesh_policy"]), (source_name, "RIG"))
        module = submodule("blender.mesh_result_application")
        prefs = bpy.context.preferences.edit
        settings = prefs.use_global_undo, prefs.undo_steps
        prefs.use_global_undo, prefs.undo_steps = True, 32
        try:
            with patch.object(module, "_undo_enabled", return_value=True):
                status = self.finish_application(approval)
            self.assertEqual(status["status"], "applied", status)
            rig_name, original_name = status["mesh_edit"]["rig"], status["mesh_edit"]["original"]
            self.assertEqual(len(source.modifiers), 1)
            self.assertEqual(skin(source)[:2], ("Blender Master Rig", rig_name))
            self.assertNotIn("Old bone", source.vertex_groups)
            self.assertEqual(skin(bpy.data.objects[original_name]), old_skin)
            self.assertEqual(source.parent, old_rig)
            self.assertEqual(bpy.ops.ed.undo(), {"FINISHED"})
            source = bpy.data.objects[source_name]
            self.assertEqual((len(source.modifiers), skin(source)), (1, old_skin))
            self.assertNotIn(rig_name, bpy.data.objects)
            self.assertNotIn(original_name, bpy.data.objects)
            self.assertEqual(bpy.ops.ed.redo(), {"FINISHED"})
            source = bpy.data.objects[source_name]
            self.assertEqual(skin(source)[:2], ("Blender Master Rig", rig_name))
            self.assertEqual(skin(bpy.data.objects[original_name]), old_skin)
            self.assertEqual(self.store.get(request_id).state, self.storemod.JobState.APPLIED)
            self.assertEqual((len(self.calls), len(self.paid), len(self.downloads)), calls)
        finally:
            prefs.use_global_undo, prefs.undo_steps = settings

    def test_rigged_source_review_starts_on_rig_and_static_policies_fail_closed(self):
        request_id, source = self.captured_rig_result(rigged=True)
        old_rig, before = source.modifiers[0].object, self.store.get(request_id)
        errors = (submodule("blender.mesh_result_application").MeshResultApplicationError,)
        for purpose, policy in (("mesh_source", "REMESH"), ("mesh_edit", "UV")):
            with self.subTest(purpose=purpose, policy=policy), self.assertRaises(errors):
                self.prepare_mesh_edit(request_id, purpose=purpose, mesh_policy=policy)
        # Without a requested policy, a skinned source starts on RIG, its only policy.
        for purpose in ("mesh_source", "mesh_edit"):
            approval = self.prepare_mesh_edit(request_id, purpose=purpose)
            self.assertEqual(
                (approval["mesh_policy"], approval["mesh_policy_source"]), ("RIG", "rigged_source")
            )
        explicit = self.prepare_mesh_edit(request_id, purpose="mesh_source", mesh_policy="RIG")
        self.assertEqual(explicit["mesh_policy_source"], "requested")
        op, ticket = self.mesh_dialog(request_id, original_source=True)
        operator = submodule("blender.job_recovery").SCENARIO_OT_apply_saved_mesh
        self.assertEqual((op.policy, op.source_rigged), ("RIG", True))
        self.assertEqual((ticket.policy, ticket.policy_source), ("RIG", "rigged_source"))
        self.assertEqual(
            op.policy_note, "This mesh already has a rig, so the edit starts on Attach rig."
        )
        op._sync_options = lambda: operator._sync_options(op)
        op.policy = "REMESH"
        self.assertTrue(operator.check(op, None))
        self.assertEqual(
            op.review_error, "This mesh has a rig: choose Attach rig or Apply animation"
        )
        op.policy = "RIG"
        operator.check(op, None)
        self.assertEqual(op.review_error, "")
        op.layout = Mock()
        operator.draw(op, None)
        texts = [call.kwargs.get("text") for call in op.layout.label.call_args_list]
        self.assertIn(
            "Replace this mesh's skin; the old rig stays, and Keep original uses it.", texts
        )
        self.assertEqual(self.store.get(request_id), before)
        self.assertIs(source.modifiers[0].object, old_rig)

    def test_rigged_source_review_keeps_the_rigging_task_as_its_policy_source(self):
        self.model["id"] = "model_meshy-rigging"
        request_id, _ = self.captured_rig_result(rigged=True)
        approval = self.prepare_mesh_edit(request_id, purpose="mesh_source")
        self.assertEqual(
            (approval["mesh_policy"], approval["mesh_policy_source"], approval["edit3d_task"]),
            ("RIG", "edit3d_task", "RIG"),
        )

    def captured_clip_result(self):
        from helpers import clip_glb

        # One rotating clip for the one-bone rig that skin_to_new_rig builds. The
        # returned bone leans 6.8 degrees toward X: with Blender's zero roll, a 9.7
        # degree rest rotation.
        bone = ("Old bone", None, (0, 0, 0), (0.12, 0, 1))
        body = clip_glb((bone,), clips=(1.0,), location=False)
        return self.captured_source_result(
            body, source_geometry=[(0, 0, 0), (1, 0, 0), (0, 0, 1)], rigged=True
        )

    def test_captured_rigged_source_applies_clips_with_native_history(self):
        request_id, source = self.captured_clip_result()
        source_name, rig = source.name, source.modifiers[0].object
        rig_name, objects = rig.name, set(bpy.data.objects)
        calls = len(self.calls), len(self.paid), len(self.downloads)
        # Application plays the clip at full influence, replacing; undo restores these.
        data = rig.animation_data_create()
        data.action_influence, data.action_blend_type = 0.0, "ADD"
        approval = self.prepare_mesh_edit(request_id, purpose="mesh_source", mesh_policy="ANIMATE")
        self.assertEqual((approval["target"], approval["mesh_policy"]), (source_name, "ANIMATE"))
        module = submodule("blender.mesh_result_application")
        prefs = bpy.context.preferences.edit
        settings = prefs.use_global_undo, prefs.undo_steps
        prefs.use_global_undo, prefs.undo_steps = True, 32
        try:
            with patch.object(module, "_undo_enabled", return_value=True):
                status = self.finish_application(approval)
            self.assertEqual(status["status"], "applied", status)
            edit = status["mesh_edit"]
            self.assertEqual(
                (edit["policy"], edit["rig"], edit["original"]), ("ANIMATE", rig_name, None)
            )
            clip = edit["clips"][0]
            data = rig.animation_data
            self.assertEqual(data.action.name, clip)
            self.assertEqual((data.action_influence, data.action_blend_type), (1.0, "REPLACE"))
            self.assertEqual(edit["rest_correction_deg"], 9.7)
            self.assertFalse(edit["frame_rate_mismatch"])
            view = self.runtime.state.model_jobs.views[request_id]
            rows = [item.label for item in submodule("blender.job_recovery").result_actions(view)]
            self.assertIn("Clips adjusted to this rig's rest pose by up to 9.7°", rows)
            self.assertEqual(set(bpy.data.objects), objects)
            self.assertEqual(source.modifiers[0].object, rig)
            self.assertEqual(bpy.ops.ed.undo(), {"FINISHED"})
            data = bpy.data.objects[rig_name].animation_data
            self.assertIsNone(data.action)
            self.assertEqual((data.action_influence, data.action_blend_type), (0.0, "ADD"))
            self.assertNotIn(clip, bpy.data.actions)
            self.assertIsNone(self.tools.job_status({"job_id": request_id})["mesh_edit"])
            self.assertEqual(bpy.ops.ed.redo(), {"FINISHED"})
            rig = bpy.data.objects[rig_name]
            self.assertEqual(rig.animation_data.action.name, clip)
            self.assertEqual(rig.animation_data.action_influence, 1.0)
            self.assertEqual(bpy.data.objects[source_name].modifiers[0].object, rig)
            self.assertEqual(self.store.get(request_id).state, self.storemod.JobState.APPLIED)
            self.assertEqual((len(self.calls), len(self.paid), len(self.downloads)), calls)
        finally:
            prefs.use_global_undo, prefs.undo_steps = settings

    def test_a_refused_clip_says_the_rig_is_unchanged_and_what_to_do_next(self):
        request_id, source = self.captured_clip_result()
        rig = source.modifiers[0].object
        rig.pose.bones[0].constraints.new("COPY_ROTATION")
        approval = self.prepare_mesh_edit(request_id, purpose="mesh_source", mesh_policy="ANIMATE")
        status = self.finish_application(approval)
        self.assertEqual(status["status"], "apply_failed", status)
        self.assertEqual(
            status["error"],
            "Animation not applied; the rig is unchanged. Constraints or drivers move the "
            "animated bones: remove or mute them, then apply the animation again",
        )
        self.assertIsNone(rig.animation_data and rig.animation_data.action)

    def test_clips_at_another_frame_rate_are_reported_in_status_and_the_job_row(self):
        request_id, _ = self.captured_clip_result()
        approval = self.prepare_mesh_edit(request_id, purpose="mesh_source", mesh_policy="ANIMATE")
        # A GLB keeps scene timing; stand in for an FBX staged at another rate.
        model = submodule("blender.model_application")
        with patch.object(model, "frame_rate_mismatch", return_value=True):
            status = self.finish_application(approval)
        self.assertEqual(status["status"], "applied", status)
        self.assertTrue(status["mesh_edit"]["frame_rate_mismatch"])
        view = self.runtime.state.model_jobs.views[request_id]
        rows = [item.label for item in submodule("blender.job_recovery").result_actions(view)]
        self.assertIn("Clips keep the file's frame rate, which differs from the scene's", rows)

    def test_native_animate_review_shares_the_guarded_command(self):
        request_id, source = self.captured_clip_result()
        rig, before = source.modifiers[0].object, self.store.get(request_id)
        operator = submodule("blender.job_recovery").SCENARIO_OT_apply_saved_mesh
        # A requested ANIMATE review stays on ANIMATE for a skinned source.
        op, ticket = self.mesh_dialog(request_id, original_source=True, policy="ANIMATE")
        self.assertEqual(
            (op.policy, ticket.policy, ticket.policy_source), ("ANIMATE",) * 2 + ("requested",)
        )
        op._sync_options = lambda: operator._sync_options(op)
        op.policy = "UV"
        operator.check(op, None)
        self.assertEqual(
            op.review_error, "This mesh has a rig: choose Attach rig or Apply animation"
        )
        op.policy = "ANIMATE"
        operator.check(op, None)
        self.assertEqual(op.review_error, "")
        op.layout = Mock()
        operator.draw(op, None)
        texts = [call.kwargs.get("text") for call in op.layout.label.call_args_list]
        self.assertIn("Add the returned clips to this mesh's rig; keep its mesh and skin.", texts)
        props = [call.args[1] for call in op.layout.prop.call_args_list]
        self.assertEqual(props, ["policy"])
        operator.cancel(op, None)
        self.assertEqual(self.store.get(request_id), before)
        approval = self.prepare_mesh_edit(request_id, purpose="mesh_source", mesh_policy="ANIMATE")
        args = self.import_args(approval)
        args.update(
            request_id=request_id,
            expected_revision=approval["revision"],
            asset_id=approval["asset_id"],
            original_source=True,
            policy="ANIMATE",
        )
        calls = len(self.calls), len(self.paid)
        self.assertEqual(bpy.ops.scenario.apply_saved_mesh(**args), {"FINISHED"})
        self.deliver_results()
        self.assertEqual(self.store.get(request_id).state, self.storemod.JobState.APPLIED)
        self.assertTrue(rig.animation_data.action.name.startswith(rig.name))
        self.assertEqual((len(self.calls), len(self.paid)), calls)

    def test_animate_job_review_starts_on_animate_for_a_skinned_source(self):
        self.model["id"] = "model_meshy-animation"
        request_id, source = self.captured_clip_result()
        before = self.store.get(request_id)
        for purpose in ("mesh_source", "mesh_edit"):
            approval = self.prepare_mesh_edit(request_id, purpose=purpose)
            self.assertEqual(
                (approval["mesh_policy"], approval["mesh_policy_source"], approval["edit3d_task"]),
                ("ANIMATE", "edit3d_task", "ANIMATE"),
            )
        op, ticket = self.mesh_dialog(request_id, original_source=True)
        self.assertEqual((op.policy, ticket.policy_source), ("ANIMATE", "edit3d_task"))
        self.assertEqual(op.policy_note, "Default edit follows this job's Animate task.")
        self.assertEqual(self.store.get(request_id), before)
        self.assertIsNone(source.modifiers[0].object.animation_data)

    def test_animate_ignores_coordinates_for_a_mirrored_source(self):
        # Clips are pose data: a mirrored source needs no result-to-source mapping.
        request_id, source = self.captured_clip_result()
        source.scale.x = -1
        bpy.context.view_layer.objects.active = source
        bpy.context.view_layer.update()
        approval = self.prepare_mesh_edit(request_id, purpose="mesh_edit", mesh_policy="ANIMATE")
        self.assertEqual(approval["mesh_policy"], "ANIMATE")
        self.assertEqual(approval["target"], source.name)

    def test_animate_ignores_a_requested_fit(self):
        # Like the dialog, a fit request leaves ANIMATE on unused scene coordinates.
        self.model["id"] = "model_meshy-animation"
        request_id, _ = self.captured_clip_result()
        for options in ({}, {"mesh_policy": "ANIMATE"}):
            with self.subTest(**options):
                approval = self.prepare_mesh_edit(
                    request_id, purpose="mesh_source", mesh_placement="FIT", **options
                )
                self.assertEqual(
                    (approval["mesh_policy"], approval["mesh_placement"], approval["fit_bases"]),
                    ("ANIMATE", "WORLD", None),
                )
                identity = [[float(row == column) for column in range(4)] for row in range(4)]
                self.assertEqual(approval["result_to_source"], identity)
        status = self.finish_application(approval)
        self.assertEqual(status["status"], "applied", status)
        self.assertEqual(status["mesh_edit"]["policy"], "ANIMATE")

    def test_animate_on_unskinned_source_is_rejected_by_mcp_and_native_review(self):
        request_id, source = self.captured_source_result()
        before = self.store.get(request_id)
        errors = (submodule("blender.mesh_result_application").MeshResultApplicationError,)
        for purpose in ("mesh_source", "mesh_edit"):
            with self.subTest(purpose=purpose), self.assertRaises(errors):
                self.prepare_mesh_edit(request_id, purpose=purpose, mesh_policy="ANIMATE")
        operator = submodule("blender.job_recovery").SCENARIO_OT_apply_saved_mesh
        op, _ = self.mesh_dialog(request_id, original_source=True)
        op._sync_options = lambda: operator._sync_options(op)
        op.policy = "ANIMATE"
        operator.check(op, None)
        self.assertEqual(op.review_error, "Apply animation needs a mesh skinned to an armature")
        self.assertEqual(self.store.get(request_id), before)
        self.assertFalse(source.modifiers)

    def test_captured_parts_apply_preserves_other_selection_and_records_no_new_spending(self):
        from helpers import parts_glb

        request_id, source = self.captured_source_result(parts_glb())
        original = source.data
        bpy.ops.mesh.primitive_cube_add(location=(9, 0, 0))
        other = bpy.context.object
        other_mesh = other.data
        calls = len(self.calls), len(self.paid), len(self.downloads)
        approval = self.prepare_mesh_edit(
            request_id, purpose="mesh_source", mesh_policy="PARTS", mesh_placement="WORLD"
        )
        self.assertEqual(approval["target"], source.name)
        self.assertEqual(approval["mesh_policy"], "PARTS")
        status = self.finish_application(approval)
        self.assertEqual(status["status"], "applied", status)
        self.assertEqual(len(source.data.vertices), 0)
        self.assertEqual(len(status["mesh_edit"]["parts"]), 2)
        self.assertTrue(
            all(bpy.data.objects[name].parent == source for name in status["mesh_edit"]["parts"])
        )
        self.assertEqual(bpy.data.objects[status["mesh_edit"]["original"]].data, original)
        self.assertEqual(bpy.context.object, other)
        self.assertEqual(other.data, other_mesh)
        self.assertEqual((len(self.calls), len(self.paid), len(self.downloads)), calls)
        with self.assertRaises(self.request_error):
            self.tools.apply_result_application(self.import_args(approval))

    def test_captured_source_review_ignores_selection_and_preserves_original(self):
        request_id, source = self.captured_source_result()
        previous = source.data
        bpy.ops.mesh.primitive_cube_add(location=(9, 0, 0))
        other = bpy.context.object
        other_data = other.data
        before = len(self.calls), len(self.paid), len(self.downloads)
        approval = self.prepare_mesh_edit(request_id, purpose="mesh_source")
        self.assertEqual(approval["target"], source.name)
        self.assertIn(
            "apply_mesh_source", self.runtime.state.model_jobs.actions(self.store.get(request_id))
        )
        status = self.finish_application(approval)
        self.assertEqual(status["status"], "applied", status)
        self.assertEqual(len(source.data.vertices), 3)
        self.assertEqual(other.data, other_data)
        self.assertEqual(bpy.context.object, other)
        original = bpy.data.objects[status["mesh_edit"]["original"]]
        self.assertEqual(len(original.data.vertices), len(previous.vertices))
        self.assertEqual((len(self.calls), len(self.paid), len(self.downloads)), before)
        with self.assertRaises(submodule("blender.mesh_application").MeshApplicationError):
            self.prepare_mesh_edit(request_id, purpose="mesh_source")

    def test_captured_source_rejects_geometry_edit_before_review(self):
        request_id, source = self.captured_source_result()
        before = self.store.get(request_id)
        source.data.vertices[0].co.x += 1
        with self.assertRaises(submodule("blender.mesh_application").MeshApplicationError):
            self.prepare_mesh_edit(request_id, purpose="mesh_source")
        self.assertEqual(self.store.get(request_id), before)

    def test_captured_source_rejects_deleted_object_with_same_name(self):
        request_id, source = self.captured_source_result()
        name = source.name
        bpy.data.objects.remove(source, do_unlink=True)
        bpy.ops.mesh.primitive_cube_add()
        bpy.context.object.name = name
        with self.assertRaises(submodule("blender.mesh_application").MeshApplicationError):
            self.prepare_mesh_edit(request_id, purpose="mesh_source")
        self.assertEqual(self.store.get(request_id).state, self.storemod.JobState.READY)

    def test_captured_source_rejects_history_reset_and_restart_but_allows_manual_review(self):
        request_id, source = self.captured_source_result()
        session = self.runtime.state.model_jobs.session
        submodule("blender.job_session")._history_pre(None)
        self.assertEqual(session._mesh_sources, {})
        with self.assertRaises(self.origin_error):
            self.prepare_mesh_edit(request_id, purpose="mesh_source")
        self.runtime.state.reset()
        self.runtime.inspect_model_jobs()
        with self.assertRaises(self.origin_error):
            self.prepare_mesh_edit(request_id, purpose="mesh_source")
        approval = self.prepare_mesh_edit(request_id)
        self.assertEqual(approval["target"], source.name)
        self.assertEqual(self.store.get(request_id).state, self.storemod.JobState.READY)

    def test_captured_source_changed_during_verification_keeps_job_ready(self):
        request_id, source = self.captured_source_result()
        approval = self.prepare_mesh_edit(request_id, purpose="mesh_source")
        before, mesh = self.store.get(request_id), source.data
        deferred = self.tools.apply_result_application(self.import_args(approval))
        verified = deferred.run()
        source.location.x += 1
        status = deferred.finish(verified)
        self.assertEqual(self.store.get(request_id), before)
        self.assertEqual(source.data, mesh)
        self.assertEqual(status["status"], "ready", status)
        self.assertTrue(status["delivery_paused"])

    def test_metadata_without_live_export_cannot_authorize_original_source(self):
        self.configure_ui_lane("edit3d")
        self.captured_mesh_upload()
        self.ui_quote("edit3d")
        quote = next(iter(self.runtime.state.model_jobs.quotes.values()))
        binding = quote.task.result(5).mesh_sources[0]
        with self.assertRaises(self.origin_error):
            self.runtime.state.model_jobs.session.mesh_source_target(binding)

    def test_multiple_captured_inputs_cannot_guess_an_original_target(self):
        request_id, _ = self.captured_source_result()
        jobs = self.runtime.state.model_jobs
        record = self.store.get(request_id)
        binding = record.intent.mesh_sources[0]
        ambiguous = replace(
            record,
            intent=replace(
                record.intent, mesh_sources=(binding, replace(binding, parameter="another_mesh"))
            ),
        )
        with patch.object(jobs.store, "get", return_value=ambiguous):
            with self.assertRaises(self.request_error):
                self.prepare_mesh_edit(request_id, purpose="mesh_source")
        self.assertEqual(self.store.get(request_id), record)

    def test_modified_mesh_remains_uploadable_without_original_source_authority(self):
        self.configure_ui_lane("edit3d")
        bpy.context.object.modifiers.new("Keep modifier", "BEVEL")
        upload = self.captured_mesh_upload(live=True)
        self.assertIsNotNone(upload.intent.mesh_source)
        self.assertEqual(self.runtime.ensure_job_session()._mesh_sources, {})

    def test_retired_credentials_cannot_retain_or_restore_source_authority(self):
        request_id, _ = self.captured_source_result()
        jobs = self.runtime.state.model_jobs
        binding = self.store.get(request_id).intent.mesh_sources[0]
        jobs.session.deactivate()
        self.assertEqual(jobs.session._mesh_sources, {})
        with self.assertRaises(self.origin_error):
            jobs.session.mesh_source_target(binding)

    def test_source_authority_requires_exact_export_metadata(self):
        request_id, _ = self.captured_source_result()
        jobs = self.runtime.state.model_jobs
        binding = self.store.get(request_id).intent.mesh_sources[0]
        forged = replace(binding, mesh_source=replace(binding.mesh_source, file_sha256="f" * 64))
        with self.assertRaises(self.origin_error):
            jobs.session.mesh_source_target(forged)
        self.assertIsNotNone(jobs.session.mesh_source_target(binding))

    def captured_sources_result(self):
        """A job whose one captured input was exported from three objects; returns UVs to expect."""
        from helpers import several_source_result, several_sources

        self.configure_ui_lane("edit3d")
        sources = several_sources(bpy.context.scene)
        self.captured_mesh_upload(live=True, objects=sources)
        expected = {}

        def islands(index, copy):
            layer = copy.data.uv_layers.active
            for polygon in copy.data.polygons:
                for corner, loop in enumerate(polygon.loop_indices):
                    layer.data[loop].uv = (index + 0.04 * polygon.index + 0.01 * corner, 0.3)
            expected[index] = [tuple(item.uv) for item in layer.data]

        with tempfile.TemporaryDirectory(dir=bpy.utils.resource_path("USER")) as directory:
            self.result_bytes = several_source_result(
                bpy.context.scene, sources, Path(directory) / "result.glb", islands
            )
        self.result_media_type, self.remote_status = "model/gltf-binary", "success"
        self.ui_quote("edit3d")
        result = self.generation.submit_generation(bpy.context, "edit3d")
        self.deliver_results()
        self.assertEqual(self.store.get(result.local_id).state, self.storemod.JobState.READY)
        return result.local_id, sources, expected

    def assert_source_uvs(self, sources, expected):
        for index, source in enumerate(sources):
            actual = [tuple(item.uv) for item in source.data.uv_layers.active.data]
            for got, want in zip(actual, expected[index], strict=True):
                for a, b in zip(got, want, strict=True):
                    self.assertAlmostEqual(a, b, places=5)

    def test_several_captured_sources_apply_together_through_mcp(self):
        request_id, sources, expected = self.captured_sources_result()
        names = [source.name for source in sources]
        jobs = self.runtime.state.model_jobs
        record = self.store.get(request_id)
        self.assertIn("apply_mesh_source", jobs.actions(record))
        self.assertEqual(jobs._view(record).meta["mesh_source_objects"], 3)
        selected = bpy.context.object
        before = len(self.calls), len(self.paid), len(self.downloads)
        approval = self.prepare_mesh_edit(request_id, purpose="mesh_source")
        self.assertIsNone(approval["target"])
        self.assertEqual(approval["targets"], names)
        # The fixture model has no Edit 3D task: several sources start on UV, fitted.
        self.assertEqual(
            (approval["mesh_policy"], approval["mesh_policy_source"]), ("UV", "default")
        )
        self.assertEqual((approval["mesh_placement"], approval["fit_bases"]), ("FIT", ["WORLD"]))
        status = self.finish_application(approval)
        self.assertEqual(status["status"], "applied", status)
        edit = status["mesh_edit"]
        self.assertEqual((edit["target"], edit["targets"]), (None, names))
        self.assertIsNone(edit["original"])
        self.assertEqual(edit["originals"], [f"{name} Original" for name in names])
        self.assertEqual(edit["fitted_from"], "WORLD")
        self.assert_source_uvs(sources, expected)
        self.assertIs(bpy.context.object, selected)
        self.assertEqual((len(self.calls), len(self.paid), len(self.downloads)), before)
        local = self.store.get(request_id).application_origin
        self.assertIsNone(local.target_id)
        # The applied UVs changed every captured source: authority needs a new capture.
        with self.assertRaises(submodule("blender.mesh_application").MeshApplicationError):
            self.prepare_mesh_edit(request_id, purpose="mesh_source")

    def assert_source_action_needs_retention(self, request_id, count):
        jobs = self.runtime.state.model_jobs
        record = self.store.get(request_id)
        self.assertIn("apply_mesh_source", jobs.actions(record))
        self.assertEqual(jobs._view(record).meta["mesh_source_objects"], count)
        # Undo, file loading or an uncapturable source leaves nothing to apply to.
        jobs.session._mesh_sources.clear()
        jobs.poll()
        actions = jobs.actions(record)
        self.assertIn("apply_mesh", actions)
        self.assertNotIn("apply_mesh_source", actions)
        self.assertEqual(jobs._view(record).meta["mesh_source_objects"], 0)

    def test_captured_source_action_needs_its_retained_export(self):
        request_id, _ = self.captured_source_result()
        self.assert_source_action_needs_retention(request_id, 1)

    def test_several_captured_sources_action_needs_their_retained_export(self):
        request_id, _, _ = self.captured_sources_result()
        self.assert_source_action_needs_retention(request_id, 3)

    def test_several_captured_sources_action_needs_a_policy_they_accept(self):
        request_id, _, _ = self.captured_sources_result()
        jobs = self.runtime.state.model_jobs
        record = self.store.get(request_id)
        model_jobs = submodule("blender.model_jobs")
        policies = submodule("core.scene.mesh_edit_policy")
        for task, offered in (
            ("REMESH", False),
            ("PARTS", False),
            ("UV", True),
            ("RETEXTURE", True),
            # Unrigged sources adopt an Animate job's returned rig.
            ("ANIMATE", True),
        ):
            start = policies.DefaultPolicy(
                policies.TASK_POLICIES.get(task, "REMESH"), task, task in policies.TASK_POLICIES
            )
            with (
                self.subTest(task=task),
                patch.object(model_jobs, "default_policy", return_value=start),
            ):
                actions = jobs.actions(record)
                self.assertIn("apply_mesh", actions)
                self.assertEqual("apply_mesh_source" in actions, offered)

    def test_several_captured_sources_refuse_other_edits_without_change(self):
        request_id, sources, _ = self.captured_sources_result()
        before, meshes = self.store.get(request_id), [source.data for source in sources]
        refused = (
            submodule("blender.mesh_result_application").MeshResultApplicationError,
            self.request_error,
        )
        for options in (
            {"mesh_policy": "REMESH"},
            {"mesh_policy": "PARTS"},
            {"mesh_policy": "ANIMATE"},
            {"mesh_policy": "UV", "mesh_placement": "LOCAL"},
        ):
            with self.subTest(**options), self.assertRaises(refused):
                self.prepare_mesh_edit(request_id, purpose="mesh_source", **options)
        rig = self.prepare_mesh_edit(request_id, purpose="mesh_source", mesh_policy="RIG")
        self.assertEqual(rig["targets"], [source.name for source in sources])
        self.assertEqual(self.store.get(request_id), before)
        self.assertEqual([source.data for source in sources], meshes)
        # One changed source refuses the whole captured review.
        sources[1].location.x += 1
        with self.assertRaises(submodule("blender.mesh_application").MeshApplicationError):
            self.prepare_mesh_edit(request_id, purpose="mesh_source")

    def test_several_captured_sources_changed_during_verification_stay_unchanged(self):
        request_id, sources, _ = self.captured_sources_result()
        approval = self.prepare_mesh_edit(request_id, purpose="mesh_source")
        before, meshes = self.store.get(request_id), [source.data for source in sources]
        deferred = self.tools.apply_result_application(self.import_args(approval))
        verified = deferred.run()
        sources[2].location.z += 1
        status = deferred.finish(verified)
        self.assertEqual(status["status"], "ready", status)
        self.assertEqual(self.store.get(request_id), before)
        self.assertEqual([source.data for source in sources], meshes)

    def test_several_captured_sources_native_review_names_every_target(self):
        request_id, sources, _ = self.captured_sources_result()
        op, ticket = self.mesh_dialog(request_id, original_source=True)
        self.assertEqual(tuple(target.obj for target in ticket.target), sources)
        self.assertEqual(op.source_count, 3)
        self.assertEqual(op.target_name, ", ".join(source.name for source in sources))
        self.assertEqual((op.policy, op.placement), ("UV", "FIT"))
        self.assertFalse(op.local_placement_required)
        op.layout = Mock()
        operator = submodule("blender.job_recovery").SCENARIO_OT_apply_saved_mesh
        operator.draw(op, None)
        texts = [call.kwargs.get("text") for call in op.layout.label.call_args_list]
        self.assertIn(f"Meshes (3): {op.target_name}", texts)
        self.assertIn("Edit every object captured for this generation, or none.", texts)
        op._sync_options = lambda: operator._sync_options(op)
        for policy, placement, error in (
            ("REMESH", "WORLD", "Several objects: choose Replace active UVs, Replace textures"),
            ("RETEXTURE", "LOCAL", "Several objects use scene coordinates or Fit and verify"),
            ("RETEXTURE", "WORLD", ""),
        ):
            op.policy, op.placement = policy, placement
            self.assertTrue(operator.check(op, None))
            self.assertTrue(op.review_error.startswith(error), op.review_error)
        self.assertEqual(
            submodule("blender.job_recovery")._source_names([f"Mesh {i}" for i in range(6)]),
            "Mesh 0, Mesh 1, Mesh 2, Mesh 3 and 2 more",
        )

    def test_several_captured_sources_undo_together_and_history_retires_authority(self):
        request_id, sources, expected = self.captured_sources_result()
        names = [source.name for source in sources]
        original_uvs = [
            [tuple(item.uv) for item in source.data.uv_layers.active.data] for source in sources
        ]
        approval = self.prepare_mesh_edit(request_id, purpose="mesh_source")
        module = submodule("blender.mesh_result_application")
        prefs = bpy.context.preferences.edit
        settings = prefs.use_global_undo, prefs.undo_steps
        prefs.use_global_undo, prefs.undo_steps = True, 32
        try:
            with patch.object(module, "_undo_enabled", return_value=True):
                status = self.finish_application(approval)
            self.assertEqual(status["status"], "applied", status)
            self.assertTrue(status["mesh_edit"]["undo_available"])
            self.assertEqual(bpy.ops.ed.undo(), {"FINISHED"})
            sources = [bpy.data.objects[name] for name in names]
            for source, uvs in zip(sources, original_uvs, strict=True):
                self.assertEqual([tuple(i.uv) for i in source.data.uv_layers.active.data], uvs)
            self.assertFalse(any(f"{name} Original" in bpy.data.objects for name in names))
            self.assertIsNone(self.tools.job_status({"job_id": request_id})["mesh_edit"])
            self.assertEqual(bpy.ops.ed.redo(), {"FINISHED"})
            self.assert_source_uvs([bpy.data.objects[name] for name in names], expected)
        finally:
            prefs.use_global_undo, prefs.undo_steps = settings
        # Undo/redo retired the live capture of every source.
        with self.assertRaises(self.origin_error):
            self.prepare_mesh_edit(request_id, purpose="mesh_source")

    def test_restart_retires_several_captured_sources(self):
        request_id, sources, _ = self.captured_sources_result()
        self.assertEqual(
            len(self.prepare_mesh_edit(request_id, purpose="mesh_source")["targets"]), 3
        )
        self.runtime.state.reset()
        self.runtime.inspect_model_jobs()
        with self.assertRaises(self.origin_error):
            self.prepare_mesh_edit(request_id, purpose="mesh_source")
        # The generic edit still reviews only the active mesh.
        bpy.context.view_layer.objects.active = sources[0]
        self.assertEqual(self.prepare_mesh_edit(request_id)["targets"], [sources[0].name])

    def test_source_authority_rejects_edit_fingerprint_as_export_provenance(self):
        request_id, _ = self.captured_source_result()
        session = self.runtime.state.model_jobs.session
        binding = self.store.get(request_id).intent.mesh_sources[0]
        target = session.mesh_source_target(binding)
        item = binding.mesh_source.objects[0]
        self.assertNotEqual(item.geometry_sha256, target.geometry.hex())
        forged = replace(
            binding,
            mesh_source=replace(
                binding.mesh_source,
                objects=(replace(item, geometry_sha256=target.geometry.hex()),),
            ),
        )
        before = dict(session._mesh_sources)
        with self.assertRaises(self.origin_error):
            session.retain_mesh_source(forged.origin, forged.mesh_source, target)
        self.assertEqual(session._mesh_sources, before)
        with self.assertRaises(self.origin_error):
            session.mesh_source_target(forged)
        self.assertIs(session.mesh_source_target(binding), target)
