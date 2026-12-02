# SPDX-FileCopyrightText: 2026 Blender Master contributors
# SPDX-License-Identifier: GPL-3.0-or-later
"""The local server speaks the Scenario v1 API subset through the real SDK client."""

import json
import time
import urllib.error
import urllib.request

import pytest

from blender_master.core.jobs.result_metadata import texture_role
from blender_master.core.scene.glb import inspect_glb
from blender_master.local_server import media, start


@pytest.fixture
def server(tmp_path):
    handle = start(port=0, data_dir=tmp_path / "data", backend="procedural")
    yield handle
    handle.stop()


@pytest.fixture
def sdk(server):
    from scenario_sdk import Scenario

    client = Scenario(api_key="local", api_secret="local", base_url=server.base_url, max_retries=0)
    yield client
    client.close()


def read(method, *args, **kwargs):
    response = method(*args, **kwargs)
    return json.loads(response.read())


def wait_job(sdk, job_id, timeout=120):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        job = read(sdk.jobs.with_raw_response.retrieve, job_id)["job"]
        if job["status"] in ("success", "failure", "canceled"):
            return job
        time.sleep(0.1)
    raise AssertionError("job did not finish")


def fetch(url, headers=None):
    with urllib.request.urlopen(urllib.request.Request(url, headers=headers or {})) as response:
        return response.status, dict(response.headers), response.read()


def test_requests_without_credentials_are_refused(server):
    with pytest.raises(urllib.error.HTTPError) as error:
        fetch(server.base_url + "/models")
    assert error.value.code == 401


def test_catalog_lists_and_reads_models_through_the_sdk(sdk):
    page = read(sdk.models.with_raw_response.list, privacy="public", page_size=100)
    ids = {m["id"] for m in page["models"]}
    assert {
        "model_local-image",
        "model_local-pbr-material",
        "model_local-3d",
        "model_local-video",
        "model_local-music",
    } <= ids
    assert page["nextPaginationToken"] is None
    model = read(sdk.models.with_raw_response.retrieve, "model_local-image")["model"]
    assert model["capabilities"] == ["txt2img", "img2img"]
    assert {i["name"] for i in model["inputs"]} >= {"prompt", "width", "height", "seed"}
    bulk = read(sdk.models.with_raw_response.get_bulk, model_ids=["model_local-3d", "model_x"])
    assert [m["id"] for m in bulk["models"]] == ["model_local-3d"]
    private = read(sdk.models.with_raw_response.list, privacy="private", status="trained")
    assert private["models"] == []


def test_addon_lanes_accept_the_local_models(sdk):
    from blender_master.core.api.catalog import ModelRecord

    rows = read(sdk.models.with_raw_response.list, privacy="public")["models"]
    lanes = {r["id"]: ModelRecord.from_api(r).lanes for r in rows}
    assert {"image", "render_image"} <= lanes["model_local-image"]
    assert "material" in lanes["model_local-pbr-material"]
    assert "3d" in lanes["model_local-3d"]
    assert "video" in lanes["model_local-video"]
    assert "audio" in lanes["model_local-music"]


def test_dry_run_quotes_zero_and_run_produces_downloadable_assets(sdk, server):
    body = {"prompt": "mossy stone wall", "width": 256, "height": 256}
    quote = sdk.generate.with_raw_response.run_model(
        "model_local-pbr-material", body=body, dry_run="true"
    )
    assert quote.status_code == 269
    assert json.loads(quote.read()) == {
        "creativeUnitsCost": 0,
        "creativeUnitsDiscount": 0,
        "costDetails": {},
    }
    started = read(sdk.generate.with_raw_response.run_model, "model_local-pbr-material", body=body)
    job = wait_job(sdk, started["job"]["jobId"])
    assert job["status"] == "success", job["metadata"]
    assert job["jobType"] == "custom"
    assert job["metadata"]["input"]["modelId"] == "model_local-pbr-material"
    assert [h["status"] for h in job["statusHistory"]][:3] == ["pending", "queued", "in-progress"]
    ids = job["metadata"]["assetIds"]
    assets = read(sdk.assets.with_raw_response.get_bulk, asset_ids=ids)["assets"]
    roles = {texture_role(a) for a in assets}
    assert roles == {"base", "albedo", "normal", "smoothness", "metallic", "height"}
    asset = read(sdk.assets.with_raw_response.retrieve, ids[0], original_assets=True)["asset"]
    assert asset["status"] == "success" and asset["mimeType"] == "image/png"
    assert asset["url"].startswith(server.origin + "/files/")
    status, headers, data = fetch(asset["url"])
    assert status == 200 and len(data) == asset["properties"]["size"]
    assert headers["Content-Type"] == "image/png"
    assert media.read_png(data)[:2] == (256, 256)
    status, headers, part = fetch(asset["url"], {"Range": "bytes=8-"})
    assert status == 206 and part == data[8:]
    history = read(sdk.jobs.with_raw_response.list, page_size=10, hide_results=False)
    assert history["jobs"][0]["jobId"] == job["jobId"]


