# SPDX-FileCopyrightText: 2026 Scenario Inc.
# SPDX-License-Identifier: GPL-3.0-or-later
"""Lane filters added in 0.6.0: Render Image, Render Video, Edit 3D."""

import json
import typing
from pathlib import Path

from blender_master.core.api import catalog
from blender_master.core.scene.panorama_contract import PANORAMA_MODELS
from tools import audit_payloads


def rec(model_id, name, caps, tags=(), inputs=(), desc=""):
    return catalog.ModelRecord.from_api(
        {
            "id": model_id,
            "name": name,
            "capabilities": list(caps),
            "tags": list(tags),
            "status": "trained",
            "inputs": list(inputs),
            "shortDescription": desc,
        }
    )


RECORDS = [
    rec(
        "model_google-gemini-3-1-flash",
        "Gemini 3.1",
        ["txt2img", "img2img", "video2img"],
        ["sc:featured"],
    ),
    rec("model_bria-remove-background", "Bria Remove Background", ["img2img"]),
    rec("model_patina-material", "PATINA Material", ["txt2img", "img2img"]),
    rec("model_some-lora", "Cartoon Backgrounds 2.0", ["txt2img", "img2img"], ["sc:scenario"]),
    rec("model_scenario-llm", "Scenario LLM", ["txt2txt", "img2txt"], ["tool"]),
    rec("model_bytedance-seedance-2-5", "Seedance 2.5", ["txt2video", "img2video", "video2video"]),
    rec("model_minimax-h3", "Minimax H3", ["txt2video", "img2video", "video2video"]),
    rec("model_kling-v3-i2v-pro", "Kling V3 I2V Pro", ["img2video"]),
    rec(
        "model_meshy-7-retexture",
        "Meshy 7 - Retexture",
        ["3d23d"],
        inputs=[
            {"name": "model", "type": "file", "kind": "3d"},
            {"name": "imageStyle", "type": "file", "kind": "image"},
        ],
    ),
    rec(
        "model_tripo-retopology",
        "Tripo Retopology",
        ["3d23d"],
        inputs=[{"name": "model", "type": "file", "kind": "3d"}],
    ),
    rec(
        "model_tencent-uv-unwrapping",
        "Tencent UV Unwrapping",
        ["3d23d"],
        inputs=[{"name": "file3d", "type": "file", "kind": "3d"}],
    ),
    rec("model_meshy-7-txt23d", "Meshy 7 - Text-to-3D", ["txt23d"]),
]


def ids(records):
    return [r.id for r in records]


def test_render_image_lane_keeps_edit_models_and_drops_utilities_and_patina():
    got = ids(catalog.models_for_lane("render_image", RECORDS))
    assert got[0] == "model_google-gemini-3-1-flash"
    assert "model_some-lora" in got
    assert "model_bria-remove-background" not in got
    assert "model_patina-material" not in got
    assert "model_scenario-llm" not in got


def test_render_video_lane_needs_a_video_input():
    got = ids(catalog.models_for_lane("render_video", RECORDS))
    assert got[:2] == ["model_bytedance-seedance-2-5", "model_minimax-h3"]
    assert "model_kling-v3-i2v-pro" not in got


def test_render_video_default_is_seedance_2_5_whatever_else_the_catalog_lists():
    # The first model is what a new Render Video form shows. A deprecated predecessor never
    # appears, and an unranked relative (video-to-video only) follows the curated models.
    older = rec(
        "model_bytedance-seedance-2-0",
        "Seedance 2.0",
        ["txt2video", "img2video", "video2video"],
        ["deprecated:model_bytedance-seedance-2-5"],
    )
    draft = rec(
        "model_bytedance-seedance-2-5-draft-complete",
        "Seedance 2.5 Draft Complete",
        ["video2video"],
    )
    shuffled = [draft, older, *reversed(RECORDS)]
    got = ids(catalog.models_for_lane("render_video", shuffled))
    # Blender Master lists its free local model first; Seedance 2.5 leads the cloud models.
    assert got[0] == "model_bytedance-seedance-2-5" == catalog.DEFAULT_MODELS["render_video"][1]
    assert catalog.DEFAULT_MODELS["render_video"][0] == catalog.LOCAL_SCENE_VIDEO_MODEL
    assert "model_bytedance-seedance-2-0" not in got
    assert got.index("model_bytedance-seedance-2-5-draft-complete") > got.index("model_minimax-h3")


