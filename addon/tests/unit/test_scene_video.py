# SPDX-FileCopyrightText: 2026 Blender Master contributors
# SPDX-License-Identifier: GPL-3.0-or-later
"""Local Scene to Video: a Blender clip (depth pass) to a shot, on Wan VACE or the preview."""

import json
import socket
import threading
import time
import urllib.parse
import urllib.request
from http.server import ThreadingHTTPServer

import pytest
from test_local_server_comfyui import FakeComfy

from blender_master.core.api import catalog as addon_catalog
from blender_master.local_server import backends, media, start

needs_ffmpeg = pytest.mark.skipif(not media.ffmpeg_path(), reason="needs ffmpeg")
MODEL = "model_local-scene-video"


def depth_clip(width=160, height=90, frames=48, fps=24):
    """A synthetic depth pass: a bright box sliding over a dark far plane."""
    out = []
    for f in range(frames):
        rgb = bytearray(width * height * 3)
        left = 10 + f
        for y in range(height):
            for x in range(width):
                v = 220 if left <= x < left + 40 and 30 <= y < 70 else 40 + y // 3
                rgb[(y * width + x) * 3 : (y * width + x) * 3 + 3] = bytes((v, v, v))
        out.append(bytes(rgb))
    return media.encode_mp4(width, height, fps, out)


def test_sizes_follow_the_clip_shape_in_multiples_of_16():
    assert media.control_size(1280, 720) == (832, 464)
    assert media.control_size(720, 1280) == (464, 832)
    assert media.control_size(1000, 1000) == (832, 832)
    assert media.control_size(1920, 1080, 1280) == (1280, 720)


@pytest.mark.parametrize(("frames", "expected"), [(1, 1), (4, 1), (5, 5), (80, 77), (200, 81)])
def test_wan_lengths_are_4n_plus_1_and_capped(frames, expected):
    assert media.wan_length(frames) == expected


def test_scene_plan_keeps_motion_speed_and_duration():
    # 4 s at 24 fps is 96 frames, 64 at 16 fps: the shot never outlasts the clip.
    assert backends.scene_plan({"duration": 5}, 1280, 720, 96, 24.0) == (832, 464, 61)
    assert backends.scene_plan({"duration": 2}, 1280, 720, 96, 24.0) == (832, 464, 33)
    assert backends.scene_plan({"resolution": "720p"}, 1280, 720, 240, 24.0) == (1280, 720, 81)


def test_the_14b_vace_model_wins_over_the_small_one():
    names = ["wan2.2_ti2v_5B_fp16.safetensors", "wan2.1_vace_1.3B_fp16.safetensors"]
    assert backends.pick_vace(names) == "wan2.1_vace_1.3B_fp16.safetensors"
    assert backends.pick_vace([*names, "wan2.1_vace_14B_fp8_e4m3fn.safetensors"]).startswith(
        "wan2.1_vace_14B"
    )
    assert backends.pick_vace(names[:1]) is None


def test_the_model_is_first_in_render_video_and_takes_a_clip():
    from blender_master.core.api.catalog import ModelRecord
    from blender_master.local_server import catalog

    record = ModelRecord.from_api(catalog.model(MODEL))
    assert "render_video" in record.lanes
    assert addon_catalog.DEFAULT_MODELS["render_video"][0] == MODEL
    assert MODEL in addon_catalog.LOCAL_MODELS
    inputs = {i["name"]: i for i in catalog.model(MODEL)["inputs"]}
    assert inputs["video"]["kind"] == "video" and inputs["video"]["type"] == "file"
    assert inputs["image"]["kind"] == "image"


def _upload(sdk, data, mime, name):
    created = json.loads(
        sdk.uploads.with_raw_response.create(
            kind="video" if mime.startswith("video/") else "image",
            file_name=name,
            content_type=mime,
            file_size=len(data),
            parts=1,
        ).read()
    )["upload"]
    request = urllib.request.Request(
        created["parts"][0]["url"], data=data, method="PUT", headers={"Content-Type": mime}
    )
    urllib.request.urlopen(request).close()
    done = json.loads(
        sdk.uploads.with_raw_response.trigger_action(created["id"], action="complete").read()
    )
    return done["upload"]["entityId"]