@pytest.mark.parametrize(
    ("model_id", "body", "mime", "check"),
    [
        ("model_local-image", {"prompt": "a red barn", "width": 128, "height": 96}, "image/png",
         lambda d: media.read_png(d)[:2] == (128, 96)),
        ("model_local-3d", {"prompt": "a boulder"}, "model/gltf-binary",
         lambda d: inspect_glb(d)["meshes"]),
        ("model_local-music", {"prompt": "calm ambient", "duration": 5}, "audio/wav",
         lambda d: d[:4] == b"RIFF" and d[8:12] == b"WAVE"),
        ("model_local-video", {"prompt": "ocean waves", "duration": 1}, "video/mp4",
         lambda d: d[4:8] == b"ftyp" and b"avc1" in d[:4096] + d[-8192:]),
    ],
)  # fmt: skip
def test_each_lane_returns_a_valid_file(sdk, model_id, body, mime, check):
    started = read(sdk.generate.with_raw_response.run_model, model_id, body=body)
    job = wait_job(sdk, started["job"]["jobId"])
    assert job["status"] == "success", job["metadata"]
    asset = read(sdk.assets.with_raw_response.retrieve, job["metadata"]["assetIds"][-1])["asset"]
    assert asset["mimeType"] == mime
    _, _, data = fetch(asset["url"])
    assert check(data)


def test_upload_flow_imports_an_asset_used_as_a_reference(sdk):
    png = media.png_bytes(32, 32, bytes([200, 40, 40]) * 1024)
    created = read(
        sdk.uploads.with_raw_response.create,
        kind="image",
        file_name="ref.png",
        content_type="image/png",
        file_size=len(png),
        parts=1,
    )["upload"]
    assert created["status"] == "pending"
    part = created["parts"][0]
    request = urllib.request.Request(
        part["url"], data=png, method="PUT", headers={"Content-Type": "image/png"}
    )
    with urllib.request.urlopen(request) as response:
        assert response.status == 200
    done = read(sdk.uploads.with_raw_response.trigger_action, created["id"], action="complete")
    assert done["upload"]["status"] == "imported"
    asset_id = done["upload"]["entityId"]
    again = read(sdk.uploads.with_raw_response.retrieve, created["id"])["upload"]
    assert again["entityId"] == asset_id
    body = {"prompt": "red", "referenceImages": [asset_id], "width": 64, "height": 64}
    job = wait_job(
        sdk,
        read(sdk.generate.with_raw_response.run_model, "model_local-image", body=body)["job"][
            "jobId"
        ],
    )
    assert job["status"] == "success"
    asset = read(sdk.assets.with_raw_response.retrieve, job["metadata"]["assetIds"][0])["asset"]
    assert asset["metadata"]["type"] == "inference-img2img"


def test_missing_input_asset_fails_with_a_plain_message(sdk):
    body = {"prompt": "x", "referenceImages": ["asset_missing0000000000000000"]}
    job = wait_job(
        sdk,
        read(sdk.generate.with_raw_response.run_model, "model_local-image", body=body)["job"][
            "jobId"
        ],
    )
    assert job["status"] == "failure"
    assert "not found" in job["metadata"]["error"]


def test_organization_prompts_and_unknown_routes(sdk, server):
    started = read(
        sdk.generate.with_raw_response.run_model,
        "model_local-image",
        body={"prompt": "tag me", "width": 64, "height": 64},
    )
    asset_id = wait_job(sdk, started["job"]["jobId"])["metadata"]["assetIds"][0]
    tags = read(sdk.assets.with_raw_response.update_tags, asset_id, add=["hero"], strict=False)
    assert tags == {"added": ["hero"], "deleted": []}
    collection = read(sdk.collections.with_raw_response.create, name="Props")["collection"]
    added = read(
        sdk.collections.with_raw_response.assets.add, collection["id"], asset_ids=[asset_id]
    )
    assert added["collection"]["assetCount"] == 1
    page = read(sdk.assets.with_raw_response.list, collection_id=collection["id"], page_size=10)
    assert [a["id"] for a in page["assets"]] == [asset_id]
    search = read(sdk.search.with_raw_response.asset_search, query="tag me", limit=10, offset=0)
    assert search["hits"][0]["id"] == asset_id
    removed = read(
        sdk.collections.with_raw_response.assets.remove, collection["id"], asset_ids=[asset_id]
    )
    assert removed["collection"]["assetCount"] == 0
    spark = read(
        sdk.generate.with_raw_response.prompt, mode="completion", prompt="a cat", num_results=2
    )
    job = read(sdk.jobs.with_raw_response.retrieve, spark["job"]["jobId"])["job"]
    assert job["jobType"] == "generate-prompt" and len(job["metadata"]["output"]["prompts"]) == 2
    translated = read(sdk.generate.with_raw_response.translate, prompt="un chat")
    assert translated["job"]["metadata"]["output"]["translation"] == "un chat"
    assert read(sdk.teams.with_raw_response.list)["teams"]
    with pytest.raises(urllib.error.HTTPError) as error:
        fetch(server.base_url + "/usages", {"Authorization": "Basic eDp5"})
    assert error.value.code == 404