def test_edit3d_lane_and_tasks():
    assert ids(catalog.models_for_lane("edit3d", RECORDS)) == [
        "model_meshy-7-retexture",
        "model_tripo-retopology",
        "model_tencent-uv-unwrapping",
    ]
    assert ids(catalog.edit3d_models("RETEXTURE", RECORDS)) == ["model_meshy-7-retexture"]
    assert ids(catalog.edit3d_models("REMESH", RECORDS)) == ["model_tripo-retopology"]
    assert ids(catalog.edit3d_models("UV", RECORDS)) == ["model_tencent-uv-unwrapping"]
    assert ids(catalog.edit3d_models("RIG", RECORDS)) == []
    assert len(catalog.edit3d_models("ALL", RECORDS)) == 3
    assert (
        "model_rodin-hyper3d-bang" in catalog.edit3d_task("PARTS")[3]
        and "model_rodin-hyper3d-bang" in catalog.edit3d_task("RETEXTURE")[3]
    )
    assert catalog.edit3d_task("REMESH")[1] == "Remesh"
    assert catalog.edit3d_task("nope")[0] == "ALL"


def test_retexture_starts_on_meshy_7_then_the_scene_edit_models():
    # Meshy 7 repaints the whole outfit in about a minute; applying it in place keeps the
    # source's head. The scene-edit models keep the face themselves, in 10 to 16 minutes.
    inputs = [
        {"name": "images", "type": "file_array", "kind": "image"},
        {"name": "sceneFile", "type": "file", "kind": "3d"},
        {"name": "prompt", "type": "string"},
    ]
    caps = ["img23d", "3d23d", "txt23d"]
    opus = rec("model_scenario-claude-opus-5-5-3d", "Claude Opus 5.5 3D", caps, inputs=inputs)
    astra = rec("model_scenario-gpt6-astra-3d", "GPT-6 Astra 3D", caps, inputs=inputs)
    shuffled = [astra, *reversed(RECORDS), opus]
    assert ids(catalog.edit3d_models("RETEXTURE", shuffled)) == [
        "model_meshy-7-retexture",
        "model_scenario-claude-opus-5-5-3d",
        "model_scenario-gpt6-astra-3d",
    ]
    assert catalog.DEFAULT_MODELS["edit3d"][:2] == [
        "model_meshy-7-retexture",
        "model_scenario-claude-opus-5-5-3d",
    ]
    assert ids(catalog.models_for_lane("edit3d", shuffled))[0] == "model_meshy-7-retexture"
    # The selected mesh goes to the scene file, not to the reference images listed first.
    assert catalog.mesh_param(opus) == "sceneFile"
    # Retexture is their only Edit 3D task, and they still build in the 3D lane.
    tasks = [task for task, _label, _desc, models in catalog.EDIT3D_TASKS if opus.id in models]
    assert tasks == ["RETEXTURE"]
    assert opus.id in ids(catalog.models_for_lane("3d", shuffled))


def test_only_the_slow_scene_edit_models_show_an_expected_wait():
    assert catalog.expected_wait("model_scenario-claude-opus-5-5-3d") == (
        "Slow: about 12 to 16 minutes on a 55,000-triangle character"
    )
    assert catalog.expected_wait("model_scenario-gpt6-astra-3d") == (
        "Slow: about 10 minutes on a 55,000-triangle character"
    )
    assert catalog.expected_wait("model_meshy-7-retexture") is None
    assert catalog.expected_wait("model_unknown") is None


def test_text_to_motion_models_join_the_animate_task_first_and_stay_3d_results():
    motion = [
        rec(
            "model_uthana-text-to-motion-3.0",
            "Uthana Text to Motion 3.0",
            ["txt23d"],
            inputs=[{"name": "characterFile", "type": "file", "kind": "3d"}],
        ),
        rec("model_viggle-text-to-motion", "Viggle Text to Motion", ["txt23d"]),
        rec("model_meshy-text-to-motion", "Meshy Text to Motion", ["txt23d"]),
        rec(
            "model_meshy-animation",
            "Meshy Animation",
            ["3d23d"],
            inputs=[{"name": "model", "type": "file", "kind": "3d"}],
        ),
    ]
    records = RECORDS + motion
    assert ids(catalog.edit3d_models("ANIMATE", records)) == [
        "model_uthana-text-to-motion-3.0",
        "model_viggle-text-to-motion",
        "model_meshy-animation",
    ]
    # Only the curated text-to-motion models join Edit 3D; they still generate in 3D.
    assert "model_meshy-text-to-motion" not in ids(catalog.edit3d_models("ALL", records))
    assert motion[1].lanes == {"3d", "edit3d"}
    assert catalog.model_kind(motion[1]) == "3d"


