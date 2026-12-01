# SPDX-FileCopyrightText: 2026 Scenario Inc.
# SPDX-License-Identifier: GPL-3.0-or-later
"""Installed shared session, main-thread origin checks and real Blender invalidation."""

import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import bpy
from helpers import submodule


class JobSessionTests(unittest.TestCase):
    def setUp(self):
        import httpx

        self.module = submodule("blender.job_session")
        self.api = submodule("core.api.sdk_adapter")
        storage = submodule("core.jobs.store")
        self.temp = tempfile.TemporaryDirectory(dir=bpy.utils.resource_path("USER"))
        self.addCleanup(self.temp.cleanup)
        self.previous = bpy.context.scene
        self.scene = bpy.data.scenes.new("Session fixture")
        bpy.context.window.scene = self.scene
        self.target = bpy.data.objects.new("Session target", None)
        self.scene.collection.objects.link(self.target)
        bpy.context.view_layer.update()
        self.scope = storage.JobScope("https://fixture.invalid/v1", "fixture-account")
        self.store = storage.JobStore(Path(self.temp.name) / "jobs.sqlite3", self.scope)
        self.calls = []

        def respond(request):
            self.calls.append(request)
            if request.url.params.get("dryRun") == "true":
                return httpx.Response(200, json={"creativeUnitsCost": 1})
            return httpx.Response(200, json={"job": {"jobId": "fixture-remote"}})

        self.handler = respond
        adapter = self.api.SDKAdapter(
            self.api.Credentials("key", "secret"),
            online=lambda: True,
            account_id=self.scope.account_id,
            base_url=self.scope.service,
            transport=httpx.MockTransport(lambda request: self.handler(request)),
        )
        self.addCleanup(adapter.close)
        self.session = self.module.JobSession(adapter, self.store, workers=1)

    def tearDown(self):
        self.session.shutdown()
        if self.previous in tuple(bpy.data.scenes):
            bpy.context.window.scene = self.previous
        if self.target in tuple(bpy.data.objects):
            bpy.data.objects.remove(self.target, do_unlink=True)
        if self.scene in tuple(bpy.data.scenes):
            bpy.data.scenes.remove(self.scene)

    def prepare(self):
        origin = self.session.capture(self.scene, self.target)
        quote = self.session._coordinator._adapter.estimate_workflow(
            {"id": "fixture-workflow", "inputs": []}, {}
        )
        return self.session.prepare(quote, origin=origin)

    def completion(self):
        prepared = self.prepare()
        task = self.session.submit(
            prepared, operation="workflow", target_id="fixture-workflow", payload={}
        )
        task.result(5)
        return self.session.drain()[0]

    def film_quote(self):
        import httpx

        plan = submodule("core.scene.film_scene_plan")
        recipe = {
            "title": "Film fixture",
            "shots": [
                {
                    "id": "shot",
                    "title": "Shot",
                    "duration": 4,
                    "scene": plan.local_plan("studio", "", 4),
                }
            ],
            "tasks": [
                {
                    "id": "take",
                    "title": "Take",
                    "kind": "model",
                    "model": "model",
                    "parameters": {"prompt": "fixture"},
                }
            ],
        }
        original = self.handler

        def respond(request):
            if request.method == "GET":
                self.calls.append(request)
                return httpx.Response(
                    200,
                    json={
                        "model": {
                            "id": "model",
                            "type": "custom",
                            "inputs": [{"name": "prompt", "type": "string", "required": True}],
                        }
                    },
                )
            return original(request)

        self.handler = respond
        origin = self.session.capture(self.scene)
        task = self.session.quote_film_task(
            recipe,
            production_id="production",
            task_id="take",
            origin=origin,
        )
        task.result(5)
        completion = self.session.drain(task=task)[0]
        return self.session.deliver(completion, lambda result, *_: result)

    def test_film_session_quote_persists_identity_before_shared_submission(self):
        storage = submodule("core.jobs.store")
        quote = self.film_quote()
        prepared = self.session.prepare_quote(quote)
        original = self.handler

        def respond(request):
            saved = storage.JobStore(Path(self.temp.name) / "jobs.sqlite3", self.scope)
            row = saved.film_job("production", "take")
            self.assertEqual(row.state, storage.JobState.SUBMITTING)
            self.assertEqual(row.intent.film_task, quote.film_task)
            return original(request)

        self.handler = respond
        task = self.session.submit(
            prepared, operation="model", target_id="model", payload=quote.estimate.payload
        )
        row = task.result(5)
        completion = self.session.drain(task=task)[0]
        self.assertIsNone(completion.error)
        self.assertEqual(row.intent.film_task.task_id, "take")
        self.assertEqual(self.store.film_job("production", "take"), row)
        with self.assertRaises(storage.StoreConflict):
            self.film_quote()
        self.assertEqual(len(self.calls), 3)

    def test_film_quote_rejects_changed_scene_before_preparation(self):
        quote = self.film_quote()
        self.session.invalidate_scene(self.scene)
        with self.assertRaises(self.module.OriginUnavailable):
            self.session.prepare_quote(quote)
        self.assertEqual(self.store.records(), ())
        self.assertEqual(len(self.calls), 2)

    def test_delivery_uses_captured_target_on_main_thread_once(self):
        completion = self.completion()
        observed = []
        self.session.deliver(
            completion,
            lambda result, scene, target: observed.append(
                (threading.current_thread(), scene, target, result.intent.origin)
            ),
        )
        self.assertEqual(
            observed, [(threading.main_thread(), self.scene, self.target, completion.origin)]
        )
        with self.assertRaises(self.module.OriginUnavailable):
            self.session.deliver(completion, lambda *args: self.fail("Delivered twice"))

    def cloud_task(self, scene=None):
        import httpx

        def respond(request):
            self.assertIsNot(threading.current_thread(), threading.main_thread())
            self.assertEqual(request.method, "GET")
            return httpx.Response(
                200,
                json={
                    "job": {
                        "jobId": "cloud-job",
                        "jobType": "custom",
                        "status": "success",
                        "metadata": {"input": {"modelId": "model"}, "assetIds": ["asset"]},
                    }
                },
            )

        self.handler = respond
        return self.session.adopt_cloud_job(
            "cloud-job", expected_model_id="model", scene=scene or self.scene
        )

    def test_cloud_read_stays_off_main_thread_and_does_not_mutate_scene(self):
        before = tuple(self.scene.objects)
        task = self.cloud_task()
        record = task.result(5)
        outcomes = self.session.drain(task=task)
        self.assertIsNone(outcomes[0].error)
        self.assertEqual(outcomes[0].result, record)
        self.assertEqual(tuple(self.scene.objects), before)
        self.assertIsNone(record.intent.origin.target_id)
        self.assertIsNone(record.intent.quote_cost)

    def test_repeated_cloud_read_preserves_saved_origin_and_delivers_to_current_reader(self):
        first = self.cloud_task()
        saved = first.result(5)
        self.session.drain(task=first)
        bpy.context.window.scene = self.previous
        second = self.cloud_task(self.previous)
        self.assertEqual(second.result(5), saved)
        completion = self.session.drain(task=second)[0]
        self.assertIsNone(completion.error)
        self.assertNotEqual(completion.origin, saved.intent.origin)
        self.assertEqual(
            self.session.deliver(completion, lambda result, scene, target: (result, scene, target)),
            (saved, self.previous, None),
        )
        self.assertEqual(self.store.get(saved.intent.request_id), saved)
        self.assertFalse(self.session._cloud_reads)

    def test_cloud_read_delivery_rejects_changed_job_model_or_scope(self):
        for damage in ("job", "model", "scope"):
            with self.subTest(damage=damage):
                task = self.cloud_task()
                record = task.result(5)
                if damage == "job":
                    invalid = replace(record, remote_job_id="different")
                elif damage == "model":
                    invalid = replace(record, intent=replace(record.intent, target_id="different"))
                else:
                    invalid = replace(
                        record,
                        intent=replace(
                            record.intent,
                            scope=replace(record.intent.scope, project_id="different"),
                        ),
                    )
                with patch.object(task, "result", return_value=invalid):
                    completion = self.session.drain(task=task)[0]
                with self.assertRaises(self.module.OriginUnavailable):
                    self.session.deliver_cloud_read(completion)
                self.assertFalse(self.session._cloud_reads)
                self.assertNotIn(id(completion), self.session._issued)

    def test_cloud_metadata_delivery_survives_changed_and_removed_origin_once(self):
        task = self.cloud_task()
        saved = task.result(5)
        completion = self.session.drain(task=task)[0]
        self.scene.frame_set(self.scene.frame_current + 1)
        bpy.context.window.scene = self.previous
        bpy.data.scenes.remove(self.scene)
        before = tuple(bpy.data.objects), tuple(bpy.data.images)
        self.assertEqual(self.session.deliver_cloud_read(completion), saved)
        self.assertEqual((tuple(bpy.data.objects), tuple(bpy.data.images)), before)
        self.assertEqual(self.store.get(saved.intent.request_id), saved)
        with self.assertRaises(self.module.OriginUnavailable):
            self.session.deliver_cloud_read(completion)

    def test_cloud_metadata_delivery_rejects_foreign_copied_and_non_cloud_completions(self):
        ordinary = self.completion()
        task = self.cloud_task()
        task.result(5)
        completion = self.session.drain(task=task)[0]
        with self.assertRaises(self.module.OriginUnavailable):
            self.session.deliver_cloud_read(replace(completion))
        with patch.object(self.session, "_issued", {}):
            with self.assertRaises(self.module.OriginUnavailable):
                self.session.deliver_cloud_read(completion)
        with self.assertRaises(self.module.OriginUnavailable):
            self.session.deliver_cloud_read(ordinary)
        self.assertIn(id(ordinary), self.session._issued)
        with ThreadPoolExecutor(max_workers=1) as pool:
            with self.assertRaises(RuntimeError):
                pool.submit(self.session.deliver_cloud_read, completion).result(5)
        self.assertIs(self.session.deliver_cloud_read(completion), completion.result)

    def test_cloud_metadata_delivery_rejects_retired_session(self):
        task = self.cloud_task()
        task.result(5)
        completion = self.session.drain(task=task)[0]
        self.session.deactivate()
        with self.assertRaises(self.module.OriginUnavailable):
            self.session.deliver_cloud_read(completion)

    def test_real_dependency_update_invalidates_quote_and_result(self):
        completion = self.completion()
        self.target.location.x += 1
        bpy.context.view_layer.update()
        with self.assertRaises(self.module.OriginUnavailable):
            self.session.deliver(completion, lambda *args: self.fail("Applied stale result"))
        fresh = self.session.capture(self.scene, self.target)
        self.assertNotEqual(fresh.revision, completion.origin.revision)

    def test_deleted_target_is_not_rebound_by_name(self):
        completion = self.completion()
        name = self.target.name
        bpy.data.objects.remove(self.target, do_unlink=True)
        self.target = bpy.data.objects.new(name, None)
        self.scene.collection.objects.link(self.target)
        with self.assertRaises(self.module.OriginUnavailable):
            self.session.deliver(completion, lambda *args: self.fail("Rebound removed target"))

    def test_other_scene_selection_blocks_delivery(self):
        completion = self.completion()
        bpy.context.window.scene = self.previous
        with self.assertRaises(self.module.OriginUnavailable):
            self.session.deliver(completion, lambda *args: self.fail("Applied to another scene"))

    def test_frame_change_invalidates_origin(self):
        origin = self.session.capture(self.scene, self.target)
        self.scene.frame_set(self.scene.frame_current + 1)
        self.assertFalse(self.session._origins.current(origin))

    def test_synchronizing_keeps_only_the_named_unshown_scenes(self):
        def update(scene):
            for layer in scene.view_layers:
                layer.update()

        def rebuild_relations():
            # Removing any datablock requests a relations rebuild of every depsgraph;
            # scenes no window shows keep that tag until an explicit update.
            bpy.data.texts.remove(bpy.data.texts.new("Unrelated"))

        unshown, other = (bpy.data.scenes.new(name) for name in ("Unshown", "Other"))
        for scene in (unshown, other):
            self.addCleanup(bpy.data.scenes.remove, scene)
            update(scene)
        kept, revoked = (self.session.capture(scene) for scene in (unshown, other))
        rebuild_relations()
        with self.session.synchronizing((unshown,)):
            update(unshown)
            update(other)
        self.assertTrue(self.session._origins.current(kept))
        self.assertFalse(self.session._origins.current(revoked))
        # Outside the block the same evaluation revokes, and the scope is restored.
        self.assertEqual(self.session._synchronizing, ())
        rebuild_relations()
        update(unshown)
        self.assertFalse(self.session._origins.current(kept))

    def test_file_load_hook_deactivates_and_preserves_stored_record(self):
        completion = self.completion()
        request_id = completion.result.intent.request_id
        self.assertIn(self.module._load_pre, bpy.app.handlers.load_pre)
        self.module._load_pre(None)
        self.assertEqual(self.store.get(request_id), completion.result)
        with self.assertRaises(self.module.OriginUnavailable):
            self.session.deliver(completion, lambda *args: self.fail("Applied after file switch"))

    def test_worker_cannot_access_blender_session(self):
        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(self.session.capture, self.scene, self.target)
            with self.assertRaisesRegex(RuntimeError, "main thread"):
                future.result(5)

    def test_registration_is_idempotent_and_shutdown_removes_owner(self):
        self.module.register()
        self.module.register()
        for handlers, callback in self.module._HOOKS:
            self.assertEqual(handlers.count(callback), 1)
        self.session.shutdown()
        self.assertNotIn(self.session, self.module._sessions)
        self.assertTrue(all(not t.is_alive() for t in self.session._workers._threads))

    def test_undrained_outcomes_bound_admission_and_can_be_drained(self):
        self.session._completion_limit = 1
        first, second = self.prepare(), self.prepare()
        task = self.session.submit(
            first, operation="workflow", target_id="fixture-workflow", payload={}
        )
        task.result(5)
        with self.assertRaisesRegex(RuntimeError, "Drain completed"):
            self.session.submit(
                second, operation="workflow", target_id="fixture-workflow", payload={}
            )
        self.assertEqual(len(self.session.drain()), 1)
        self.session.submit(
            second, operation="workflow", target_id="fixture-workflow", payload={}
        ).result(5)

    def test_local_cancel_bypasses_full_queue_and_prevents_queued_spend(self):
        storage = submodule("core.jobs.store")
        self.session._completion_limit = 2
        self.session._workers._limit = 1
        first, second = self.prepare(), self.prepare()
        entered, release = threading.Event(), threading.Event()
        original = self.handler

        def blocked(request):
            entered.set()
            self.assertTrue(release.wait(5), "Fixture did not release claimed request")
            return original(request)

        self.handler = blocked
        running = self.session.submit(
            first, operation="workflow", target_id="fixture-workflow", payload={}
        )
        try:
            self.assertTrue(entered.wait(5))
            queued = self.session.submit(
                second, operation="workflow", target_id="fixture-workflow", payload={}
            )
            self.assertEqual(len(self.session._pending), self.session._completion_limit)
            self.assertEqual(len(self.session._workers._pending), self.session._workers._limit)
            canceled = self.session.cancel_prepared(second.intent.request_id, expected_revision=0)
            self.assertEqual(canceled.state, storage.JobState.CANCELED)
            release.set()
            self.assertEqual(running.result(5).state, storage.JobState.REMOTE)
            with self.assertRaises(storage.StoreConflict):
                queued.result(5)
            self.assertEqual(self.store.get(second.intent.request_id), canceled)
            self.assertEqual(len(self.calls), 3)  # Two estimates; only the already-claimed spend.
            completions = self.session.drain()
            self.assertEqual(len(completions), 2)
            self.assertIsInstance(completions[1].error, storage.StoreConflict)
        finally:
            release.set()

    def remote_model(self):
        origin = self.session.capture(self.scene, self.target)
        estimate = self.session._coordinator._adapter.estimate_model(
            {"id": "fixture-model", "type": "custom", "inputs": []}, {}
        )
        prepared = self.session.prepare(estimate, origin=origin)
        record = self.session.submit(
            prepared, operation="model", target_id="fixture-model", payload={}
        ).result(5)
        self.session.drain()
        return record

    def cancellation_response(self, *, lose_action=False, job_type="inference"):
        import httpx

        calls = []

        def respond(request):
            calls.append((request, threading.current_thread()))
            if request.method == "POST":
                if lose_action:
                    raise httpx.ReadTimeout("fixture lost response", request=request)
                return httpx.Response(
                    200, json={"job": {"jobId": "fixture-remote", "status": "canceled"}}
                )
            return httpx.Response(
                200,
                json={
                    "job": {"jobId": "fixture-remote", "jobType": job_type, "status": "in-progress"}
                },
            )

        self.handler = respond
        return calls

    def test_remote_cancel_of_undocumented_job_type_is_refused_before_claim(self):
        commands = submodule("core.jobs.coordinator")
        record = self.remote_model()
        calls = self.cancellation_response(job_type="custom")
        task = self.session.cancel_remote(
            record.intent.request_id, expected_revision=record.revision
        )
        with self.assertRaises(commands.CancellationUnsupported):
            task.result(5)
        self.assertEqual([request.method for request, _ in calls], ["GET"])
        self.assertIsInstance(self.session.drain()[0].error, commands.CancellationUnsupported)
        self.assertEqual(self.store.get(record.intent.request_id), record)
        self.assertEqual(self.session.recovery_plan()[0].action.value, "poll_remote")

    def test_remote_cancel_retains_origin_after_target_deletion_and_uses_poll_evidence(self):
        storage = submodule("core.jobs.store")
        record = self.remote_model()
        bpy.data.objects.remove(self.target, do_unlink=True)
        self.target = None
        calls = self.cancellation_response()
        task = self.session.cancel_remote(
            record.intent.request_id, expected_revision=record.revision
        )
        snapshot = task.result(5)
        self.assertEqual(snapshot.record.state, storage.JobState.CANCEL_REQUESTED)
        self.assertEqual([request.method for request, _ in calls], ["GET", "POST", "GET"])
        self.assertTrue(all(thread is not threading.main_thread() for _, thread in calls))
        completion = self.session.drain()[0]
        self.assertEqual(completion.origin, record.intent.origin)
        self.assertEqual(completion.result, snapshot)
        with self.assertRaises(self.module.OriginUnavailable):
            self.session.deliver(completion, lambda *args: self.fail("Applied to a missing target"))
        item = self.session.recovery_plan()[0]
        self.assertEqual(item.record, snapshot.record)
        self.assertEqual(item.action.value, "poll_remote")

    def test_restarted_session_recovers_uncertain_cancel_without_repeating_action(self):
        import httpx

        commands = submodule("core.jobs.coordinator")
        storage = submodule("core.jobs.store")
        record = self.remote_model()
        calls = self.cancellation_response(lose_action=True)
        task = self.session.cancel_remote(
            record.intent.request_id, expected_revision=record.revision
        )
        with self.assertRaises(commands.CancellationUncertain):
            task.result(5)
        self.assertIsInstance(self.session.drain()[0].error, commands.CancellationUncertain)
        self.session.shutdown()
        adapter = self.api.SDKAdapter(
            self.api.Credentials("key", "secret"),
            online=lambda: True,
            account_id=self.scope.account_id,
            base_url=self.scope.service,
            transport=httpx.MockTransport(lambda request: self.handler(request)),
        )
        self.session = self.module.JobSession(adapter, self.store, workers=1)
        recovered = self.session.recovery_plan()[0].record
        self.assertEqual(recovered.state, storage.JobState.CANCEL_REQUESTED)
        self.assertEqual(recovered.intent.origin, record.intent.origin)
        retried = self.session.cancel_remote(
            recovered.intent.request_id, expected_revision=recovered.revision
        )
        with self.assertRaises(storage.StoreConflict):
            retried.result(5)
        self.session.drain()
        snapshot = self.session.refresh_remote(
            recovered.intent.request_id, expected_revision=recovered.revision
        ).result(5)
        self.assertEqual(snapshot.record.state, storage.JobState.CANCEL_REQUESTED)
        self.assertEqual(sum(request.method == "POST" for request, _ in calls), 1)
        completion = self.session.drain()[0]
        with self.assertRaises(self.module.OriginUnavailable):
            self.session.deliver(
                completion, lambda *args: self.fail("Recovered target was rebound")
            )

    def test_cancellation_and_recovery_commands_reject_worker_thread_calls(self):
        prepared = self.prepare()
        with ThreadPoolExecutor(max_workers=1) as pool:
            for method in (
                self.session.cancel_prepared,
                self.session.cancel_remote,
                self.session.refresh_remote,
            ):
                future = pool.submit(method, prepared.intent.request_id, expected_revision=0)
                with self.assertRaisesRegex(RuntimeError, "main thread"):
                    future.result(5)
            with self.assertRaisesRegex(RuntimeError, "main thread"):
                pool.submit(self.session.recovery_plan).result(5)

    def test_missing_or_stale_cancellation_cannot_dispatch(self):
        storage = submodule("core.jobs.store")
        record = self.remote_model()
        calls = self.cancellation_response()
        with self.assertRaises(self.module.OriginUnavailable):
            self.session.cancel_remote("another-scope-record", expected_revision=record.revision)
        task = self.session.cancel_remote(
            record.intent.request_id, expected_revision=record.revision - 1
        )
        with self.assertRaises(storage.StoreConflict):
            task.result(5)
        self.assertEqual(calls, [])
        self.assertEqual(self.store.get(record.intent.request_id), record)

    def test_retired_owner_is_reaped_without_waiting_for_network(self):
        self.completion()
        self.session.deactivate()
        self.module._reap_inactive()
        self.assertNotIn(self.session, self.module._sessions)
        self.assertTrue(self.session._workers._closed)

    def test_scene_changed_during_estimate_cannot_be_rebound_to_new_revision(self):
        origin = self.session.capture(self.scene, self.target)
        quote = self.session._coordinator._adapter.estimate_workflow(
            {"id": "fixture-workflow", "inputs": []}, {}
        )
        self.target.location.x += 1
        bpy.context.view_layer.update()
        with self.assertRaises(self.module.OriginUnavailable):
            self.session.prepare(quote, origin=origin)
        self.assertEqual(self.store.records(), ())
        self.assertEqual(len(self.calls), 1)

    def test_timer_start_failure_releases_new_workers_and_connection(self):
        from unittest.mock import patch

        import httpx

        adapter = self.api.SDKAdapter(
            self.api.Credentials("key", "secret"),
            online=lambda: False,
            account_id=self.scope.account_id,
            base_url=self.scope.service,
            transport=httpx.MockTransport(lambda request: self.fail("Unexpected request")),
        )
        before_sessions = set(self.module._sessions)
        before_threads = set(threading.enumerate())
        with (
            patch.object(bpy.app.timers, "is_registered", return_value=False),
            patch.object(
                bpy.app.timers, "register", side_effect=RuntimeError("fixture timer exhaustion")
            ),
        ):
            with self.assertRaisesRegex(RuntimeError, "timer exhaustion"):
                self.module.JobSession(adapter, self.store)
        self.assertEqual(self.module._sessions, before_sessions)
        self.assertEqual(set(threading.enumerate()), before_threads)
        self.assertTrue(adapter._sdk.is_closed())

    def test_render_thread_handler_invalidates_without_blender_access(self):
        origin = self.session.capture(self.scene, self.target)
        with ThreadPoolExecutor(max_workers=1) as pool:
            pool.submit(self.module._scene_changed, None, None).result(5)
        self.assertFalse(self.session._origins.current(origin))

    def test_deleted_scene_invalidates_queued_spend_from_surviving_scene_update(self):
        from types import SimpleNamespace

        commands = submodule("core.jobs.coordinator")
        storage = submodule("core.jobs.store")
        first, second = self.prepare(), self.prepare()
        entered, release = threading.Event(), threading.Event()
        original = self.handler

        def blocked(request):
            entered.set()
            self.assertTrue(release.wait(5), "Fixture did not release claimed request")
            return original(request)

        self.handler = blocked
        running = self.session.submit(
            first, operation="workflow", target_id="fixture-workflow", payload={}
        )
        try:
            self.assertTrue(entered.wait(5))
            queued = self.session.submit(
                second, operation="workflow", target_id="fixture-workflow", payload={}
            )
            bpy.data.scenes.remove(self.scene)
            self.scene = None
            self.module._scene_changed(bpy.context.scene, SimpleNamespace(updates=()))
            self.assertFalse(self.session._origins.current(second.intent.origin))
            release.set()
            self.assertEqual(running.result(5).state, storage.JobState.REMOTE)
            with self.assertRaisesRegex(commands.QuoteError, "Origin changed"):
                queued.result(5)
            self.assertEqual(
                self.store.get(second.intent.request_id).state, storage.JobState.PREPARED
            )
            self.assertEqual(len(self.calls), 3)  # Two estimates, one already-claimed submission.
        finally:
            release.set()

    def test_frame_pre_with_empty_depsgraph_invalidates_origin(self):
        from types import SimpleNamespace

        origin = self.session.capture(self.scene, self.target)
        self.assertIn(self.module._frame_change_pre, bpy.app.handlers.frame_change_pre)
        self.module._frame_change_pre(self.scene, SimpleNamespace(updates=()))
        self.assertFalse(self.session._origins.current(origin))

    def test_frame_pre_on_render_thread_does_not_inspect_depsgraph(self):
        class Unevaluated:
            @property
            def updates(self):
                raise AssertionError("Render thread must not inspect Blender depsgraph")

        origin = self.session.capture(self.scene, self.target)
        with ThreadPoolExecutor(max_workers=1) as pool:
            pool.submit(self.module._frame_change_pre, None, Unevaluated()).result(5)
        self.assertFalse(self.session._origins.current(origin))

    def test_drain_keeps_valid_neighbors_and_reports_each_invalid_record(self):
        from dataclasses import replace

        workers = submodule("core.jobs.workers")
        prepared = self.prepare()
        record = self.store.get(prepared.intent.request_id)
        bad_origin = replace(
            record,
            intent=replace(record.intent, origin=replace(record.intent.origin, file_id="other")),
        )
        bad_scope = replace(
            record,
            intent=replace(record.intent, scope=replace(record.intent.scope, account_id="other")),
        )
        for result in (record, bad_origin, object(), bad_scope, record):
            task = workers.JobTask()
            task._future.set_result(result)
            self.session._pending.append((task, record.intent.origin))
        outcomes = self.session.drain()
        self.assertEqual(len(outcomes), 5)
        self.assertEqual(self.session._pending, [])
        self.assertEqual(self.session.drain(), ())
        for index in (0, 4):
            self.assertIsNone(outcomes[index].error)
            self.assertEqual(outcomes[index].result, record)
            self.assertEqual(
                self.session.deliver(outcomes[index], lambda result, scene, target: result), record
            )
        for index in (1, 3):
            self.assertIsInstance(outcomes[index].error, self.module.OriginUnavailable)
            with self.assertRaises(self.module.OriginUnavailable):
                self.session.deliver(
                    outcomes[index], lambda *args: self.fail("Delivered foreign result")
                )
        self.assertIsInstance(outcomes[2].error, AttributeError)

    def _second_session(self):
        import httpx

        adapter = self.api.SDKAdapter(
            self.api.Credentials("key", "secret"),
            online=lambda: False,
            account_id=self.scope.account_id,
            base_url=self.scope.service,
            transport=httpx.MockTransport(lambda request: self.fail("Unexpected request")),
        )
        self.addCleanup(adapter.close)
        session = self.module.JobSession(adapter, self.store, workers=1)
        self.addCleanup(session.shutdown)
        return session, adapter

    def test_unregister_isolates_failed_sdk_close_and_cleans_remaining_owner(self):
        from unittest.mock import patch

        second, adapter = self._second_session()
        first_sdk = self.session._coordinator._adapter._sdk
        try:
            with (
                patch.object(self.module, "_session_snapshot", return_value=(self.session, second)),
                patch.object(first_sdk, "close", side_effect=RuntimeError("private signed URL")),
                self.assertLogs("blender_master.jobs", level="WARNING") as logs,
            ):
                self.module.unregister()
            self.assertNotIn("private", " ".join(logs.output))
            self.assertTrue(self.session._workers.stopped)
            self.assertTrue(second._workers.stopped)
            self.assertTrue(adapter._sdk.is_closed())
            self.assertNotIn(self.session, self.module._sessions)
            self.assertNotIn(second, self.module._sessions)
            self.assertFalse(self.module._registered)
            self.assertFalse(bpy.app.timers.is_registered(self.module._reap_inactive))
            for handlers, callback in self.module._HOOKS:
                self.assertNotIn(callback, handlers)
        finally:
            self.module.register()

    def test_reaper_close_failure_keeps_timer_service_for_other_owner(self):
        from unittest.mock import patch

        second, adapter = self._second_session()
        self.session.deactivate()
        first_sdk = self.session._coordinator._adapter._sdk
        with (
            patch.object(first_sdk, "close", side_effect=RuntimeError("private signed URL")),
            self.assertLogs("blender_master.jobs", level="WARNING") as logs,
        ):
            self.assertEqual(self.module._reap_inactive(), 0.25)
        self.assertNotIn("private", " ".join(logs.output))
        self.assertNotIn(self.session, self.module._sessions)
        self.assertTrue(self.session._workers.stopped)
        self.assertIn(second, self.module._sessions)
        self.assertTrue(bpy.app.timers.is_registered(self.module._reap_inactive))
        second.deactivate()
        self.assertIsNone(self.module._reap_inactive())
        self.assertTrue(second._workers.stopped)
        self.assertTrue(adapter._sdk.is_closed())
        self.assertNotIn(second, self.module._sessions)

    def test_reaper_preserves_control_exception_after_local_cleanup(self):
        from unittest.mock import patch

        self.session.deactivate()
        first_sdk = self.session._coordinator._adapter._sdk
        with patch.object(first_sdk, "close", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                self.module._reap_inactive()
        self.assertTrue(self.session._workers.stopped)
        self.assertNotIn(self.session, self.module._sessions)

    def test_deleted_target_registry_is_pruned_without_rebinding_live_targets(self):
        from types import SimpleNamespace

        live = self.session.capture(self.scene, self.target)
        for index in range(12):
            target = bpy.data.objects.new("Repeated target", None)
            self.scene.collection.objects.link(target)
            deleted = self.session.capture(self.scene, target)
            bpy.data.objects.remove(target, do_unlink=True)
            if index % 2:
                self.module._scene_changed(self.scene, SimpleNamespace(updates=()))
            else:
                self.module._reap_inactive()
            self.assertNotIn(deleted.target_id, self.session._targets)
            self.assertNotIn(deleted.target_id, self.session._target_scenes)
            self.assertFalse(self.session._origins.current(deleted))
            self.assertEqual(len(self.session._targets), 1)
            fresh = self.session.capture(self.scene, self.target)
            self.assertEqual(fresh.target_id, live.target_id)
            self.assertEqual(self.session._resolve(fresh), (self.scene, self.target))
        self.assertEqual(len(self.session._target_scenes), 1)

    def test_deleted_target_pruning_preserves_an_unrelated_scene_origin(self):
        other = bpy.data.scenes.new("Other captured scene")
        other_target = bpy.data.objects.new("Other captured target", None)
        other.collection.objects.link(other_target)
        try:
            unrelated = self.session.capture(other, other_target)
            deleted = self.session.capture(self.scene, self.target)
            bpy.data.objects.remove(self.target, do_unlink=True)
            self.target = None
            self.module._reap_inactive()
            self.assertFalse(self.session._origins.current(deleted))
            self.assertTrue(self.session._origins.current(unrelated))
            self.assertIs(self.session._targets[unrelated.target_id], other_target)
        finally:
            bpy.data.objects.remove(other_target, do_unlink=True)
            bpy.data.scenes.remove(other)

    def test_unlinked_live_target_is_retained_but_cannot_resolve_in_original_scene(self):
        origin = self.session.capture(self.scene, self.target)
        self.scene.collection.objects.unlink(self.target)
        self.module._reap_inactive()
        self.assertIs(self.session._targets[origin.target_id], self.target)
        with self.assertRaises(self.module.OriginUnavailable):
            self.session._resolve(origin)
        self.scene.collection.objects.link(self.target)
        fresh = self.session.capture(self.scene, self.target)
        self.assertEqual(fresh.target_id, origin.target_id)
        self.assertEqual(self.session._resolve(fresh), (self.scene, self.target))

    def test_capture_removed_target_reports_origin_unavailable_without_recording_it(self):
        removed = bpy.data.objects.new("Removed capture target", None)
        self.scene.collection.objects.link(removed)
        bpy.data.objects.remove(removed, do_unlink=True)
        with self.assertRaises(self.module.OriginUnavailable):
            self.session.capture(self.scene, removed)
        self.assertEqual(self.session._targets, {})
        self.assertEqual(self.session._target_scenes, {})

    def test_batch_capture_reads_scene_membership_once_for_all_targets(self):
        targets = tuple(object() for _ in range(64))

        class Scene:
            reads = 0

            @property
            def objects(self):
                self.reads += 1
                return targets

        scene = Scene()
        with patch.object(
            self.module, "bpy", SimpleNamespace(data=SimpleNamespace(scenes=(scene,)))
        ):
            origins = self.session.capture_many(scene, targets)
            self.assertEqual(scene.reads, 1)
            self.assertEqual(len({origin.target_id for origin in origins}), len(targets))
            self.assertEqual(len({origin.scene_id for origin in origins}), 1)
            scene_only = self.session.capture(scene)
            self.assertIsNone(scene_only.target_id)
            self.assertEqual(scene.reads, 1)

    def test_batch_capture_rejects_missing_target_without_recording_partial_origins(self):
        outside = bpy.data.objects.new("Outside capture target", None)
        self.addCleanup(lambda: bpy.data.objects.remove(outside, do_unlink=True))
        with self.assertRaises(self.module.OriginUnavailable):
            self.session.capture_many(self.scene, (self.target, outside))
        self.assertEqual(self.session._scenes, {})
        self.assertEqual(self.session._targets, {})
        self.assertEqual(self.session._target_scenes, {})

    def test_batch_capture_rejects_inactive_session_and_worker_access(self):
        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(self.session.capture_many, self.scene, (self.target,))
            with self.assertRaisesRegex(RuntimeError, "main thread"):
                future.result(5)
        self.session.deactivate()
        with self.assertRaisesRegex(self.module.OriginUnavailable, "inactive"):
            self.session.capture_many(self.scene, (self.target,))
        self.assertEqual(self.session._targets, {})

    def test_capture_removed_scene_reports_origin_unavailable_without_recording_it(self):
        removed = bpy.data.scenes.new("Removed capture scene")
        bpy.data.scenes.remove(removed)
        with self.assertRaises(self.module.OriginUnavailable):
            self.session.capture(removed, self.target)
        self.assertEqual(self.session._scenes, {})
        self.assertEqual(self.session._targets, {})

    def test_shared_quote_is_delivered_to_captured_origin_then_prepared_once(self):
        import httpx

        previous = self.handler

        def respond(request):
            if request.method == "GET":
                self.calls.append(request)
                return httpx.Response(
                    200, json={"workflow": {"id": "fixture-workflow", "inputs": []}}
                )
            return previous(request)

        self.handler = respond
        origin = self.session.capture(self.scene, self.target)
        task = self.session.quote_workflow("fixture-workflow", {}, origin=origin)
        quote = task.result(5)
        completion = self.session.drain()[0]
        self.assertIsNone(completion.error)
        self.assertIs(completion.result, quote)
        delivered = []
        self.session.deliver(
            completion, lambda value, scene, target: delivered.append((value, scene, target))
        )
        self.assertEqual(delivered, [(quote, self.scene, self.target)])
        prepared = self.session.prepare_quote(quote)
        self.assertEqual(prepared.intent.origin, origin)
        with self.assertRaises(ValueError):
            self.session.prepare_quote(quote)
        self.assertEqual([r.url.params.get("dryRun") for r in self.calls], [None, "true"])

    def test_frame_change_while_fetching_quote_schema_stops_estimation(self):
        import httpx

        entered, release = threading.Event(), threading.Event()

        def respond(request):
            self.calls.append(request)
            entered.set()
            self.assertTrue(release.wait(5))
            return httpx.Response(200, json={"workflow": {"id": "fixture-workflow", "inputs": []}})

        self.handler = respond
        origin = self.session.capture(self.scene, self.target)
        task = self.session.quote_workflow("fixture-workflow", {}, origin=origin)
        try:
            self.assertTrue(entered.wait(5))
            self.scene.frame_set(self.scene.frame_current + 1)
        finally:
            release.set()
        with self.assertRaises(ValueError):
            task.result(5)
        completion = self.session.drain()[0]
        self.assertIsNotNone(completion.error)
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(self.calls[0].method, "GET")
        self.assertEqual(self.store.records(), ())