def test_cancel_and_restart_keep_records(tmp_path):
    handle = start(port=0, data_dir=tmp_path / "d", backend="procedural")
    from scenario_sdk import Scenario

    sdk = Scenario(api_key="k", api_secret="s", base_url=handle.base_url, max_retries=0)
    try:
        started = read(
            sdk.generate.with_raw_response.run_model,
            "model_local-music",
            body={"prompt": "long", "duration": 60},
        )
        job_id = started["job"]["jobId"]
        read(sdk.jobs.with_raw_response.trigger_action, job_id, action="cancel")
        assert wait_job(sdk, job_id)["status"] == "canceled"
    finally:
        sdk.close()
        handle.stop()
    handle = start(port=0, data_dir=tmp_path / "d", backend="procedural")
    sdk = Scenario(api_key="k", api_secret="s", base_url=handle.base_url, max_retries=0)
    try:
        assert read(sdk.jobs.with_raw_response.retrieve, job_id)["job"]["status"] == "canceled"
    finally:
        sdk.close()
        handle.stop()


def test_adapter_quotes_and_submits_against_the_local_server(server):
    """Runs when the addon's adapter accepts a loopback http base URL."""
    from blender_master.core.api import sdk_adapter

    credentials = sdk_adapter.Credentials("local", "local")
    try:
        adapter = sdk_adapter.SDKAdapter(credentials, online=lambda: True, base_url=server.base_url)
    except ValueError:
        pytest.skip("this adapter build accepts HTTPS base URLs only")
    with adapter:
        record = adapter.model("model_local-image")
        estimate = adapter.estimate_model(
            record, {"prompt": "a lighthouse", "width": 256, "height": 256}
        )
        assert estimate.cost == 0
        job = adapter.submit_estimate(estimate, before_send=lambda: None)
        deadline = time.monotonic() + 60
        while adapter.job(job["jobId"])["status"] != "success":
            assert time.monotonic() < deadline
            time.sleep(0.1)
        assets = adapter.bulk_assets(adapter.job(job["jobId"])["metadata"]["assetIds"])
        assert all(a["status"] == "success" for a in assets.values())


def test_tiling_hides_bright_borders_and_wraps_without_a_seam():
    # A generated texture often has a bright frame; neither copy's seam may show.
    width = height = 64
    rgb = bytearray()
    for y in range(height):
        for x in range(width):
            edge = x in (0, width - 1) or y in (0, height - 1)
            value = 255 if edge else 40 + x  # a horizontal ramp inside a white frame
            rgb += bytes((value, value, value))
    out = media.make_tileable(width, height, bytes(rgb))

    def at(x, y):
        return out[(y * width + x) * 3]

    assert max(out[0::3]) < 120, "the white frame leaked into the tiled image"
    for y in range(height):
        assert abs(at(0, y) - at(width - 1, y)) <= 3
    for x in range(width):
        assert abs(at(x, 0) - at(x, height - 1)) <= 3


def test_tiling_does_not_repeat_the_texture_every_half_size():
    # A half-offset blend with complementary weights repeats every half width; the
    # middle of the result must stay the generated image itself.
    import random

    rng = random.Random(7)
    width = height = 64
    rgb = bytes(rng.randrange(256) for _ in range(width * height * 3))
    out = media.make_tileable(width, height, rgb)
    half = width // 2
    differences = [
        abs(out[(y * width + x) * 3] - out[(y * width + x + half) * 3])
        for y in range(height)
        for x in range(half)
    ]
    assert sum(differences) / len(differences) > 30
    middle = (height // 2 * width + half) * 3
    assert out[middle : middle + 3] == rgb[middle : middle + 3]