def test_meshy_library_motions_are_named_with_an_other_id_escape():
    items = catalog.choice_items("model_meshy-animation", "actionId")
    assert items[1][:2] == ("30", "Walk")
    assert items[1][2] == "Casual_Walk (library ID 30)"
    assert items[-1][0] == catalog.OTHER_CHOICE
    assert {"Idle", "Run", "Wave hello", "Jump"} <= {label for _id, label, _d in items}
    assert len(items) == len({value for value, _label, _d in items}) <= 20
    assert catalog.choice_items("model_meshy-animation", "heightMeters") == []
    assert catalog.choice_items("model_other", "actionId") == []


def test_mesh_param_and_tagged_models():
    assert catalog.mesh_param(RECORDS[8]) == "model"
    assert catalog.mesh_param(RECORDS[10]) == "file3d"
    assert catalog.mesh_param(RECORDS[0]) is None
    assert catalog.tagged_video_model("model_bytedance-seedance-2-0-mini")
    assert not catalog.tagged_video_model("model_minimax-h3")


def test_every_curated_edit3d_model_belongs_to_a_task():
    tasked = {m for task in catalog.EDIT3D_TASKS for m in task[3]}
    assert set(catalog.DEFAULT_MODELS["edit3d"]) <= tasked


def test_trained_records_are_excluded_from_every_lane():
    lora = catalog.ModelRecord.from_api(
        {
            "id": "model_lora1",
            "name": "Cartoon Backgrounds 2.0",
            "type": "flux.1-lora",
            "capabilities": ["txt2img", "img2img"],
            "tags": ["sc:scenario"],
            "status": "trained",
        }
    )
    trained = catalog.ModelRecord.from_api(
        {
            "id": "model_lora2",
            "name": "Neo3D Realism",
            "type": "custom",
            "capabilities": ["txt2img"],
            "parentModelId": "model_flux",
            "status": "trained",
        }
    )
    composition = catalog.ModelRecord.from_api(
        {
            "id": "model_mix",
            "name": "Mix",
            "type": "flux.1-composition",
            "capabilities": ["txt2img"],
            "concepts": [{"modelId": "model_lora1", "scale": 0.5}],
            "status": "trained",
        }
    )
    private = catalog.ModelRecord.from_api(
        {
            "id": "model_private",
            "name": "Team model",
            "type": "custom",
            "privacy": "private",
            "capabilities": ["txt2img"],
            "status": "trained",
        }
    )
    kinds = [catalog.trained_kind(r) for r in (lora, trained, composition, private)]
    assert kinds == ["lora", "unsupported", "composition", "custom_private"]
    assert all(catalog.is_trained(r) for r in (lora, trained, composition))
    assert not catalog.is_trained(RECORDS[0])
    got = ids(catalog.models_for_lane("image", RECORDS + [lora, trained, composition]))
    assert got == ids(catalog.models_for_lane("image", RECORDS))
    assert "model_lora1" not in ids(catalog.models_for_lane("render_image", RECORDS + [lora]))


def test_private_custom_models_keep_their_former_lane_behavior():
    # A plain private model is an ordinary runnable model: the former LoRA exclusion listed it
    # once a saved selection or MCP read added it to the records, and so does is_trained.
    private = catalog.ModelRecord.from_api(
        {
            "id": "model_private",
            "name": "Team model",
            "type": "custom",
            "privacy": "private",
            "capabilities": ["txt2img", "img2img"],
            "status": "trained",
        }
    )
    mesh_edit = catalog.ModelRecord.from_api(
        {
            "id": "model_private-retexture",
            "name": "Team retexture",
            "type": "custom",
            "privacy": "private",
            "capabilities": ["3d23d"],
            "status": "trained",
        }
    )
    assert catalog.trained_kind(private) == "custom_private"
    assert not catalog.is_trained(private) and not catalog.is_trained(mesh_edit)
    assert ids(catalog.models_for_lane("image", RECORDS + [private])) == [
        *ids(catalog.models_for_lane("image", RECORDS)),
        "model_private",
    ]
    assert "model_private" in ids(catalog.models_for_lane("render_image", RECORDS + [private]))
    assert "model_private-retexture" in ids(catalog.edit3d_models("ALL", RECORDS + [mesh_edit]))


