# SPDX-FileCopyrightText: 2026 Scenario Inc.
# SPDX-License-Identifier: GPL-3.0-or-later
"""Installed Play, Play in Blender, Play audio and waveform controls for saved shared results.

Waveforms decode in the real offline Blender child. Players are patched: the
system player launcher and the animation player process are recorded, never
launched. Play audio starts the real offline audio player child, running the
installed worker with a recording output instead of a sound device, so nothing
is audible. Nothing contacts Scenario; drawing is checked through recording
layouts, not physical input.
"""

import hashlib
import io
import math
import os
import stat
import struct
import subprocess
import tempfile
import threading
import time
import unittest
import wave
from concurrent.futures import CancelledError
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import blf
import bpy
from helpers import (
    draw_in_studio,
    draw_job_panels,
    drawn_texts,
    online_access,
    submodule,
    temp_credentials,
)
from test_audio_player import notes, recording_spec

MP4 = b"\x00\x00\x00\x18ftypisom\x00\x00\x02\x00isomiso2" + b"\x00" * 64


def tone(seconds=0.25, rate=8000, amplitude=0.5, channels=1):
    """Synthetic PCM: a 200 Hz tone generated here, never recorded media."""
    frames = int(seconds * rate)
    values = [
        round(32767 * amplitude * math.sin(2 * math.pi * 200 * frame / rate))
        for frame in range(frames)
        for _channel in range(channels)
    ]
    stream = io.BytesIO()
    with wave.open(stream, "wb") as sound:
        sound.setparams((channels, 2, rate, 0, "NONE", "not compressed"))
        sound.writeframes(struct.pack(f"<{len(values)}h", *values))
    return stream.getvalue()


def text_width(line, scale):
    """Pixels Blender's interface font takes for a label line at this interface scale."""
    blf.size(0, bpy.context.preferences.ui_styles[0].widget.points * scale)
    return blf.dimensions(0, line)[0]


# Interface units of the sidebar that the waveform box's status text cannot use,
# measured in the physical desktop check (Blender 5.1.2, macOS Retina, sidebar
# with its category tabs) from the region's edges to the first status line's
# text and to the box's right content edge. Wider lines would be clipped.
LABEL_MARGIN = 100


class Layout:
    """Records draw calls, including nested rows and boxes, in drawing order."""

    def __init__(self, calls=None):
        self.calls = [] if calls is None else calls

    def box(self):
        self.calls.append(("box",))
        return self

    def row(self, align=False):
        self.calls.append(("row",))
        return self

    def label(self, *, text, icon="NONE"):
        self.calls.append(("label", text, icon))

    def operator(self, idname, *, text="", icon="NONE", emboss=True):
        properties = {}
        self.calls.append(("operator", idname, text, icon, properties))
        return _Properties(properties)

    def template_icon(self, *, icon_value, scale):
        self.calls.append(("icon", icon_value, scale))


class _Properties:
    def __init__(self, properties):
        object.__setattr__(self, "_values", properties)

    def __setattr__(self, name, value):
        self._values[name] = value


def preferences(ui_scale, **others):
    """Synthetic preferences with this custom-interface scale and Blender's text styles."""
    return SimpleNamespace(
        system=SimpleNamespace(ui_scale=ui_scale),
        ui_styles=bpy.context.preferences.ui_styles,
        **others,
    )


class FakePlayer:
    """Stands in for Blender's animation player or a system player launcher process."""

    def __init__(self, command, code=None, **options):
        self.command, self.options, self.code = command, options, code

    def poll(self):
        return self.code