def _run(handle, body_for):
    from scenario_sdk import Scenario

    sdk = Scenario(api_key="k", api_secret="s", base_url=handle.base_url, max_retries=0)
    try:
        body = body_for(sdk)
        started = json.loads(sdk.generate.with_raw_response.run_model(MODEL, body=body).read())
        job_id = started["job"]["jobId"]
        deadline = time.monotonic() + 120
        while True:
            job = json.loads(sdk.jobs.with_raw_response.retrieve(job_id).read())["job"]
            if job["status"] in ("success", "failure", "canceled"):
                break
            assert time.monotonic() < deadline
            time.sleep(0.05)
        data = None
        if job["status"] == "success":
            asset = json.loads(
                sdk.assets.with_raw_response.retrieve(job["metadata"]["assetIds"][-1]).read()
            )["asset"]
            with urllib.request.urlopen(asset["url"]) as response:
                data = response.read()
        return job, data
    finally:
        sdk.close()


@needs_ffmpeg
def test_preview_engine_tints_the_clip_at_16_fps(tmp_path):
    handle = start(port=0, data_dir=tmp_path, backend="procedural")
    try:
        job, data = _run(
            handle,
            lambda sdk: {
                "prompt": "a foggy forest at dawn",
                "video": _upload(sdk, depth_clip(), "video/mp4", "depth.mp4"),
                "seed": 3,
            },
        )
    finally:
        handle.stop()
    assert job["status"] == "success", job["metadata"]
    width, height, fps, frames = media.video_probe(data)
    assert (width, height) == (768, 416) and fps == 16
    assert frames == 29  # 48 frames at 24 fps last 2 s: 32 frames at 16 fps, 29 in Wan steps


def test_a_missing_clip_fails_in_plain_words(tmp_path):
    handle = start(port=0, data_dir=tmp_path, backend="procedural")
    try:
        job, _ = _run(handle, lambda sdk: {"prompt": "x"})
    finally:
        handle.stop()
    assert job["status"] == "failure"
    assert "scene clip" in job["metadata"]["error"]


class VaceComfy(FakeComfy):
    nodes = {
        "UNETLoader": {
            "input": {
                "required": {
                    "unet_name": [
                        [
                            "wan2.1_vace_1.3B_fp16.safetensors",
                            "wan2.1_vace_14B_fp16.safetensors",
                        ]
                    ]
                }
            }
        },
        "CLIPLoader": {
            "input": {"required": {"clip_name": [["umt5_xxl_fp8_e4m3fn_scaled.safetensors"]]}}
        },
        "VAELoader": {"input": {"required": {"vae_name": [["wan_2.1_vae.safetensors"]]}}},
        "WanVaceToVideo": {"input": {}},
        "LoadVideo": {"input": {}},
        "GetVideoComponents": {"input": {}},
        "TrimVideoLatent": {"input": {}},
    }

    def do_GET(self):
        path = urllib.parse.urlsplit(self.path)
        if path.path.startswith("/object_info/"):
            node = urllib.parse.unquote(path.path.rsplit("/", 1)[1])
            return self._reply({node: self.nodes[node]} if node in self.nodes else {})
        return super().do_GET()


@pytest.fixture
def vace():
    FakeComfy.prompts.clear()
    FakeComfy.uploads.clear()
    server = ThreadingHTTPServer(("127.0.0.1", 0), VaceComfy)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{server.server_address[1]}"
    server.shutdown()
    server.server_close()