def _former_lora_exclusion(record):
    """The blanket exclusion catalog.is_lora applied before trained kinds existed."""
    raw = record.raw
    if record.type and record.type != "custom":
        return True
    return bool(raw.get("parentModelId") or raw.get("trainingImagesNumber") or raw.get("concepts"))


def test_is_trained_matches_the_former_lane_exclusion():
    lineages = (
        {},
        {"parentModelId": "model_base"},
        {"trainingImagesNumber": 3},
        {"concepts": [{}]},
    )
    types = sorted(_sdk_model_types()) + ["", "future-model-type"]
    for model_type in types:
        for privacy in ("", "public", "unlisted", "private"):
            for lineage in lineages:
                record = catalog.ModelRecord.from_api(
                    {"id": "m", "type": model_type, "privacy": privacy, **lineage}
                )
                assert catalog.is_trained(record) == _former_lora_exclusion(record), (
                    model_type,
                    privacy,
                    lineage,
                )
    for malformed in ({"name": "future"}, ["flux.1-lora"], 5, True):
        record = catalog.ModelRecord.from_api({"id": "m", "type": malformed})
        assert catalog.is_trained(record) and _former_lora_exclusion(record)


def test_is_trained_is_a_lane_filter_not_a_trained_model_test():
    # Routing must not use is_trained to pick trained models: it also hides hosted base types
    # and keeps private custom models listed.
    hosted = catalog.ModelRecord.from_api({"id": "m", "type": "flux.1-pro"})
    private = catalog.ModelRecord.from_api({"id": "p", "type": "custom", "privacy": "private"})
    assert catalog.is_trained(hosted) and catalog.trained_kind(hosted) == "unsupported"
    assert not catalog.is_trained(private) and catalog.trained_kind(private) == "custom_private"
    for model_type in _sdk_model_types():
        record = catalog.ModelRecord.from_api({"id": "m", "type": model_type})
        usable = catalog.trained_kind(record) in catalog.USABLE_TRAINED_KINDS
        assert usable == (model_type in SDK_LORA_TYPES or model_type == "flux.1-composition")
        assert not usable or catalog.is_trained(record)


def test_malformed_record_types_are_unsupported_without_failing_lanes():
    malformed = [
        catalog.ModelRecord.from_api(
            {"id": f"model_odd{index}", "name": "Odd", "type": value, "capabilities": ["txt2img"]}
        )
        for index, value in enumerate(({"name": "future"}, ["flux.1-lora"], 5))
    ]
    assert [catalog.trained_kind(r) for r in malformed] == ["unsupported"] * 3
    assert [catalog.trained_kind(r, private_list=True) for r in malformed] == ["unsupported"] * 3
    assert ids(catalog.models_for_lane("image", RECORDS + malformed)) == ids(
        catalog.models_for_lane("image", RECORDS)
    )
    pairs = catalog.trained_models(malformed[:1], malformed[1:])
    assert [(kind, r.id) for kind, r in pairs] == [("unsupported", "model_odd0")]


def _sdk_model_types():
    from scenario_sdk.types import (
        model_get_bulk_response,
        model_list_response,
        model_retrieve_response,
    )

    models = (
        model_retrieve_response.Model,
        model_get_bulk_response.Model,
        model_list_response.ModelListResponse,
    )
    found = [set(typing.get_args(model.model_fields["type"].annotation)) for model in models]
    assert found[0] == found[1] == found[2]
    return found[0]


