# SPDX-FileCopyrightText: 2026 Blender Master contributors
# SPDX-License-Identifier: GPL-3.0-or-later
"""Send a Blender depth clip through the local server to Wan 2.1 VACE in ComfyUI.

Usage, from addon/, with ComfyUI running and the VACE files installed:
    PYTHONPATH=$PWD uv run --frozen --no-env-file \
      python tools/previs_e2e/scene_video_run.py <dir> [comfyui_url]

Reads <dir>/street_depth.mp4 (from street_depth.py), writes <dir>/scene_video.mp4.
Downloads nothing. See docs/COMFYUI_RUNBOOK.md.
"""

import json
import sys
import time
import urllib.request
from pathlib import Path

from scenario_sdk import Scenario

from blender_master.local_server import start

LOOK = (
    "a woman in a red wool coat walks down a narrow old European street at golden hour, "
    "cobblestones, weathered stone buildings with shuttered windows, warm sunlight, "
    "photorealistic live-action film shot, 35mm lens, shallow depth of field"
)


def read(response):
    return json.loads(response.read())


def main():
    folder = Path(sys.argv[1])
    comfyui = sys.argv[2] if len(sys.argv) > 2 else "http://127.0.0.1:8188"
    clip = (folder / "street_depth.mp4").read_bytes()
    handle = start(port=0, data_dir=str(folder / "server"), backend="comfyui", comfyui_url=comfyui)
    sdk = Scenario(api_key="local", api_secret="local", base_url=handle.base_url, max_retries=0)
    try:
        upload = read(
            sdk.uploads.with_raw_response.create(
                kind="video",
                file_name="street_depth.mp4",
                content_type="video/mp4",
                file_size=len(clip),
                parts=1,
            )
        )["upload"]
        put = urllib.request.Request(
            upload["parts"][0]["url"],
            data=clip,
            method="PUT",
            headers={"Content-Type": "video/mp4"},
        )
        urllib.request.urlopen(put).close()
        done = read(sdk.uploads.with_raw_response.trigger_action(upload["id"], action="complete"))
        body = {"prompt": LOOK, "video": done["upload"]["entityId"], "duration": 2, "seed": 42}
        started = time.time()
        job_id = read(
            sdk.generate.with_raw_response.run_model("model_local-scene-video", body=body)
        )["job"]["jobId"]
        while True:
            job = read(sdk.jobs.with_raw_response.retrieve(job_id))["job"]
            if job["status"] in ("success", "failure", "canceled"):
                break
            time.sleep(10)
        meta = job["metadata"]
        print(
            "STATUS",
            job["status"],
            f"{time.time() - started:.0f} s",
            meta.get("local"),
            meta.get("error"),
        )
        if job["status"] == "success":
            asset = read(sdk.assets.with_raw_response.retrieve(meta["assetIds"][-1]))["asset"]
            target = folder / "scene_video.mp4"
            target.write_bytes(urllib.request.urlopen(asset["url"]).read())
            print("SAVED", target)
    finally:
        sdk.close()
        handle.stop()


if __name__ == "__main__":
    main()