@needs_ffmpeg
def test_comfyui_runs_wan_vace_with_the_clip_and_the_reference(tmp_path, vace):
    handle = start(port=0, data_dir=tmp_path, backend="comfyui", comfyui_url=vace)
    reference = media.png_bytes(16, 16, bytes([200, 150, 120]) * 256)
    try:
        job, data = _run(
            handle,
            lambda sdk: {
                "prompt": "a woman walks through a rainy street at night, 35mm film",
                "video": _upload(sdk, depth_clip(), "video/mp4", "depth.mp4"),
                "image": _upload(sdk, reference, "image/png", "look.png"),
                "controlStrength": 0.8,
                "seed": 11,
            },
        )
    finally:
        handle.stop()
    assert job["status"] == "success", job["metadata"]
    assert job["metadata"]["local"]["backend"] == "comfyui"
    workflow = FakeComfy.prompts[-1]
    assert workflow["1"]["inputs"]["unet_name"] == "wan2.1_vace_14B_fp16.safetensors"
    assert workflow["3"]["inputs"]["vae_name"] == "wan_2.1_vae.safetensors"
    vace_node = workflow["7"]["inputs"]
    assert (vace_node["width"], vace_node["height"], vace_node["length"]) == (832, 464, 29)
    assert vace_node["strength"] == 0.8
    assert vace_node["reference_image"] == ["13", 0]
    assert workflow["13"]["class_type"] == "LoadImage"
    assert workflow["14"]["inputs"]["trim_amount"] == ["7", 3]
    assert any(b'filename="blender-master-' in u and b".mp4" in u for u in FakeComfy.uploads)
    assert data[4:8] == b"ftyp"


def test_old_comfyui_without_vace_nodes_fails_in_comfyui_mode(tmp_path, comfy_without_vace):
    handle = start(port=0, data_dir=tmp_path, backend="comfyui", comfyui_url=comfy_without_vace)
    try:
        job, _ = _run(handle, lambda sdk: {"prompt": "x", "video": "asset_none"})
    finally:
        handle.stop()
    assert job["status"] == "failure"


@pytest.fixture
def comfy_without_vace():
    FakeComfy.prompts.clear()
    server = ThreadingHTTPServer(("127.0.0.1", 0), FakeComfy)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{server.server_address[1]}"
    server.shutdown()
    server.server_close()


class BusyComfy(FakeComfy):
    """A ComfyUI that never finishes and records interrupts."""

    interrupts = []

    def do_GET(self):
        if self.path.startswith("/history/"):
            return self._reply({})
        return super().do_GET()

    def do_POST(self):
        if self.path == "/interrupt":
            BusyComfy.interrupts.append(True)
            return self._reply({})
        return super().do_POST()


def test_a_timeout_stops_the_comfyui_job_and_video_gets_a_longer_limit():
    BusyComfy.interrupts.clear()
    server = ThreadingHTTPServer(("127.0.0.1", 0), BusyComfy)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        backend = backends.ComfyBackend(f"http://127.0.0.1:{server.server_address[1]}")
        assert backend.video_timeout >= 4 * backend.timeout
        context = backends.Context({}, lambda fraction: None, lambda: False)
        with pytest.raises(backends.JobFailed) as failed:
            backend.execute({"1": {}}, context, timeout=0.3)
        assert failed.value.hint and BusyComfy.interrupts
    finally:
        server.shutdown()
        server.server_close()


def _closed_port():
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def test_a_stopped_comfyui_says_so_instead_of_too_old(tmp_path):
    handle = start(
        port=0,
        data_dir=tmp_path,
        backend="comfyui",
        comfyui_url=f"http://127.0.0.1:{_closed_port()}",
    )
    try:
        job, _ = _run(
            handle,
            lambda sdk: {"prompt": "x", "video": _upload(sdk, depth_clip(), "video/mp4", "d.mp4")},
        )
    finally:
        handle.stop()
    assert job["status"] == "failure"
    assert job["metadata"]["error"].startswith("ComfyUI is not answering at http://127.0.0.1:")
    assert "Start ComfyUI" in job["metadata"]["hint"]


def test_node_lookups_are_not_cached_while_comfyui_is_down(vace):
    port = urllib.parse.urlsplit(vace).port
    comfy = backends.ComfyBackend(f"http://127.0.0.1:{_closed_port()}")
    with pytest.raises(backends.Unreachable):
        comfy.has_node("WanVaceToVideo")
    assert comfy._info == {}
    comfy.url = f"http://127.0.0.1:{port}"  # ComfyUI came up
    assert comfy.has_node("WanVaceToVideo")