# Pinned scenario-sdk 2.5.0 model type literals. An SDK upgrade that changes this set needs a
# classification review before the expected kinds below are updated.
SDK_LORA_TYPES = {
    "flux.1-kontext-lora",
    "flux.1-krea-lora",
    "flux.1-lora",
    "flux.2-dev-edit-lora",
    "flux.2-dev-lora",
    "flux.2-klein-4b-edit-lora",
    "flux.2-klein-4b-lora",
    "flux.2-klein-9b-edit-lora",
    "flux.2-klein-9b-lora",
    "flux.2-klein-base-4b-edit-lora",
    "flux.2-klein-base-4b-lora",
    "flux.2-klein-base-9b-edit-lora",
    "flux.2-klein-base-9b-lora",
    "qwen-image-2512-lora",
    "qwen-image-edit-2509-lora",
    "qwen-image-edit-2511-lora",
    "qwen-image-edit-lora",
    "qwen-image-lora",
    "zimage-de-turbo-lora",
    "zimage-lora",
    "zimage-turbo-lora",
}
SDK_UNSUPPORTED_TYPES = {
    "elevenlabs-voice",
    "flux.1",
    "flux.1-kontext-dev",
    "flux.1-krea-dev",
    "flux.1-pro",
    "flux.1.1-pro-ultra",
    "flux1.1-pro",
    "gpt-image-1",
}


def test_trained_kind_classifies_every_pinned_sdk_model_type():
    assert _sdk_model_types() == SDK_LORA_TYPES | SDK_UNSUPPORTED_TYPES | {
        "flux.1-composition",
        "custom",
    }
    for model_type in _sdk_model_types():
        for privacy in ("public", "private"):
            record = catalog.ModelRecord.from_api(
                {"id": "m", "type": model_type, "privacy": privacy}
            )
            if model_type in SDK_LORA_TYPES:
                expected = "lora"
            elif model_type == "flux.1-composition":
                expected = "composition"
            elif model_type == "custom":
                expected = "custom_private" if privacy == "private" else None
            else:
                expected = "unsupported"
            assert catalog.trained_kind(record) == expected, (model_type, privacy)
            # Membership of the selected scope's private list makes a plain record private.
            listed = "custom_private" if model_type == "custom" else expected
            assert catalog.trained_kind(record, private_list=True) == listed, model_type


def test_custom_lineage_and_unknown_types_are_unsupported_not_routes():
    for raw in (
        {"type": "custom", "trainingImagesNumber": 12},
        {"type": "custom", "concepts": [{"modelId": "model_lora1"}]},
        {"type": "custom", "parentModelId": "model_base", "privacy": "private"},
        {"type": "future-model-type"},
    ):
        assert (
            catalog.trained_kind(catalog.ModelRecord.from_api({"id": "m", **raw})) == "unsupported"
        )
    for raw in (
        {},
        {"type": "custom", "trainingImagesNumber": 0},
        {"type": "custom", "privacy": "unlisted"},
    ):
        record = catalog.ModelRecord.from_api({"id": "m", **raw})
        assert catalog.trained_kind(record) is None
        assert catalog.trained_kind(record, private_list=True) == "custom_private"


def test_trained_models_lists_private_scope_then_public_loras_once():
    def record(model_id, model_type, privacy):
        return catalog.ModelRecord.from_api(
            {"id": model_id, "type": model_type, "privacy": privacy}
        )

    private = [
        record("private-lora", "flux.1-lora", "private"),
        record("private-mix", "flux.1-composition", "private"),
        record("private-custom", "custom", "private"),
        record("unlisted-custom", "custom", "unlisted"),
        record("voice", "elevenlabs-voice", "private"),
        record("private-lora", "flux.1-lora", "private"),
    ]
    public = [
        record("base", "custom", "public"),
        record("public-lora", "qwen-image-lora", "public"),
        record("public-mix", "flux.1-composition", "public"),
        record("hosted", "flux.1-pro", "public"),
        record("private-lora", "flux.1-lora", "public"),
    ]
    pairs = catalog.trained_models(private, public)
    assert [(kind, r.id) for kind, r in pairs] == [
        ("lora", "private-lora"),
        ("composition", "private-mix"),
        ("custom_private", "private-custom"),
        ("custom_private", "unlisted-custom"),
        ("unsupported", "voice"),
        ("lora", "public-lora"),
        ("composition", "public-mix"),
    ]
    # One definition: each pair's kind is trained_kind in its list's privacy context.
    private_ids = {r.id for r in private}
    assert all(
        kind == catalog.trained_kind(r, private_list=r.id in private_ids) for kind, r in pairs
    )
    assert pairs[0][1].privacy == "private"
    assert catalog.trained_models([], []) == []


