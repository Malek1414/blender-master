# SPDX-FileCopyrightText: 2026 Blender Master contributors
# SPDX-License-Identifier: GPL-3.0-or-later
"""The ComfyUI backend against a fake ComfyUI HTTP server on loopback."""

import json
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from blender_master.local_server import backends, media, start


class FakeComfy(BaseHTTPRequestHandler):
    checkpoints = ["sd_xl_turbo_1.0_fp16.safetensors"]
    prompts = []
    uploads = []

    def log_message(self, *args):
        pass

    def _reply(self, value, content_type="application/json"):
        body = value if isinstance(value, bytes) else json.dumps(value).encode()
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        path = urllib.parse.urlsplit(self.path)
        if path.path == "/system_stats":
            return self._reply({"system": {}})
        if path.path.startswith("/object_info/"):
            node = urllib.parse.unquote(path.path.rsplit("/", 1)[1])
            known = {
                "CheckpointLoaderSimple": {
                    "input": {"required": {"ckpt_name": [self.checkpoints]}}
                },
                "ImageOnlyCheckpointLoader": {"input": {"required": {"ckpt_name": [[]]}}},
            }
            return self._reply({node: known[node]} if node in known else {})
        if path.path.startswith("/history/"):
            prompt_id = path.path.rsplit("/", 1)[1]
            outputs = {
                "7": {"images": [{"filename": "out.png", "subfolder": "", "type": "output"}]}
            }
            return self._reply(
                {
                    prompt_id: {
                        "status": {"status_str": "success", "completed": True},
                        "outputs": outputs,
                    }
                }
            )
        if path.path == "/view":
            return self._reply(media.png_bytes(64, 32, bytes([10, 200, 30]) * 2048), "image/png")
        self.send_error(404)

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length)
        if self.path == "/prompt":
            FakeComfy.prompts.append(json.loads(body)["prompt"])
            return self._reply({"prompt_id": "p1", "number": 1})
        if self.path == "/upload/image":
            FakeComfy.uploads.append(body)
            return self._reply({"name": "ref.png", "subfolder": "", "type": "input"})
        self.send_error(404)


@pytest.fixture
def comfy():
    FakeComfy.prompts.clear()
    FakeComfy.uploads.clear()
    server = ThreadingHTTPServer(("127.0.0.1", 0), FakeComfy)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{server.server_address[1]}"
    server.shutdown()
    server.server_close()


def run_job(handle, model_id, body):
    from scenario_sdk import Scenario

    sdk = Scenario(api_key="k", api_secret="s", base_url=handle.base_url, max_retries=0)
    try:
        started = json.loads(sdk.generate.with_raw_response.run_model(model_id, body=body).read())
        job_id = started["job"]["jobId"]
        deadline = time.monotonic() + 60
        while True:
            job = json.loads(sdk.jobs.with_raw_response.retrieve(job_id).read())["job"]
            if job["status"] in ("success", "failure", "canceled"):
                return job
            assert time.monotonic() < deadline
            time.sleep(0.05)
    finally:
        sdk.close()


def test_image_runs_the_txt2img_workflow_on_comfyui(tmp_path, comfy):
    handle = start(port=0, data_dir=tmp_path, backend="comfyui", comfyui_url=comfy)
    try:
        job = run_job(handle, "model_local-image", {"prompt": "a fox", "width": 512, "height": 512})
    finally:
        handle.stop()
    assert job["status"] == "success", job["metadata"]
    assert job["metadata"]["local"]["backend"] == "comfyui"
    workflow = FakeComfy.prompts[-1]
    assert workflow["1"]["inputs"]["ckpt_name"] == "sd_xl_turbo_1.0_fp16.safetensors"
    assert workflow["2"]["inputs"]["text"] == "a fox"
    assert workflow["5"]["inputs"]["steps"] == 4  # turbo checkpoint settings


def test_material_derives_maps_from_the_comfyui_texture(tmp_path, comfy):
    handle = start(port=0, data_dir=tmp_path, backend="comfyui", comfyui_url=comfy)
    try:
        job = run_job(
            handle, "model_local-pbr-material", {"prompt": "moss", "width": 512, "height": 512}
        )
    finally:
        handle.stop()
    assert job["status"] == "success", job["metadata"]
    assert len(job["metadata"]["assetIds"]) == 6
    workflow = FakeComfy.prompts[-1]
    # One continuous surface, never "tiles": the server makes the texture wrap itself.
    assert "continuous surface" in workflow["2"]["inputs"]["text"]
    assert "tile grid" in workflow["3"]["inputs"]["text"]


def test_missing_weights_fail_in_comfyui_mode_and_fall_back_in_auto(tmp_path, comfy):
    handle = start(port=0, data_dir=tmp_path / "a", backend="comfyui", comfyui_url=comfy)
    try:
        failed = run_job(handle, "model_local-3d", {"prompt": "a vase"})
    finally:
        handle.stop()
    assert failed["status"] == "failure"
    detail = failed["metadata"]["errorDetails"]
    assert detail["file"] == "hunyuan3d-dit-v2-0-fp16.safetensors"
    assert detail["folder"] == "ComfyUI/models/checkpoints"
    handle = start(port=0, data_dir=tmp_path / "b", backend="auto", comfyui_url=comfy)
    try:
        fallback = run_job(handle, "model_local-3d", {"prompt": "a vase"})
    finally:
        handle.stop()
    assert fallback["status"] == "success"
    assert fallback["metadata"]["local"]["backend"] == "procedural"
    assert fallback["metadata"]["local"]["fallbackReason"]["file"].startswith("hunyuan3d")


def test_auto_uses_procedural_when_comfyui_is_not_running(tmp_path):
    handle = start(port=0, data_dir=tmp_path, backend="auto", comfyui_url="http://127.0.0.1:9")
    try:
        job = run_job(handle, "model_local-image", {"prompt": "x", "width": 64, "height": 64})
    finally:
        handle.stop()
    assert job["status"] == "success"
    assert job["metadata"]["local"]["backend"] == "procedural"


@pytest.mark.parametrize(
    "name", ["txt2img", "img2img", "hunyuan3d", "wan22_t2v", "wan22_i2v", "wan21_vace", "ace_step"]
)
def test_workflow_templates_fill_every_placeholder(name):
    values = {
        k: 1
        for k in (
            "checkpoint prompt negative width height batch seed steps cfg sampler prefix image "
            "denoise octree unet clip vae length tags lyrics seconds video strength"
        ).split()
    }
    workflow = backends.load_workflow(name, values)
    text = json.dumps(workflow)
    assert "{{" not in text and "_comment" not in workflow
    for node in workflow.values():
        for value in node["inputs"].values():
            if isinstance(value, list) and len(value) == 2 and isinstance(value[0], str):
                assert value[0] in workflow, (name, value)