class ResultMediaTests(unittest.TestCase):
    def setUp(self):
        import httpx

        self.runtime = submodule("blender.runtime")
        self.media = submodule("blender.result_media")
        self.recovery = submodule("blender.job_recovery")
        self.storemod = submodule("core.jobs.store")
        self.transfers = submodule("core.jobs.transfers")
        self.module = submodule("blender.job_session")
        self.enterContext(patch.object(self.runtime, "state", self.runtime.RuntimeState()))
        self.enterContext(online_access(False))
        self.prefs = self.enterContext(temp_credentials())
        source = self.prefs.credential_source
        self.addCleanup(setattr, self.prefs, "credential_source", source)
        self.prefs.credential_source = "PREFERENCES"
        root = self.enterContext(tempfile.TemporaryDirectory(dir=bpy.utils.resource_path("USER")))
        self.root = Path(root).resolve()
        self.enterContext(
            patch.object(
                self.runtime,
                "paths",
                return_value=SimpleNamespace(state_dir=self.root, cache_dir=self.root / "cache"),
            )
        )
        api = submodule("core.api.sdk_adapter")
        self.requests, self.sessions = [], []
        catalog_type, session_type = self.runtime.SDKCatalog, self.runtime.JobSession

        def respond(request):
            self.requests.append(request)
            raise AssertionError("Saved media controls must not contact Scenario")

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
        # System player launchers exit at once unless a test keeps them running.
        self.opened, self.launchers, self.launcher_code = [], [], 0
        self.system_open = self.media._system_open
        self.enterContext(patch.object(self.media, "_system_open", side_effect=self.open))
        self.players = []
        # subprocess is shared: only the animation player is faked, while the
        # offline waveform decoder still starts its real child process.
        self.popen = subprocess.Popen
        self.enterContext(patch.object(subprocess, "Popen", side_effect=self.launch))
        self.media.controller.retire()
        self.addCleanup(self.cleanup)

    def open(self, path):
        self.opened.append(path)
        launcher = FakePlayer(["open", path], code=self.launcher_code)
        self.launchers.append(launcher)
        return launcher

    def launch(self, command, **options):
        if len(command) != 3 or command[1] != "-a":
            return self.popen(command, **options)
        player = FakePlayer(command, **options)
        self.players.append(player)
        return player

    def cleanup(self):
        for player in (*self.players, *self.launchers):
            player.code = 0
        # Audio children are processes: wait for each before the next test.
        for listener in self.media.controller._listeners:
            listener.player.wait()
        self.media.controller.poll()
        self.media.controller.retire()
        self.runtime.state.reset()
        for session in self.sessions:
            session.shutdown()

    def saved(self, assets, request_id="request"):
        """A READY job whose receipts match private local bytes; the projected view."""
        m = self.storemod
        store = self.runtime.ensure_job_store()
        session = self.runtime.ensure_job_session()
        current = store.create(
            m.JobIntent(
                request_id,
                store.scope,
                m.JobOrigin("file", "scene", "revision"),
                "model",
                "model",
                "a" * 64,
                "b" * 64,
                "0.10000000000000001",
            )
        )
        for state in (m.JobState.SUBMITTING, m.JobState.REMOTE, m.JobState.SUCCEEDED):
            current = store.transition(
                request_id,
                expected_revision=current.revision,
                state=state,
                remote_job_id="remote" if state == m.JobState.REMOTE else None,
            )
        manifest = tuple(
            m.ResultAsset(asset_id, name, media_type, len(data))
            for asset_id, name, media_type, data in assets
        )
        current = store.set_results(request_id, manifest, expected_revision=current.revision)
        current = store.transition(
            request_id, expected_revision=current.revision, state=m.JobState.DOWNLOADING
        )
        directory = session._coordinator._results._directory(current)
        for item, (*_, data) in zip(manifest, assets, strict=True):
            (directory / item.name).write_bytes(data)
            receipt = self.transfers.DownloadedResult(
                item.name, len(data), hashlib.sha256(data).hexdigest()
            )
            current = store.record_download(
                request_id, item.asset_id, receipt, expected_revision=current.revision
            )
        store.transition(request_id, expected_revision=current.revision, state=m.JobState.READY)
        self.results = directory
        owner = self.runtime.inspect_model_jobs()
        return owner.views[request_id]

    def control(self, view, key):
        (item,) = [item for item in self.recovery.result_actions(view) if item.key == key]
        return item

    def args(self, view, key):
        return dict(self.control(view, key).properties)

    def settle(self, predicate, timeout=30):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            # The same maintenance entry points as GUI timers.
            self.module.reap_retired()
            self.media.controller.poll()
            if predicate():
                return
            time.sleep(0.01)
        selected = self.media.controller.selection
        detail = None if selected is None else (selected.status, selected.message)
        self.fail(f"Saved media did not settle: {detail}")

    def play(self, view, key):
        args = self.args(view, key)
        self.media.controller.play(
            args["context_id"],
            args["request_id"],
            args["expected_revision"],
            args["asset_id"],
            args["player"],
        )
        self.settle(lambda: self.media.controller._play is None)

    def waveform(self, view, key="waveform:sound"):
        self.assertEqual(
            bpy.ops.scenario.preview_saved_waveform(**self.args(view, key)), {"FINISHED"}
        )
        return self.media.controller.selection

    def playback_root(self):
        return self.root / "cache" / "media-playback"

    def copies(self):
        root = self.playback_root()
        return sorted(path.name for path in root.iterdir()) if root.exists() else []

    # -- descriptors --------------------------------------------------------

    def test_restarted_rows_offer_play_and_waveform_from_their_media_types(self):
        view = self.saved(
            [
                ("clip", "clip.mp4", "video/mp4", MP4),
                ("sound", "sound.wav", "audio/wav", tone()),
            ]
        )
        # Saved without a lane: a generic row of the kind its results establish.
        self.assertEqual((view.lane, view.kind), ("model", "video"))
        labels = [item.label for item in self.recovery.result_actions(view)]
        self.assertEqual(
            labels,
            [
                "Add video strip (1)",
                "Add audio strip (2)",
                "Set as camera background (1)",
                "Play video (1)",
                "Play in Blender (1)",
                "Play audio (2)",
                "Waveform (2)",
                "Open in system player (2)",
                "Downloaded result awaits application review",
            ],
        )
        layout = Layout()
        self.recovery.draw_controls(layout, view)
        rows = [index for index, call in enumerate(layout.calls) if call == ("row",)]
        self.assertEqual(len(rows), 3)
        operators = [call[2] for call in layout.calls if call[0] == "operator"]
        self.assertEqual(operators, labels[:-1])
        # No player and no audio in background Blender.
        self.assertFalse(bpy.ops.scenario.play_saved_media.poll())
        self.assertFalse(bpy.ops.scenario.play_saved_audio.poll())
        self.assertEqual(self.requests, [])

    # -- play -----------------------------------------------------------------

    def test_play_opens_a_private_canonical_copy_and_reuses_it(self):
        view = self.saved([("clip", "run.command", "video/mp4", MP4)])
        self.play(view, "play:clip")
        (opened,) = self.opened
        path = Path(opened)
        self.assertEqual(path.name, "media.mp4")
        self.assertTrue(path.parent.name.startswith("play-"))
        self.assertEqual(path.parent.parent.resolve(), self.playback_root().resolve())
        self.assertFalse(path.resolve().is_relative_to(self.results.resolve()))
        self.assertEqual(path.read_bytes(), MP4)
        if os.name != "nt":
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o400)
            self.assertEqual(stat.S_IMODE(path.parent.stat().st_mode), 0o700)
        self.assertIn("system player", self.runtime.state.last_message)
        self.play(view, "play:clip")
        self.assertEqual(self.opened, [opened, opened])
        self.assertEqual(len(self.copies()), 1)
        self.assertEqual((self.results / "run.command").read_bytes(), MP4)
        self.assertEqual(self.requests, [])

    def test_play_in_blender_starts_a_scrubbed_animation_player_that_pins_its_copy(self):
        view = self.saved(
            [
                ("clip", "clip.mp4", "video/mp4", MP4),
                ("sound", "sound.wav", "audio/wav", tone()),
            ]
        )
        with patch.dict(os.environ, {"SCENARIO_API_KEY": "launch-key"}):
            self.play(view, "play_in_blender:clip")
        (player,) = self.players
        binary, flag, path = player.command
        self.assertEqual(flag, "-a")
        self.assertEqual(Path(binary).resolve(), Path(bpy.app.binary_path).resolve())
        self.assertEqual(Path(path).name, "media.mp4")
        self.assertEqual(player.options["cwd"], str(Path(path).parent))
        self.assertNotIn("SCENARIO_API_KEY", player.options["env"])
        self.assertFalse(any(key.upper().startswith("PYTHON") for key in player.options["env"]))
        for stream in ("stdin", "stdout", "stderr"):
            self.assertIs(player.options[stream], subprocess.DEVNULL)
        # A full cache never evicts the copy a running player reads.
        with patch.object(self.media, "COPY_LIMIT", 1):
            self.play(view, "system_player:sound")
            self.assertTrue(Path(path).is_file())
            self.assertEqual(len(self.copies()), 2)
            player.code = 0
            self.media.controller.poll()
            self.assertFalse(Path(path).exists())
        self.assertEqual(len(self.copies()), 1)
        with self.assertRaisesRegex(self.media.MediaError, "video"):
            args = self.args(view, "system_player:sound")
            self.media.controller.play(
                args["context_id"], "request", args["expected_revision"], "sound", "BLENDER"
            )

    def test_the_oldest_unused_copy_is_evicted_before_a_new_one(self):
        view = self.saved(
            [
                ("clip", "clip.mp4", "video/mp4", MP4),
                ("sound", "sound.wav", "audio/wav", tone()),
            ]
        )
        with patch.object(self.media, "COPY_LIMIT", 1):
            self.play(view, "play:clip")
            (first,) = self.copies()
            self.play(view, "system_player:sound")
            (second,) = self.copies()
        self.assertNotEqual(first, second)
        # The lane discarded the evicted copy, so the controller stops tracking it.
        self.assertEqual(self.media.controller._evicted, [])
        self.assertEqual([Path(path).name for path in self.opened], ["media.mp4", "media.wav"])

    def test_trimming_after_a_player_exits_keeps_the_copy_a_pending_play_reuses(self):
        view = self.saved(
            [
                ("clip", "clip.mp4", "video/mp4", MP4),
                ("sound", "sound.wav", "audio/wav", tone()),
            ]
        )
        controller = self.media.controller
        with patch.object(self.media, "COPY_LIMIT", 1):
            self.play(view, "play_in_blender:clip")  # Pinned by its running player.
            self.launcher_code = None  # The system player launcher keeps running.
            self.play(view, "system_player:sound")  # Over the limit, pinned by its launcher.
            reused = self.opened[-1]
            self.assertEqual(len(self.copies()), 2)
            args = self.args(view, "system_player:sound")
            task = controller.play(
                args["context_id"], "request", args["expected_revision"], "sound", "SYSTEM"
            )
            # The lane hands back the cached copy, then its launcher exits before
            # the timer opens it: trimming back to the limit must keep that copy.
            self.assertIs(task.result(10), controller._play.reuse)
            self.launchers[-1].code = 0
            controller.poll()
        self.assertIsNone(controller._play)
        self.assertEqual(self.opened, [reused, reused])
        self.assertTrue(Path(reused).is_file())
        self.assertIn("system player", self.runtime.state.last_message)
        self.assertEqual(len(self.copies()), 2)

    def test_at_most_two_animation_players_run_at_once(self):
        view = self.saved([("clip", "clip.mp4", "video/mp4", MP4)])
        self.play(view, "play_in_blender:clip")
        self.play(view, "play_in_blender:clip")
        self.assertEqual(len(self.players), 2)
        args = self.args(view, "play_in_blender:clip")
        with self.assertRaisesRegex(self.media.MediaError, "Close"):
            self.media.controller.play(
                args["context_id"], "request", args["expected_revision"], "clip", "BLENDER"
            )
        self.players[0].code = 0
        self.play(view, "play_in_blender:clip")
        self.assertEqual(len(self.players), 3)

    def test_a_tampered_saved_file_is_reported_and_controls_remain(self):
        view = self.saved([("clip", "clip.mp4", "video/mp4", MP4)])
        (self.results / "clip.mp4").write_bytes(MP4[:-1] + b"\x01")
        self.play(view, "play:clip")
        self.assertEqual(self.opened, [])
        self.assertIn("no longer matches its receipt", self.runtime.state.last_message)
        self.assertEqual(self.copies(), [])
        self.assertIn("Play video (1)", [item.label for item in self.recovery.result_actions(view)])

    def test_stale_foreign_or_unsupported_requests_are_refused_before_copying(self):
        view = self.saved(
            [
                ("clip", "clip.mp4", "video/mp4", MP4),
                ("image", "image.png", "image/png", b"\x89PNG\r\n\x1a\n" + b"\x00" * 32),
            ]
        )
        args = self.args(view, "play:clip")
        controller = self.media.controller
        cases = {
            "connection": (dict(args, context_id="another-context"), "SYSTEM"),
            "revision": (dict(args, expected_revision=args["expected_revision"] + 1), "SYSTEM"),
            "image": (dict(args, asset_id="image"), "SYSTEM"),
            "missing": (dict(args, asset_id="absent"), "SYSTEM"),
            "player": (args, "OTHER"),
        }
        for name, (values, player) in cases.items():
            with self.subTest(name=name), self.assertRaises(self.media.MediaError):
                controller.play(
                    values["context_id"],
                    values["request_id"],
                    values["expected_revision"],
                    values["asset_id"],
                    player,
                )
        with patch.object(self.media, "_blender_binary", return_value=None):
            with self.assertRaisesRegex(self.media.MediaError, "executable"):
                controller.play(
                    args["context_id"], "request", args["expected_revision"], "clip", "BLENDER"
                )
        self.assertEqual(self.copies(), [])
        self.assertIsNone(controller._play)

    def test_a_late_copy_after_a_connection_change_is_discarded_unopened(self):
        view = self.saved([("clip", "clip.mp4", "video/mp4", MP4)])
        args = self.args(view, "play:clip")
        task = self.media.controller.play(
            args["context_id"], "request", args["expected_revision"], "clip", "SYSTEM"
        )
        task.result(10)
        self.runtime.state.reset()  # Credentials, project or file changed.
        self.settle(lambda: not self.media.controller.loading)
        self.assertEqual(self.opened, [])
        self.assertEqual(self.copies(), [])

    def test_retirement_and_file_load_remove_copies_except_a_running_players(self):
        view = self.saved([("clip", "clip.mp4", "video/mp4", MP4)])
        self.play(view, "play:clip")
        self.assertEqual(len(self.copies()), 1)
        self.media._file_load(None)
        self.assertEqual(self.copies(), [])
        view = self.runtime.inspect_model_jobs().views["request"]
        self.play(view, "play_in_blender:clip")
        self.runtime.state.reset()
        self.assertEqual(len(self.copies()), 1)  # Its player still reads it.
        self.players[-1].code = 0
        self.media.controller.poll()
        self.assertEqual(self.copies(), [])

    def test_a_player_that_exits_after_a_file_load_releases_its_copy(self):
        view = self.saved([("clip", "clip.mp4", "video/mp4", MP4)])
        self.play(view, "play_in_blender:clip")
        self.media._file_load(None)
        self.assertEqual(len(self.copies()), 1)  # Its player still reads it.
        # The player exits before any timer tick reaps it; unregistering then
        # must not mistake it for a running player and leave its copy behind.
        self.players[-1].code = 0
        self.media.controller.shutdown()
        self.assertEqual(self.copies(), [])

    def test_retirement_removes_a_copy_evicted_for_a_play_the_lane_never_ran(self):
        view = self.saved(
            [
                ("clip", "clip.mp4", "video/mp4", MP4),
                ("sound", "sound.wav", "audio/wav", tone()),
            ]
        )
        controller = self.media.controller
        session = self.runtime.state.job_session
        coordinator = session._coordinator
        original = coordinator.prepare_result_previews
        entered, release = threading.Event(), threading.Event()

        def held(*args, **kwargs):
            entered.set()
            if not release.wait(10):
                raise AssertionError("The test did not release the preview lane")
            return original(*args, **kwargs)

        self.addCleanup(release.set)
        with patch.object(self.media, "COPY_LIMIT", 1):
            self.play(view, "play:clip")
            (evicted,) = self.copies()
            with patch.object(coordinator, "prepare_result_previews", side_effect=held):
                # A still poll holds the lane, so the next Play's command, which
                # first discards the copy that Play evicts, waits in the queue.
                session.result_previews.request("request", asset_ids=("sound",))
                self.settle(entered.is_set)
                args = self.args(view, "system_player:sound")
                task = controller.play(
                    args["context_id"], "request", args["expected_revision"], "sound", "SYSTEM"
                )
                self.assertEqual(self.copies(), [evicted])
                # A credential change retires the controller, then deactivation
                # cancels the queued command before it discards anything.
                self.runtime.state.reset()
                release.set()
                self.settle(lambda: task.done() and not controller.loading)
        with self.assertRaises(CancelledError):
            task.result(0)
        self.assertEqual(len(self.opened), 1)
        self.assertEqual(self.copies(), [])

    def test_the_update_timer_survives_file_loads(self):
        # Blender drops nonpersistent timers on a file load, which would leave a
        # running animation player unreaped. Background Blender registers none.
        registered = []
        timers = SimpleNamespace(
            is_registered=lambda function: False,
            unregister=lambda function: None,
            register=lambda function, **options: registered.append((function, options)),
        )
        app = SimpleNamespace(background=False, timers=timers)
        with patch.object(self.media, "bpy", SimpleNamespace(app=app)):
            self.media._start_timer()
        self.assertEqual(
            registered,
            [
                (
                    self.media._tick,
                    {"first_interval": self.media.LOADING_INTERVAL, "persistent": True},
                )
            ],
        )

    def test_a_failed_redraw_keeps_the_update_timer_running(self):
        view = self.saved([("clip", "clip.mp4", "video/mp4", MP4)])
        self.play(view, "play_in_blender:clip")
        controller = self.media.controller
        with (
            patch.object(controller, "poll", return_value=True),
            patch.object(self.media, "_redraw", side_effect=RuntimeError("no screen")),
            self.assertLogs("blender_master", "WARNING"),
        ):
            # A running player still needs reaping, so the timer keeps its interval.
            self.assertEqual(self.media._tick(), self.media.IDLE_INTERVAL)

    # -- audio playback -------------------------------------------------------

    def fake_output(self, seconds=60):
        """Play audio with the installed worker and a recording output, never a device."""
        directory = Path(tempfile.mkdtemp(dir=self.root))
        spec, record = recording_spec(directory, seconds=seconds)
        self.enterContext(patch.object(self.runtime, "audio_device", return_value="Test"))
        self.enterContext(patch.object(self.runtime, "audio_player_spec", return_value=spec))
        return record

    def listen(self, view, key):
        args = self.args(view, key)
        return self.media.controller.play(
            args["context_id"],
            args["request_id"],
            args["expected_revision"],
            args["asset_id"],
            "LISTEN",
        )

    def phase(self, asset_id):
        """The phase of the newest playback child of ``asset_id``, or None."""
        listeners = [item for item in self.media.controller._listeners if item.asset_id == asset_id]
        return listeners[-1].player.phase if listeners else None

    def listen_root(self):
        return self.root / "cache" / "audio-player"

    def test_play_audio_plays_a_private_copy_inside_blender_and_stop_ends_it(self):
        players = submodule("core.jobs.audio_player")
        record = self.fake_output()
        sound = tone()
        view = self.saved([("sound", "sound.wav", "audio/wav", sound)])
        saved = self.runtime.state.job_store.get("request")
        data = (len(bpy.data.sounds), len(bpy.data.objects), len(bpy.data.scenes))
        controller = self.media.controller
        self.listen(view, "play:sound")
        # Stop replaces Play while the private copy is prepared.
        stop = self.control(view, "stop_audio:sound")
        self.assertEqual(
            (stop.label, stop.operator), ("Stop audio (1)", "scenario.stop_saved_audio")
        )
        self.settle(lambda: self.phase("sound") == players.PLAYING)
        (listener,) = controller._listeners
        self.assertEqual(listener.label, "audio (1)")
        self.assertIn("Playing saved audio (1)", self.runtime.state.last_message)
        self.assertEqual(controller.interval(), self.media.PLAYING_INTERVAL)
        path = listener.copy.path
        self.assertEqual(path.name, "media.wav")
        # The copy keeps Python's extended \\?\ namespace on Windows; Blender only
        # receives the ordinary path, so compare the files themselves.
        self.assertTrue(os.path.samefile(path.parent.parent, self.playback_root()))
        self.assertEqual(path.read_bytes(), sound)
        if os.name != "nt":
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o400)
        (directory,) = self.listen_root().iterdir()
        self.assertTrue(directory.name.startswith("listen-"))
        self.assertEqual(notes(record), [("device", "Test"), ("play", 8000.0, 1)])
        self.assertEqual(self.opened, [])  # No other app opened.
        properties = dict(self.control(view, "stop_audio:sound").properties)
        self.assertNotIn("expected_revision", properties)
        self.assertEqual(bpy.ops.scenario.stop_saved_audio(**properties), {"FINISHED"})
        self.assertEqual(listener.player.phase, players.STOPPED)
        self.assertEqual(self.runtime.state.last_message, "Stopped saved audio (1)")
        self.assertEqual(self.control(view, "play:sound").label, "Play audio (1)")
        self.settle(lambda: not controller._listeners)
        self.assertEqual(list(self.listen_root().iterdir()), [])
        self.assertTrue(path.is_file())  # Kept for reuse like any player copy.
        # Offline (Online Access is disabled for these tests), nothing saved or
        # applied changes and no service request was made.
        self.assertEqual(self.runtime.state.job_store.get("request"), saved)
        self.assertEqual((self.results / "sound.wav").read_bytes(), sound)
        self.assertEqual((len(bpy.data.sounds), len(bpy.data.objects), len(bpy.data.scenes)), data)
        self.assertFalse(bpy.app.online_access)
        self.assertEqual(self.requests, [])

    def test_saved_audio_that_ends_turns_stop_back_into_play(self):
        players = submodule("core.jobs.audio_player")
        self.fake_output(seconds=0.3)
        view = self.saved([("sound", "sound.wav", "audio/wav", tone())])
        self.listen(view, "play:sound")
        self.settle(lambda: self.phase("sound") == players.PLAYING)
        self.settle(lambda: self.runtime.state.last_message == "Saved audio (1) finished playing")
        self.assertNotEqual(self.phase("sound"), players.PLAYING)
        self.assertEqual(self.control(view, "play:sound").label, "Play audio (1)")
        self.settle(lambda: not self.media.controller._listeners)
        self.assertEqual(list(self.listen_root().iterdir()), [])

    def test_a_second_play_stops_the_first_at_once_and_plays_only_the_latest(self):
        players = submodule("core.jobs.audio_player")
        record = self.fake_output()
        view = self.saved(
            [
                ("first", "first.wav", "audio/wav", tone(amplitude=0.25)),
                ("second", "second.wav", "audio/wav", tone(rate=16000, amplitude=0.75)),
            ]
        )
        controller = self.media.controller
        self.listen(view, "play:first")
        self.settle(lambda: self.phase("first") == players.PLAYING)
        (first,) = controller._listeners
        self.listen(view, "play:second")
        # The first sound stops before the second copy is even ready.
        self.assertEqual(first.player.phase, players.STOPPED)
        self.assertEqual(self.control(view, "play:first").label, "Play audio (1)")
        self.assertEqual(self.control(view, "stop_audio:second").label, "Stop audio (2)")
        self.settle(
            lambda: self.phase("second") == players.PLAYING and first not in controller._listeners
        )
        self.assertEqual([item.asset_id for item in controller._listeners], ["second"])
        plays = [item for item in notes(record) if item[0] == "play"]
        self.assertEqual(plays, [("play", 8000.0, 1), ("play", 16000.0, 1)])
        # A Stop drawn for the first result never stops the second.
        args = self.args(view, "play:first")
        self.assertFalse(controller.stop_listening(args["context_id"], "request", "first"))
        self.assertEqual(self.phase("second"), players.PLAYING)

    def hold_lane(self):
        """Hold the preview lane with a still poll, so Play commands wait in its queue."""
        session = self.runtime.state.job_session
        coordinator = session._coordinator
        original = coordinator.prepare_result_previews
        entered, release = threading.Event(), threading.Event()

        def held(*args, **kwargs):
            entered.set()
            if not release.wait(10):
                raise AssertionError("The test did not release the preview lane")
            return original(*args, **kwargs)

        self.addCleanup(release.set)
        patcher = patch.object(coordinator, "prepare_result_previews", side_effect=held)
        patcher.start()
        self.addCleanup(patcher.stop)
        return session, entered, release

    def test_a_late_copy_never_starts_audio(self):
        players = submodule("core.jobs.audio_player")
        controller = self.media.controller
        for change in ("replaced", "connection"):
            with self.subTest(change=change):
                record = self.fake_output()
                request_id = f"request-{change}"
                view = self.saved(
                    [
                        ("first", "first.wav", "audio/wav", tone(amplitude=0.25)),
                        ("second", "second.wav", "audio/wav", tone(rate=16000)),
                    ],
                    request_id=request_id,
                )
                session, entered, release = self.hold_lane()
                session.result_previews.request(request_id, asset_ids=("first",))
                self.settle(entered.is_set)
                late = self.listen(view, "play:first")
                if change == "replaced":
                    self.listen(view, "play:second")
                else:
                    self.runtime.state.reset()  # Credentials, project or file changed.
                release.set()
                self.settle(lambda late=late: late.done() and not controller.loading)
                if change == "replaced":
                    self.settle(lambda: self.phase("second") == players.PLAYING)
                    self.assertEqual(notes(record), [("device", "Test"), ("play", 16000.0, 1)])
                else:
                    self.assertEqual(controller._listeners, [])
                    self.assertEqual(notes(record), [])
                self.assertIsNone(self.phase("first"))
                controller.retire()
                self.settle(lambda: not controller._listeners)
                self.runtime.state.reset()

    def test_undecodable_saved_audio_reports_an_error_and_keeps_its_controls(self):
        record = self.fake_output()
        view = self.saved([("sound", "sound.mp3", "audio/mpeg", b"ID3\x04" + b"\x00" * 128)])
        self.listen(view, "play:sound")
        self.settle(
            lambda: self.runtime.state.last_message == "Blender could not decode this audio"
        )
        self.settle(lambda: not self.media.controller._listeners)
        self.assertEqual(notes(record), [])  # No output was opened.
        labels = [item.label for item in self.recovery.result_actions(view)]
        for label in ("Play audio (1)", "Waveform (1)", "Open in system player (1)"):
            self.assertIn(label, labels)
        self.assertEqual(list(self.listen_root().iterdir()), [])

    def test_play_audio_refuses_without_an_executable_an_output_or_audio(self):
        view = self.saved(
            [
                ("clip", "clip.mp4", "video/mp4", MP4),
                ("sound", "sound.wav", "audio/wav", tone()),
            ]
        )
        args = self.args(view, "play:sound")
        controller = self.media.controller

        def listen(asset_id="sound"):
            controller.play(
                args["context_id"], "request", args["expected_revision"], asset_id, "LISTEN"
            )

        with (
            patch.object(self.runtime, "audio_device", return_value="CoreAudio"),
            patch.object(self.runtime, "audio_player_spec", return_value=None),
            self.assertRaisesRegex(self.media.MediaError, "executable"),
        ):
            listen()
        for device in ("None", ""):
            with (
                self.subTest(device=device),
                patch.object(self.runtime, "audio_device", return_value=device),
                self.assertRaisesRegex(self.media.MediaError, "Preferences"),
            ):
                listen()
        with self.assertRaisesRegex(self.media.MediaError, "audio"):
            listen("clip")
        with self.assertRaises(self.media.MediaError):
            controller.play("another", "request", args["expected_revision"], "sound", "LISTEN")
        self.assertIsNone(controller._play)
        self.assertEqual(controller._listeners, [])
        self.assertEqual(self.copies(), [])

    def test_file_load_retirement_and_unregister_stop_audio_and_clean_up(self):
        players = submodule("core.jobs.audio_player")
        self.fake_output()
        view = self.saved([("sound", "sound.wav", "audio/wav", tone())])
        controller = self.media.controller
        # Directory removal and the sweep happen on each player's watcher thread,
        # never on Blender's main thread, which only reads the players' memory.
        removals, remove = [], players._remove

        def record(root, directory):
            removals.append(threading.current_thread() is threading.main_thread())
            return remove(root, directory)

        self.enterContext(patch.object(players, "_remove", side_effect=record))
        for end in ("file-load", "connection", "unregister"):
            with self.subTest(end=end):
                self.listen(view, "play:sound")
                self.settle(lambda: self.phase("sound") == players.PLAYING)
                (listener,) = controller._listeners
                if end == "file-load":
                    self.media._file_load(None)
                elif end == "connection":
                    self.runtime.state.reset()
                else:
                    controller.shutdown()
                    # Unregistering waits: the child is gone and its directory
                    # removed before it returns.
                    self.assertTrue(listener.player.exited)
                    self.assertTrue(listener.player.released)
                    self.assertFalse(listener.player.directory.exists())
                    self.assertEqual(controller._listeners, [])
                self.assertEqual(listener.player.phase, players.STOPPED)
                self.settle(lambda: not controller._listeners)
                self.assertEqual(list(self.listen_root().iterdir()), [])
                self.assertEqual(self.copies(), [])
                view = self.runtime.inspect_model_jobs().views["request"]
        self.assertGreaterEqual(len(removals), 3)
        self.assertNotIn(True, removals)

    def test_unregistering_keeps_and_reports_a_child_that_does_not_exit(self):
        players = submodule("core.jobs.audio_player")
        controller = self.media.controller

        class Survivor:
            """Stands in for a child that outlives termination and the kill."""

            phase, reason, seconds = players.STOPPED, "", None
            active = released = False
            waits = 0

            def poll(self):
                return False

            def stop(self):
                pass

            def wait(self, timeout=players.STOP_GRACE):
                Survivor.waits += 1
                return False

        survivor = self.media.Listening(
            "context", None, "request", "sound", "audio (1)", object(), Survivor()
        )
        controller._listeners.append(survivor)
        self.addCleanup(controller._listeners.remove, survivor)
        with self.assertLogs("blender_master", "WARNING") as logs:
            controller.shutdown()
        self.assertEqual(Survivor.waits, 1)
        # Kept, not dropped: nothing loses track of a still running child.
        self.assertIn(survivor, controller._listeners)
        (line,) = logs.output
        self.assertIn("did not exit", line)
        self.assertNotIn(str(self.root), line)
        self.assertNotIn("request", line)

    def test_drawing_never_starts_or_stops_audio(self):
        players = submodule("core.jobs.audio_player")
        self.fake_output()
        view = self.saved([("sound", "sound.wav", "audio/wav", tone())])
        controller = self.media.controller
        store = self.runtime.state.job_store
        refuse = AssertionError("drawing started, stopped or polled audio")

        def draw():
            layout = Layout()
            with (
                patch.object(players, "start", side_effect=refuse),
                patch.object(players.AudioPlayer, "stop", side_effect=refuse),
                patch.object(players.AudioPlayer, "poll", side_effect=refuse),
                patch.object(players.AudioPlayer, "wait", side_effect=refuse),
                patch.object(subprocess, "Popen", side_effect=refuse),
                patch.object(store, "get", side_effect=refuse),
                patch.object(self.runtime, "ensure_job_session", side_effect=refuse),
                patch.object(os, "open", side_effect=refuse),
                patch.object(os, "stat", side_effect=refuse),
                patch.object(os, "lstat", side_effect=refuse),
            ):
                self.recovery.draw_controls(layout, view)
            return [call[2] for call in layout.calls if call[0] == "operator"]

        self.listen(view, "play:sound")
        pending = controller._play
        self.assertIn("Stop audio (1)", draw())  # While the copy is prepared.
        self.assertIs(controller._play, pending)
        self.assertEqual(controller._listeners, [])
        self.settle(lambda: self.phase("sound") == players.PLAYING)
        (listener,) = controller._listeners
        self.assertIn("Stop audio (1)", draw())
        with (
            patch.object(players.AudioPlayer, "stop", side_effect=refuse),
            patch.object(players.AudioPlayer, "poll", side_effect=refuse),
        ):
            _, jobs, _, _ = draw_job_panels()
        self.assertIn("Stop audio (1)", drawn_texts(jobs))
        self.assertEqual(listener.player.phase, players.PLAYING)
        self.assertFalse(listener.player.exited)
        self.assertEqual(controller._listeners, [listener])

    # -- waveform -------------------------------------------------------------

    def test_waveform_decodes_offline_and_draws_from_cached_state(self):
        sound = tone()
        view = self.saved([("sound", "sound.wav", "audio/wav", sound)])
        record = self.runtime.state.job_store.get("request")
        selected = self.waveform(view)
        self.assertEqual(selected.status, "LOADING")
        self.settle(lambda: selected.status != "LOADING")
        self.assertEqual(selected.status, "READY", selected.message)
        self.assertEqual(selected.label, "Audio (1)")
        self.assertEqual(
            selected.message,
            "Verified saved audio\u00a0· 0.25\u00a0s\u00a0· Mono\u00a0· 8\u00a0kHz",
        )
        self.assertGreaterEqual(selected.icon_id, 0)  # Background builds have no drawable ID.
        icon = self.media.controller._previews["waveform"]
        self.assertEqual(tuple(icon.image_size), (256, 96))
        self.assertGreater(max(icon.image_pixels_float), 0)
        self.assertAlmostEqual(selected.envelope.overall_peak, 0.5, delta=0.01)
        self.assertEqual((self.results / "sound.wav").read_bytes(), sound)
        self.assertEqual(self.runtime.state.job_store.get("request"), record)
        self.assertEqual(self.requests, [])
        layout = Layout()
        store = self.runtime.state.job_store
        refuse = AssertionError("drawing read or started jobs")
        with (
            patch.object(store, "get", side_effect=refuse),
            patch.object(self.runtime, "ensure_job_session", side_effect=refuse),
            patch.object(os, "open", side_effect=refuse),
            patch.object(os, "stat", side_effect=refuse),
            patch.object(os, "lstat", side_effect=refuse),
        ):
            self.recovery.draw_controls(layout, view)
        box = layout.calls.index(("box",))
        self.assertEqual(layout.calls[box + 2][:3], ("label", "Waveform: Audio (1)", "SOUND"))
        self.assertEqual(layout.calls[box + 3][:2], ("operator", "scenario.close_saved_waveform"))
        self.assertEqual(layout.calls[-1][0], "icon")
        self.assertEqual(selected.status, "READY")

    def draw_waveform(self, view, preferences, width=800, popup=None, studio=None):
        """The waveform box's draw calls in a region `width` pixels wide or a popup `popup`
        pixels wide, drawn inside Studio's view `studio` interface units wide if given."""
        layout = Layout()
        context = SimpleNamespace(
            region=SimpleNamespace(width=width),
            region_popup=None if popup is None else SimpleNamespace(width=popup),
            preferences=preferences,
        )
        with patch.object(self.media, "bpy", SimpleNamespace(context=context)):
            if studio is None:
                self.media.draw(layout, view)
            else:
                draw_in_studio(lambda: self.media.draw(layout, view), studio)
        return layout.calls

    def status_lines(self, view, width, scale, popup=None, studio=None):
        """The status labels below the waveform box's header."""
        calls = self.draw_waveform(view, preferences(scale), width, popup, studio)
        return [call[1] for call in calls if call[0] == "label"][1:]

    def assert_fits(self, lines, message, pixels, scale):
        self.assertEqual(" ".join(lines), message)  # Breaks only at ordinary spaces.
        for line in lines:
            self.assertLessEqual(text_width(line, scale), pixels, line)

    def test_waveform_draw_scales_with_blenders_custom_ui_scale(self):
        view = self.saved([("sound", "sound.wav", "audio/wav", tone())])
        selected = self.waveform(view)
        self.settle(lambda: selected.status == "READY")
        # Blender 5.2.1 on Retina at a resolution scale of 2 reports system.ui_scale
        # 4 and pixel size 4; multiplying by the resolution scale would size for 8.
        retina = preferences(4.0, view=SimpleNamespace(ui_scale=2.0))
        retina.system.pixel_size = 4.0
        calls = self.draw_waveform(view, retina)
        self.assertEqual(calls, self.draw_waveform(view, preferences(4.0)))
        lines = [call[1] for call in calls if call[0] == "label"][1:]
        self.assertGreater(len(lines), 1)
        self.assert_fits(lines, selected.message, 800 - LABEL_MARGIN * 4, 4.0)
        self.assertEqual(
            [call for call in calls if call[0] in ("label", "icon")],
            [
                ("label", "Waveform: Audio (1)", "SOUND"),
                ("label", lines[0], "INFO"),
                *(("label", line, "NONE") for line in lines[1:]),
                ("icon", selected.icon_id, 6.0),
            ],
        )
        # Background Blender reports a custom-interface scale of 0; draw uses 1.
        self.assertEqual(
            self.draw_waveform(view, preferences(0.0)), self.draw_waveform(view, preferences(1.0))
        )

    def test_waveform_text_fills_the_sidebar_and_keeps_values_with_units(self):
        # The physical desktop check's sidebar: Blender 5.1.2 on a Retina Mac at UI
        # scale 1.0 reports system.ui_scale 2, and the sidebar was 561 px wide. A
        # 7 px per character estimate wrapped at about half the box and split the
        # duration from its unit: "... audio · 1.00" / "s · Stereo · 44.1 kHz".
        width, scale = 561, 2.0
        pixels = width - LABEL_MARGIN * scale
        view = self.saved([("sound", "sound.wav", "audio/wav", tone(1.0, 44100, channels=2))])
        started, stopped, patcher = self.blocked_decode()
        selected = self.waveform(view)
        self.settle(started.is_set)
        decoding = self.status_lines(view, width, scale)
        self.assert_fits(decoding, selected.message, pixels, scale)
        self.assertEqual(len(decoding), 2, decoding)  # The estimate needed three.
        self.assertEqual(bpy.ops.scenario.cancel_saved_waveform(), {"FINISHED"})
        self.settle(lambda: stopped == ["ScenarioPreview"])
        self.settle(self.idle)
        patcher.stop()
        selected = self.waveform(view)
        self.settle(lambda: selected.status != "LOADING")
        self.assertEqual(selected.status, "READY", selected.message)
        self.assertEqual(
            selected.message,
            "Verified saved audio\u00a0· 1.00\u00a0s\u00a0· Stereo\u00a0· 44.1\u00a0kHz",
        )
        ready = self.status_lines(view, width, scale)
        self.assert_fits(ready, selected.message, pixels, scale)
        self.assertEqual(len(ready), 2, ready)
        for line in ready[1:]:
            # Neither a unit nor a separator starts a wrapped line.
            self.assertNotRegex(line, r"^(s|kHz|channels|·)(\s|$)")

    def test_waveform_in_a_popup_wraps_to_the_popup_not_the_invoking_region(self):
        # A popup's context region is the one it was invoked from, such as the
        # 3D View header, which spans the area; Blender sized this popup's region.
        view = self.saved([("sound", "sound.wav", "audio/wav", tone())])
        selected = self.waveform(view)
        self.settle(lambda: selected.status == "READY")
        lines = self.status_lines(view, 2400, 2.0, popup=600)
        self.assertGreater(len(lines), 1)
        self.assert_fits(lines, selected.message, 600 - LABEL_MARGIN * 2.0, 2.0)
        self.assertEqual(self.status_lines(view, 2400, 2.0), [selected.message])

    def test_waveform_in_studio_wraps_to_the_requested_width_from_the_first_draw(self):
        # Blender builds a popup's layout before it sizes the popup's region, so
        # Studio's first draw finds that region 0 px wide; a refresh finds it
        # sized to the requested width plus the popup's margins.
        view = self.saved([("sound", "sound.wav", "audio/wav", tone(1.0, 44100, channels=2))])
        selected = self.waveform(view)
        self.settle(lambda: selected.status == "READY")
        scale, requested = 2.0, 300
        first = self.draw_waveform(view, preferences(scale), 2400, popup=0, studio=requested)
        refreshed = self.draw_waveform(
            view, preferences(scale), 2400, popup=(requested + 24) * scale, studio=requested
        )
        self.assertEqual(first, refreshed)
        lines = [call[1] for call in first if call[0] == "label"][1:]
        self.assertEqual(len(lines), 2, lines)
        self.assert_fits(lines, selected.message, (requested - LABEL_MARGIN) * scale, scale)
        # The icon also sizes from the requested width, not the 3.0 minimum.
        self.assertEqual([call[2] for call in first if call[0] == "icon"], [8.0])

    def blocked_decode(self):
        """Hold the offline decoder until it is canceled, like a long decode."""
        decoder = submodule("core.jobs.audio_decode")
        canceled = submodule("core.jobs.local_render").RenderCancelled
        started, stopped = threading.Event(), []

        def run(command, *, cancel, **options):
            started.set()
            if not cancel.wait(10):
                raise AssertionError("The waveform decoder was not canceled")
            stopped.append(threading.current_thread().name)
            raise canceled("Local capture cancelled")

        patcher = patch.object(decoder, "_run", side_effect=run)
        patcher.start()
        self.addCleanup(patcher.stop)
        return started, stopped, patcher

    def test_cancel_terminates_the_decode_and_retry_decodes_again(self):
        view = self.saved([("sound", "sound.wav", "audio/wav", tone())])
        started, stopped, patcher = self.blocked_decode()
        selected = self.waveform(view)
        self.settle(started.is_set)
        self.assertTrue(bpy.ops.scenario.cancel_saved_waveform.poll())
        self.assertEqual(bpy.ops.scenario.cancel_saved_waveform(), {"FINISHED"})
        self.assertEqual((selected.status, selected.message), ("CANCELED", "Waveform canceled"))
        self.settle(lambda: stopped == ["ScenarioPreview"])
        self.settle(self.idle)
        self.assertEqual(selected.status, "CANCELED")
        self.assertEqual(selected.icon_id, 0)
        self.assertFalse(bpy.ops.scenario.cancel_saved_waveform.poll())
        layout = Layout()
        self.media.draw(layout, view)
        retry = [call for call in layout.calls if call[0] == "operator" and call[2] == "Retry"]
        (retry,) = retry
        self.assertEqual(retry[4], self.args(view, "waveform:sound"))
        patcher.stop()
        selected = self.waveform(view)
        self.settle(lambda: selected.status != "LOADING")
        self.assertEqual(selected.status, "READY", selected.message)

    def test_retry_while_a_still_poll_is_on_the_lane_keeps_the_waveform_loading(self):
        view = self.saved([("sound", "sound.wav", "audio/wav", tone())])
        started, stopped, patcher = self.blocked_decode()
        selected = self.waveform(view)
        self.settle(started.is_set)
        self.assertEqual(bpy.ops.scenario.cancel_saved_waveform(), {"FINISHED"})
        self.settle(lambda: stopped == ["ScenarioPreview"])
        self.settle(self.idle)
        patcher.stop()
        session = self.runtime.state.job_session
        previews, coordinator = session.result_previews, session._coordinator
        envelope = submodule("core.jobs.result_previews").ENVELOPE
        state = submodule("core.jobs.result_previews").PreviewState
        self.assertEqual(previews.status("request", "sound").get(envelope).state, state.FAILED)
        # Hold the next lane batch: a still poll for the same result, as an
        # automatic preview or MCP request makes, is in flight during Retry.
        original = coordinator.prepare_result_previews
        entered, release = threading.Event(), threading.Event()

        def held(*args, **kwargs):
            entered.set()
            if not release.wait(10):
                raise AssertionError("The test did not release the preview lane")
            return original(*args, **kwargs)

        with patch.object(coordinator, "prepare_result_previews", side_effect=held):
            previews.request("request", asset_ids=("sound",))
            self.settle(entered.is_set)
            selected = self.waveform(view)
            # Retry reads the envelope queued at once, not its earlier failure.
            self.assertEqual(previews.status("request", "sound").get(envelope).state, state.QUEUED)
            self.assertEqual(selected.status, "LOADING", selected.message)
            self.media.controller.poll()
            self.assertEqual(selected.status, "LOADING")
            release.set()
            self.settle(lambda: selected.status != "LOADING")
        self.assertEqual(selected.status, "READY", selected.message)
        self.assertEqual(self.requests, [])

    def idle(self):
        return self.runtime.state.job_session._workers.previews_idle

    def test_selecting_another_result_shows_only_the_latest(self):
        view = self.saved(
            [
                ("first", "first.wav", "audio/wav", tone(amplitude=0.25)),
                ("second", "second.wav", "audio/wav", tone(amplitude=0.75)),
            ]
        )
        self.waveform(view, "waveform:first")
        selected = self.waveform(view, "waveform:second")
        self.assertIs(self.media.controller.selection, selected)
        self.settle(lambda: selected.status != "LOADING")
        self.assertEqual(selected.status, "READY", selected.message)
        self.assertEqual(selected.label, "Audio (2)")
        self.assertAlmostEqual(selected.envelope.overall_peak, 0.75, delta=0.01)

    def test_selecting_another_waveform_stops_the_loading_decode(self):
        view = self.saved(
            [
                ("first", "first.wav", "audio/wav", tone(amplitude=0.25)),
                ("second", "second.wav", "audio/wav", tone(amplitude=0.75)),
            ]
        )
        started, stopped, patcher = self.blocked_decode()
        self.waveform(view, "waveform:first")
        self.settle(started.is_set)
        patcher.stop()  # Only the first decode is held.
        # Selecting the same loading waveform again keeps its decode running.
        first = self.waveform(view, "waveform:first")
        self.assertEqual(first.status, "LOADING")
        self.assertEqual(stopped, [])
        second = self.waveform(view, "waveform:second")
        self.assertEqual((first.status, first.message), ("CANCELED", "Waveform canceled"))
        # The unused child stops at once instead of holding the preview lane.
        self.settle(lambda: stopped == ["ScenarioPreview"], timeout=5)
        self.settle(lambda: second.status != "LOADING")
        self.assertEqual(second.status, "READY", second.message)
        self.assertIs(self.media.controller.selection, second)
        previews = self.runtime.state.job_session.result_previews
        envelope = submodule("core.jobs.result_previews").ENVELOPE
        canceled = submodule("core.jobs.preview_scheduler").CANCELED
        self.assertEqual(previews.status("request", "first").get(envelope).reason, canceled)
        self.assertEqual(self.requests, [])

    def test_close_hides_the_waveform_and_releases_its_icon(self):
        view = self.saved([("sound", "sound.wav", "audio/wav", tone())])
        selected = self.waveform(view)
        self.settle(lambda: selected.status == "READY")
        self.assertEqual(bpy.ops.scenario.close_saved_waveform(), {"FINISHED"})
        self.assertIsNone(self.media.controller.selection)
        self.assertIsNone(self.media.controller._previews)
        layout = Layout()
        self.media.draw(layout, view)
        self.assertEqual(layout.calls, [])

    def test_context_change_or_file_load_retires_the_waveform(self):
        view = self.saved([("sound", "sound.wav", "audio/wav", tone())])
        for retire in ("reset", "file-load"):
            with self.subTest(retire=retire):
                selected = self.waveform(view)
                self.settle(lambda selected=selected: selected.status == "READY")
                if retire == "reset":
                    self.runtime.state.reset()
                    self.media.controller.poll()
                else:
                    self.media._file_load(None)
                self.assertIsNone(self.media.controller.selection)
                self.assertIsNone(self.media.controller._previews)
                view = self.runtime.inspect_model_jobs().views["request"]

    def test_waveform_refuses_video_missing_executable_and_stale_requests(self):
        view = self.saved(
            [
                ("clip", "clip.mp4", "video/mp4", MP4),
                ("sound", "sound.wav", "audio/wav", tone()),
            ]
        )
        args = self.args(view, "waveform:sound")
        controller = self.media.controller
        with self.assertRaisesRegex(self.media.MediaError, "audio"):
            controller.select_waveform(
                args["context_id"], "request", args["expected_revision"], "clip"
            )
        with self.assertRaises(self.media.MediaError):
            controller.select_waveform("another", "request", args["expected_revision"], "sound")
        with patch.object(self.runtime, "waveform_spec", return_value=None):
            with self.assertRaisesRegex(self.media.MediaError, "executable"):
                controller.select_waveform(
                    args["context_id"], "request", args["expected_revision"], "sound"
                )
        self.assertIsNone(controller.selection)

    def test_an_undecodable_saved_audio_reports_an_error_with_retry(self):
        view = self.saved([("sound", "sound.mp3", "audio/mpeg", b"ID3\x04" + b"\x00" * 128)])
        selected = self.waveform(view)
        self.settle(lambda: selected.status != "LOADING")
        self.assertEqual(selected.status, "ERROR")
        self.assertEqual(selected.message, "Blender could not decode this audio")
        self.assertIn("Play audio (1)", [item.label for item in self.recovery.result_actions(view)])

    def test_jobs_panel_draws_the_waveform_without_storage_reads(self):
        view = self.saved([("sound", "sound.wav", "audio/wav", tone())])
        selected = self.waveform(view)
        self.settle(lambda: selected.status == "READY")
        with patch.object(self.media, "draw", wraps=self.media.draw) as draw:
            _, jobs, _, _ = draw_job_panels()
        self.assertIn(view, [call.args[1] for call in draw.call_args_list])
        texts = drawn_texts(jobs)
        self.assertIn("Waveform: Audio (1)", texts)
        self.assertIn("Waveform (1)", texts)

    def test_controller_rejects_worker_threads(self):
        errors = []

        def call():
            for method in (
                self.media.controller.poll,
                self.media.controller.retire,
                self.media.controller.cancel_waveform,
            ):
                try:
                    method()
                except RuntimeError as error:
                    errors.append(str(error))

        thread = threading.Thread(target=call)
        thread.start()
        thread.join(5)
        self.assertEqual(len(errors), 3)

    def test_the_system_player_launcher_starts_without_scenario_credentials(self):
        view = self.saved([("clip", "clip.mp4", "video/mp4", MP4)])
        launchers = []

        def launch(command, **options):
            launchers.append(FakePlayer(command, **options))
            return launchers[-1]

        secrets = {
            "SCENARIO_API_KEY": "launch-key",
            "SCENARIO_API_SECRET": "fixture",
            "PYTHONPATH": "start-up",
            "HTTPS_PROXY": "proxy",
        }
        # The real opener with only its process faked: nothing is launched.
        with (
            patch.object(self.media, "_system_open", self.system_open),
            patch.object(subprocess, "Popen", side_effect=launch),
            patch.dict(os.environ, secrets),
        ):
            self.play(view, "play:clip")
        (launcher,) = launchers
        path = Path(launcher.command[-1])
        self.assertEqual(path.name, "media.mp4")
        self.assertEqual(path.parent.parent.resolve(), self.playback_root().resolve())
        env = launcher.options["env"]
        for name in secrets:
            self.assertNotIn(name, env)
        self.assertFalse(any(key.upper().startswith(("SCENARIO_", "PYTHON")) for key in env))
        self.assertIn("PATH", env)
        for stream in ("stdin", "stdout", "stderr"):
            self.assertIs(launcher.options[stream], subprocess.DEVNULL)
        if os.name != "nt":
            self.assertNotIn("-c", launcher.command)  # open or xdg-open, never a shell.
        self.assertIn("system player", self.runtime.state.last_message)
        # A running launcher keeps its copy, even past the cache budget.
        controller = self.media.controller
        controller.retire()
        self.assertTrue(path.is_file())
        launcher.code = 0
        controller.poll()
        self.assertEqual(self.copies(), [])

    def test_a_failed_system_player_launch_is_reported(self):
        view = self.saved([("clip", "clip.mp4", "video/mp4", MP4)])
        with patch.object(self.media, "_system_open", return_value=FakePlayer(["open"], code=1)):
            self.play(view, "play:clip")
        self.media.controller.poll()
        self.assertIn("could not open", self.runtime.state.last_message)
        self.assertEqual(len(self.copies()), 1)  # Kept for reuse, like an opened copy.
        with patch.object(self.media, "_system_open", side_effect=OSError("no opener")):
            self.play(view, "play:clip")
        self.assertIn("could not open", self.runtime.state.last_message)

    def test_retained_prototype_play_buttons_start_players_without_credentials(self):
        launched = []

        def launch(command, **options):
            launched.append(FakePlayer(command, **options))
            return launched[-1]

        video = self.root / "prototype.mp4"
        video.write_bytes(MP4)
        with (
            patch.object(subprocess, "Popen", side_effect=launch),
            patch.dict(os.environ, {"SCENARIO_API_KEY": "launch-key", "PYTHONHOME": "home"}),
        ):
            self.assertEqual(bpy.ops.scenario.play_video(filepath=str(video)), {"FINISHED"})
            self.assertEqual(bpy.ops.scenario.play_video_blender(filepath=str(video)), {"FINISHED"})
            with self.assertRaises(RuntimeError):  # Reported, nothing launched.
                bpy.ops.scenario.play_video(filepath=str(self.root / "absent.mp4"))
        system, player = launched
        self.assertEqual(Path(system.command[-1]), video)
        self.assertEqual(player.command[1:], ["-a", str(video)])
        for process in launched:
            self.assertNotIn("SCENARIO_API_KEY", process.options["env"])
            self.assertNotIn("PYTHONHOME", process.options["env"])

    def test_unregister_style_shutdown_leaves_running_players_alone(self):
        view = self.saved([("clip", "clip.mp4", "video/mp4", MP4)])
        self.play(view, "play_in_blender:clip")
        self.play(view, "play:clip")
        controller = self.media.controller
        controller.shutdown()
        self.assertEqual(len(self.copies()), 1)
        self.assertEqual(controller._players, [])


if __name__ == "__main__":
    unittest.main()