def test_audio_lane_lists_speech_music_and_sfx_models():
    music = rec("model_elevenlabs-music-v2-5", "ElevenLabs Music v2.5", ["txt2audio"])
    cover = rec("model_minimax-music-cover", "Minimax Music Cover", ["audio2audio"])
    got = ids(catalog.models_for_lane("audio", RECORDS + [music, cover]))
    assert got == ["model_elevenlabs-music-v2-5", "model_minimax-music-cover"]
    assert "model_google-gemini-3-1-flash" not in got
    assert catalog.DEFAULT_MODELS["render_image"][0] == "model_openai-gpt-image-2-5-sunburst"


def test_a_newer_version_takes_the_older_ones_place_and_a_live_older_one_follows():
    curated = catalog.DEFAULT_MODELS
    for lane, newer, older in (
        ("image", "model_google-gemini-nano-banana-2-1", "model_google-gemini-3-1-flash"),
        ("render_image", "model_google-gemini-nano-banana-2-1", "model_google-gemini-3-1-flash"),
        ("audio", "model_lyria-3-5", "model_lyria-3-pro"),
        ("audio", "model_elevenlabs-tts-v4", "model_elevenlabs-tts-v3"),
        ("edit3d", "model_tripo-retopology-v3", "model_tripo-retopology"),
    ):
        assert curated[lane].index(older) == curated[lane].index(newer) + 1, (lane, newer)
    # Remesh offers Tripo Retopology v3 first; saved jobs on the older model keep their task.
    retopology_v3 = rec(
        "model_tripo-retopology-v3",
        "Tripo Retopology v3",
        ["3d23d"],
        inputs=[{"name": "model", "type": "file", "kind": "3d"}],
    )
    assert ids(catalog.edit3d_models("REMESH", RECORDS + [retopology_v3])) == [
        "model_tripo-retopology-v3",
        "model_tripo-retopology",
    ]
    assert catalog.edit3d_task("REMESH")[3][0] == "model_tripo-retopology-v3"


def _recorded(model_id):
    path = Path(__file__).resolve().parents[1] / f"fixtures/models/{model_id}.json"
    return catalog.ModelRecord.from_api(json.loads(path.read_text())["model"])


def test_environment_lane_lists_only_verified_panorama_contracts_in_curated_order():
    panoramas = [_recorded(model_id) for model_id in reversed(PANORAMA_MODELS)]
    lookalike = rec(
        "model_other-skybox", "Other Skybox", ["txt2img", "img2img"], ["sc:skybox", "skybox"]
    )
    records = RECORDS + panoramas + [lookalike]
    assert catalog.GENERATION_LANES[-1] == "panorama"
    assert catalog.lane_kind("panorama") == "image"
    assert catalog.DEFAULT_MODELS["panorama"] == list(PANORAMA_MODELS)
    assert ids(catalog.models_for_lane("panorama", records)) == list(PANORAMA_MODELS)
    for record in panoramas:
        assert "panorama" in record.lanes
    assert "panorama" not in lookalike.lanes
    assert "panorama" not in catalog.ModelRecord.from_api({"id": "model_x"}).lanes


def test_panorama_models_keep_their_former_image_and_render_image_lanes():
    # Removing them from these lanes is a behavior change awaiting a maintainer
    # decision; the Environment lane is added alongside them.
    records = RECORDS + [_recorded(model_id) for model_id in PANORAMA_MODELS]
    image = ids(catalog.models_for_lane("image", records))
    render = ids(catalog.models_for_lane("render_image", records))
    assert set(PANORAMA_MODELS) <= set(image)
    # The upscaler is tagged as a tool, so Render Image already left it out.
    assert set(render) & set(PANORAMA_MODELS) == set(PANORAMA_MODELS) - {
        "model_sc-upscale-flux-skybox"
    }


def test_payload_audit_inventory_includes_the_environment_lane():
    surfaced = audit_payloads.surfaced_model_ids()
    for model_id in PANORAMA_MODELS:
        assert "lane:panorama" in surfaced[model_id]
