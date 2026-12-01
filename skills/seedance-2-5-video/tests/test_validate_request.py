from pathlib import Path
import json
import subprocess
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from scripts.validate_request import validate_manifest


def codes(diagnostics):
    return {item.code for item in diagnostics}


class ValidateManifestTests(unittest.TestCase):
    def load_fixture(self, name):
        return json.loads((ROOT / "tests" / "fixtures" / name).read_text())

    def test_valid_reference_manifest_has_no_errors(self):
        diagnostics = validate_manifest(self.load_fixture("valid_reference.json"))
        self.assertFalse([item for item in diagnostics if item.level == "error"])

    def test_first_frame_cannot_mix_with_reference_images(self):
        diagnostics = validate_manifest(self.load_fixture("invalid_first_frame_mix.json"))
        self.assertIn("mutually-exclusive-inputs", codes(diagnostics))

    def test_edit_requires_auto_duration(self):
        diagnostics = validate_manifest(self.load_fixture("invalid_edit_duration.json"))
        self.assertIn("edit-duration-auto", codes(diagnostics))

    def test_last_frame_requires_first_frame(self):
        manifest = {
            "model_id": "model_bytedance-seedance-2-5",
            "mode": "first_last_frame",
            "parameters": {"prompt": "Connect anchors.", "lastFrameImage": "asset_last"},
        }
        self.assertIn("last-frame-needs-first", codes(validate_manifest(manifest)))

    def test_rejects_scenario_unsupported_resolution(self):
        manifest = {
            "model_id": "model_bytedance-seedance-2-5",
            "mode": "text",
            "parameters": {"prompt": "Test.", "duration": 15, "resolution": "4K"},
        }
        self.assertIn("invalid-resolution", codes(validate_manifest(manifest)))

    def test_reference_tags_must_resolve(self):
        manifest = {
            "model_id": "model_bytedance-seedance-2-5",
            "mode": "reference",
            "parameters": {
                "prompt": "@image2 defines the product.",
                "referenceImages": ["asset_one"],
                "duration": 15,
                "resolution": "720p",
            },
        }
        self.assertIn("unbound-reference-tag", codes(validate_manifest(manifest)))

    def test_cli_returns_nonzero_for_hard_errors(self):
        result = subprocess.run(
            [sys.executable, str(ROOT / "scripts" / "validate_request.py"),
             str(ROOT / "tests" / "fixtures" / "invalid_edit_duration.json")],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(result.returncode, 1)
        self.assertIn("edit-duration-auto", result.stdout)

    def test_rejects_wrong_model_id(self):
        manifest = {
            "model_id": "model_other",
            "mode": "text",
            "parameters": {"prompt": "Test."},
        }
        self.assertIn("invalid-model", codes(validate_manifest(manifest)))

    def test_rejects_unknown_mode(self):
        manifest = {
            "model_id": "model_bytedance-seedance-2-5",
            "mode": "image_to_video",
            "parameters": {"prompt": "Test."},
        }
        self.assertIn("invalid-mode", codes(validate_manifest(manifest)))

    def test_accepts_every_supported_mode(self):
        parameters_by_mode = {
            "text": {"prompt": "Create a shot."},
            "first_frame": {"image": "asset_first"},
            "first_last_frame": {
                "image": "asset_first",
                "lastFrameImage": "asset_last",
            },
            "reference": {"referenceImages": ["asset_product"]},
            "edit": {"referenceVideos": ["asset_source"], "duration": -1},
            "extend": {"referenceVideos": ["asset_source"]},
        }
        for mode, parameters in parameters_by_mode.items():
            with self.subTest(mode=mode):
                manifest = {
                    "model_id": "model_bytedance-seedance-2-5",
                    "mode": mode,
                    "parameters": parameters,
                }
                self.assertNotIn("invalid-mode", codes(validate_manifest(manifest)))

    def test_rejects_non_object_parameters(self):
        manifest = {
            "model_id": "model_bytedance-seedance-2-5",
            "mode": "text",
            "parameters": [],
        }
        self.assertIn("invalid-parameters", codes(validate_manifest(manifest)))

    def test_rejects_non_string_prompt(self):
        manifest = {
            "model_id": "model_bytedance-seedance-2-5",
            "mode": "text",
            "parameters": {"prompt": 42},
        }
        self.assertIn("invalid-prompt", codes(validate_manifest(manifest)))

    def test_rejects_prompt_over_6000_characters(self):
        manifest = {
            "model_id": "model_bytedance-seedance-2-5",
            "mode": "text",
            "parameters": {"prompt": "x" * 6001},
        }
        self.assertIn("prompt-too-long", codes(validate_manifest(manifest)))

    def test_accepts_prompt_at_6000_characters(self):
        manifest = {
            "model_id": "model_bytedance-seedance-2-5",
            "mode": "text",
            "parameters": {"prompt": "x" * 6000},
        }
        self.assertNotIn("prompt-too-long", codes(validate_manifest(manifest)))

    def test_prompt_is_optional_when_media_is_supplied(self):
        media_cases = [
            ("first_frame", {"image": "asset_first"}),
            ("reference", {"referenceImages": ["asset_image"]}),
            ("reference", {"referenceVideos": ["asset_video"]}),
            ("reference", {"referenceAudio": ["asset_audio"]}),
        ]
        for mode, parameters in media_cases:
            with self.subTest(mode=mode, parameters=parameters):
                manifest = {
                    "model_id": "model_bytedance-seedance-2-5",
                    "mode": mode,
                    "parameters": parameters,
                }
                self.assertNotIn("missing-content", codes(validate_manifest(manifest)))

    def test_rejects_request_without_prompt_or_media(self):
        manifest = {
            "model_id": "model_bytedance-seedance-2-5",
            "mode": "text",
            "parameters": {},
        }
        self.assertIn("missing-content", codes(validate_manifest(manifest)))

    def test_empty_prompt_does_not_count_as_content(self):
        manifest = {
            "model_id": "model_bytedance-seedance-2-5",
            "mode": "text",
            "parameters": {"prompt": "   "},
        }
        self.assertIn("missing-content", codes(validate_manifest(manifest)))

    def test_rejects_invalid_duration_values(self):
        for duration in (-2, 0, 3, 31, 4.5, True):
            with self.subTest(duration=duration):
                manifest = {
                    "model_id": "model_bytedance-seedance-2-5",
                    "mode": "text",
                    "parameters": {"prompt": "Test.", "duration": duration},
                }
                self.assertIn("invalid-duration", codes(validate_manifest(manifest)))

    def test_accepts_duration_boundaries_and_auto(self):
        for duration in (-1, 4, 30):
            with self.subTest(duration=duration):
                manifest = {
                    "model_id": "model_bytedance-seedance-2-5",
                    "mode": "text",
                    "parameters": {"prompt": "Test.", "duration": duration},
                }
                self.assertNotIn("invalid-duration", codes(validate_manifest(manifest)))

    def test_rejects_1080p_resolution(self):
        manifest = {
            "model_id": "model_bytedance-seedance-2-5",
            "mode": "text",
            "parameters": {"prompt": "Test.", "resolution": "1080p"},
        }
        self.assertIn("invalid-resolution", codes(validate_manifest(manifest)))

    def test_rejects_invalid_aspect_ratio(self):
        manifest = {
            "model_id": "model_bytedance-seedance-2-5",
            "mode": "text",
            "parameters": {"prompt": "Test.", "aspectRatio": "2:3"},
        }
        self.assertIn("invalid-aspect-ratio", codes(validate_manifest(manifest)))

    def test_accepts_every_supported_aspect_ratio(self):
        for aspect_ratio in ("21:9", "16:9", "4:3", "1:1", "3:4", "9:16", "adaptive"):
            with self.subTest(aspect_ratio=aspect_ratio):
                manifest = {
                    "model_id": "model_bytedance-seedance-2-5",
                    "mode": "text",
                    "parameters": {"prompt": "Test.", "aspectRatio": aspect_ratio},
                }
                self.assertNotIn("invalid-aspect-ratio", codes(validate_manifest(manifest)))

    def test_rejects_non_boolean_generate_audio(self):
        manifest = {
            "model_id": "model_bytedance-seedance-2-5",
            "mode": "text",
            "parameters": {"prompt": "Test.", "generateAudio": 1},
        }
        self.assertIn("invalid-generate-audio", codes(validate_manifest(manifest)))

    def test_rejects_invalid_output_format(self):
        manifest = {
            "model_id": "model_bytedance-seedance-2-5",
            "mode": "text",
            "parameters": {"prompt": "Test.", "outputFormat": "webm"},
        }
        self.assertIn("invalid-output-format", codes(validate_manifest(manifest)))

    def test_rejects_invalid_frame_asset_ids(self):
        for field in ("image", "lastFrameImage"):
            with self.subTest(field=field):
                manifest = {
                    "model_id": "model_bytedance-seedance-2-5",
                    "mode": "first_last_frame",
                    "parameters": {
                        "image": "asset_first",
                        "lastFrameImage": "asset_last",
                        field: "https://example.com/frame.png",
                    },
                }
                self.assertIn("invalid-asset-id", codes(validate_manifest(manifest)))

    def test_accepts_scenario_asset_id_characters(self):
        manifest = {
            "model_id": "model_bytedance-seedance-2-5",
            "mode": "first_frame",
            "parameters": {"image": "asset_A-9_example"},
        }
        self.assertNotIn("invalid-asset-id", codes(validate_manifest(manifest)))

    def test_reference_images_must_be_an_array(self):
        manifest = {
            "model_id": "model_bytedance-seedance-2-5",
            "mode": "reference",
            "parameters": {"referenceImages": "asset_one"},
        }
        self.assertIn("invalid-reference-array", codes(validate_manifest(manifest)))

    def test_reference_videos_must_be_an_array(self):
        manifest = {
            "model_id": "model_bytedance-seedance-2-5",
            "mode": "reference",
            "parameters": {"referenceVideos": "asset_one"},
        }
        self.assertIn("invalid-reference-array", codes(validate_manifest(manifest)))

    def test_reference_audio_must_be_an_array(self):
        manifest = {
            "model_id": "model_bytedance-seedance-2-5",
            "mode": "reference",
            "parameters": {"referenceAudio": "asset_one"},
        }
        self.assertIn("invalid-reference-array", codes(validate_manifest(manifest)))

    def test_rejects_31_reference_images(self):
        manifest = {
            "model_id": "model_bytedance-seedance-2-5",
            "mode": "reference",
            "parameters": {"referenceImages": [f"asset_{index}" for index in range(31)]},
        }
        self.assertIn("too-many-reference-images", codes(validate_manifest(manifest)))

    def test_rejects_11_reference_videos(self):
        manifest = {
            "model_id": "model_bytedance-seedance-2-5",
            "mode": "reference",
            "parameters": {"referenceVideos": [f"asset_{index}" for index in range(11)]},
        }
        self.assertIn("too-many-reference-videos", codes(validate_manifest(manifest)))

    def test_rejects_11_reference_audio_files(self):
        manifest = {
            "model_id": "model_bytedance-seedance-2-5",
            "mode": "reference",
            "parameters": {"referenceAudio": [f"asset_{index}" for index in range(11)]},
        }
        self.assertIn("too-many-reference-audio", codes(validate_manifest(manifest)))

    def test_rejects_invalid_asset_ids_in_reference_arrays(self):
        for field in ("referenceImages", "referenceVideos", "referenceAudio"):
            with self.subTest(field=field):
                manifest = {
                    "model_id": "model_bytedance-seedance-2-5",
                    "mode": "reference",
                    "parameters": {field: ["local-file.png"]},
                }
                self.assertIn("invalid-asset-id", codes(validate_manifest(manifest)))

    def test_edit_requires_a_reference_video(self):
        manifest = {
            "model_id": "model_bytedance-seedance-2-5",
            "mode": "edit",
            "parameters": {"prompt": "Replace the lamp.", "duration": -1},
        }
        self.assertIn("edit-requires-video", codes(validate_manifest(manifest)))

    def test_edit_requires_a_nonempty_prompt(self):
        for prompt in (None, "", "   "):
            with self.subTest(prompt=prompt):
                parameters = {
                    "referenceVideos": ["asset_source"],
                    "duration": -1,
                }
                if prompt is not None:
                    parameters["prompt"] = prompt
                manifest = {
                    "model_id": "model_bytedance-seedance-2-5",
                    "mode": "edit",
                    "parameters": parameters,
                }
                self.assertIn("edit-requires-prompt", codes(validate_manifest(manifest)))

    def test_text_mode_requires_a_prompt_even_when_media_is_supplied(self):
        manifest = {
            "model_id": "model_bytedance-seedance-2-5",
            "mode": "text",
            "parameters": {"image": "asset_first"},
        }
        self.assertIn("text-requires-prompt", codes(validate_manifest(manifest)))

    def test_text_mode_rejects_source_media(self):
        media_fields = {
            "image": "asset_first",
            "lastFrameImage": "asset_last",
            "referenceImages": ["asset_image"],
            "referenceVideos": ["asset_video"],
            "referenceAudio": ["asset_audio"],
        }
        for field, value in media_fields.items():
            with self.subTest(field=field):
                manifest = {
                    "model_id": "model_bytedance-seedance-2-5",
                    "mode": "text",
                    "parameters": {"prompt": "Create a shot.", field: value},
                }
                self.assertIn("text-forbids-media", codes(validate_manifest(manifest)))

    def test_first_frame_mode_requires_image(self):
        manifest = {
            "model_id": "model_bytedance-seedance-2-5",
            "mode": "first_frame",
            "parameters": {"prompt": "Animate the frame."},
        }
        self.assertIn("first-frame-requires-image", codes(validate_manifest(manifest)))

    def test_first_frame_mode_rejects_last_frame_image(self):
        manifest = {
            "model_id": "model_bytedance-seedance-2-5",
            "mode": "first_frame",
            "parameters": {
                "image": "asset_first",
                "lastFrameImage": "asset_last",
            },
        }
        self.assertIn("first-frame-forbids-last", codes(validate_manifest(manifest)))

    def test_first_last_frame_mode_requires_image(self):
        manifest = {
            "model_id": "model_bytedance-seedance-2-5",
            "mode": "first_last_frame",
            "parameters": {"lastFrameImage": "asset_last"},
        }
        self.assertIn("first-last-requires-image", codes(validate_manifest(manifest)))

    def test_first_last_frame_mode_requires_last_frame_image(self):
        manifest = {
            "model_id": "model_bytedance-seedance-2-5",
            "mode": "first_last_frame",
            "parameters": {"image": "asset_first"},
        }
        self.assertIn("first-last-requires-last", codes(validate_manifest(manifest)))

    def test_reference_mode_requires_nonempty_reference_array(self):
        manifest = {
            "model_id": "model_bytedance-seedance-2-5",
            "mode": "reference",
            "parameters": {
                "prompt": "Create a shot.",
                "referenceImages": [],
                "referenceVideos": [],
                "referenceAudio": [],
            },
        }
        self.assertIn("reference-requires-media", codes(validate_manifest(manifest)))

    def test_reference_mode_rejects_frame_inputs(self):
        for field in ("image", "lastFrameImage"):
            with self.subTest(field=field):
                manifest = {
                    "model_id": "model_bytedance-seedance-2-5",
                    "mode": "reference",
                    "parameters": {
                        "referenceImages": ["asset_reference"],
                        field: "asset_frame",
                    },
                }
                self.assertIn("reference-forbids-frame-inputs", codes(validate_manifest(manifest)))

    def test_edit_mode_rejects_frame_inputs(self):
        for field in ("image", "lastFrameImage"):
            with self.subTest(field=field):
                manifest = {
                    "model_id": "model_bytedance-seedance-2-5",
                    "mode": "edit",
                    "parameters": {
                        "referenceVideos": ["asset_source"],
                        "duration": -1,
                        field: "asset_frame",
                    },
                }
                self.assertIn("edit-forbids-frame-inputs", codes(validate_manifest(manifest)))

    def test_extend_mode_requires_nonempty_reference_videos(self):
        manifest = {
            "model_id": "model_bytedance-seedance-2-5",
            "mode": "extend",
            "parameters": {"prompt": "Continue the shot.", "referenceVideos": []},
        }
        self.assertIn("extend-requires-video", codes(validate_manifest(manifest)))

    def test_extend_requires_a_nonempty_prompt(self):
        for prompt in (None, "", "   "):
            with self.subTest(prompt=prompt):
                parameters = {"referenceVideos": ["asset_source"]}
                if prompt is not None:
                    parameters["prompt"] = prompt
                manifest = {
                    "model_id": "model_bytedance-seedance-2-5",
                    "mode": "extend",
                    "parameters": parameters,
                }
                self.assertIn(
                    "extend-requires-prompt", codes(validate_manifest(manifest))
                )

    def test_extend_mode_rejects_frame_inputs(self):
        for field in ("image", "lastFrameImage"):
            with self.subTest(field=field):
                manifest = {
                    "model_id": "model_bytedance-seedance-2-5",
                    "mode": "extend",
                    "parameters": {
                        "referenceVideos": ["asset_source"],
                        field: "asset_frame",
                    },
                }
                self.assertIn("extend-forbids-frame-inputs", codes(validate_manifest(manifest)))

    def test_reference_audio_remains_compatible_with_media_modes(self):
        parameters_by_mode = {
            "first_frame": {
                "image": "asset_first",
                "referenceAudio": ["asset_audio"],
            },
            "first_last_frame": {
                "image": "asset_first",
                "lastFrameImage": "asset_last",
                "referenceAudio": ["asset_audio"],
            },
            "reference": {"referenceAudio": ["asset_audio"]},
            "edit": {
                "prompt": "Edit one bounded element.",
                "referenceVideos": ["asset_source"],
                "referenceAudio": ["asset_audio"],
                "duration": -1,
            },
            "extend": {
                "prompt": "Continue after the source boundary.",
                "referenceVideos": ["asset_source"],
                "referenceAudio": ["asset_audio"],
            },
        }
        for mode, parameters in parameters_by_mode.items():
            with self.subTest(mode=mode):
                manifest = {
                    "model_id": "model_bytedance-seedance-2-5",
                    "mode": mode,
                    "parameters": parameters,
                }
                errors = [
                    item for item in validate_manifest(manifest) if item.level == "error"
                ]
                self.assertEqual(errors, [])

    def test_inherited_geometry_modes_warn_for_aspect_ratio(self):
        parameters_by_mode = {
            "first_frame": {"image": "asset_first", "aspectRatio": "9:16"},
            "first_last_frame": {
                "image": "asset_first",
                "lastFrameImage": "asset_last",
                "aspectRatio": "9:16",
            },
            "edit": {
                "prompt": "Edit one bounded element.",
                "referenceVideos": ["asset_source"],
                "duration": -1,
                "aspectRatio": "9:16",
            },
            "extend": {
                "prompt": "Continue after the source boundary.",
                "referenceVideos": ["asset_source"],
                "aspectRatio": "9:16",
            },
        }
        for mode, parameters in parameters_by_mode.items():
            with self.subTest(mode=mode):
                manifest = {
                    "model_id": "model_bytedance-seedance-2-5",
                    "mode": mode,
                    "parameters": parameters,
                }
                self.assertIn("ignored-aspect-ratio", codes(validate_manifest(manifest)))

    def test_text_mode_does_not_warn_for_aspect_ratio(self):
        manifest = {
            "model_id": "model_bytedance-seedance-2-5",
            "mode": "text",
            "parameters": {"prompt": "Test.", "aspectRatio": "9:16"},
        }
        self.assertNotIn("ignored-aspect-ratio", codes(validate_manifest(manifest)))

    def test_first_and_last_frame_tags_resolve_to_frame_assets(self):
        manifest = {
            "model_id": "model_bytedance-seedance-2-5",
            "mode": "first_last_frame",
            "parameters": {
                "prompt": "Move from @image1 to @image2.",
                "image": "asset_first",
                "lastFrameImage": "asset_last",
            },
        }
        self.assertNotIn("unbound-reference-tag", codes(validate_manifest(manifest)))

    def test_video_and_audio_tags_cannot_exceed_supplied_assets(self):
        manifest = {
            "model_id": "model_bytedance-seedance-2-5",
            "mode": "reference",
            "parameters": {
                "prompt": "Use @video2 with @audio2.",
                "referenceVideos": ["asset_video"],
                "referenceAudio": ["asset_audio"],
            },
        }
        unbound = [item for item in validate_manifest(manifest) if item.code == "unbound-reference-tag"]
        self.assertEqual(len(unbound), 2)

    def test_zero_reference_tag_index_is_malformed(self):
        manifest = {
            "model_id": "model_bytedance-seedance-2-5",
            "mode": "reference",
            "parameters": {
                "prompt": "Use @image0.",
                "referenceImages": ["asset_image"],
            },
        }
        self.assertIn("malformed-reference-tag", codes(validate_manifest(manifest)))

    def test_rejects_malformed_reference_tags(self):
        for tag in ["@image", "@image01", "@image-1", "@image1suffix"]:
            with self.subTest(tag=tag):
                manifest = {
                    "model_id": "model_bytedance-seedance-2-5",
                    "mode": "reference",
                    "parameters": {
                        "prompt": f"Use {tag}.",
                        "referenceImages": ["asset_image"],
                    },
                }
                self.assertIn(
                    "malformed-reference-tag", codes(validate_manifest(manifest))
                )

    def test_rejects_seed_parameter(self):
        manifest = {
            "model_id": "model_bytedance-seedance-2-5",
            "mode": "text",
            "parameters": {"prompt": "Test.", "seed": 7},
        }
        self.assertIn("unsupported-parameter", codes(validate_manifest(manifest)))

    def test_rejects_reference_3d_parameter(self):
        manifest = {
            "model_id": "model_bytedance-seedance-2-5",
            "mode": "reference",
            "parameters": {"prompt": "Test.", "reference3D": ["asset_mesh"]},
        }
        self.assertIn("unsupported-parameter", codes(validate_manifest(manifest)))

    def test_rejects_known_invented_parameter_names(self):
        for field in [
            "mask",
            "region",
            "camera",
            "mask_video",
            "negative_prompt",
            "duration_seconds",
            "aspect_ratio",
        ]:
            with self.subTest(field=field):
                manifest = {
                    "model_id": "model_bytedance-seedance-2-5",
                    "mode": "text",
                    "parameters": {"prompt": "Test.", field: "invented"},
                }
                self.assertIn(
                    "unsupported-parameter", codes(validate_manifest(manifest))
                )

    def test_unknown_parameter_is_only_a_warning(self):
        manifest = {
            "model_id": "model_bytedance-seedance-2-5",
            "mode": "text",
            "parameters": {"prompt": "Test.", "futureOption": "value"},
        }
        diagnostics = validate_manifest(manifest)
        unknown = [item for item in diagnostics if item.code == "unknown-parameter"]
        self.assertEqual([item.level for item in unknown], ["warning"])
        self.assertFalse([item for item in diagnostics if item.level == "error"])

    def test_known_parameters_do_not_emit_unknown_warnings(self):
        manifest = self.load_fixture("valid_reference.json")
        self.assertNotIn("unknown-parameter", codes(validate_manifest(manifest)))

    def test_diagnostics_are_deterministic(self):
        manifest = {
            "model_id": "model_other",
            "mode": "edit",
            "parameters": {
                "prompt": "Use @video2.",
                "referenceVideos": ["asset_one"],
                "duration": 12,
                "aspectRatio": "9:16",
                "zFuture": True,
                "aFuture": True,
            },
        }
        diagnostics = validate_manifest(manifest)
        self.assertEqual(
            [(item.level, item.code) for item in diagnostics],
            [
                ("error", "invalid-model"),
                ("error", "edit-duration-auto"),
                ("warning", "ignored-aspect-ratio"),
                ("error", "unbound-reference-tag"),
                ("warning", "unknown-parameter"),
                ("warning", "unknown-parameter"),
            ],
        )
        self.assertIn("aFuture", diagnostics[-2].message)
        self.assertIn("zFuture", diagnostics[-1].message)

    def test_cli_returns_zero_for_valid_manifest(self):
        result = subprocess.run(
            [
                sys.executable,
                str(ROOT / "scripts" / "validate_request.py"),
                str(ROOT / "tests" / "fixtures" / "valid_reference.json"),
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(result.returncode, 0)

    def test_cli_returns_zero_for_warnings_only(self):
        result = subprocess.run(
            [sys.executable, str(ROOT / "scripts" / "validate_request.py"), "/dev/stdin"],
            input=json.dumps({
                "model_id": "model_bytedance-seedance-2-5",
                "mode": "text",
                "parameters": {"prompt": "Test.", "futureOption": True},
            }),
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(result.returncode, 0)
        self.assertIn("WARNING [unknown-parameter]", result.stdout)

    def test_cli_returns_two_for_missing_file(self):
        result = subprocess.run(
            [sys.executable, str(ROOT / "scripts" / "validate_request.py"), "/no/such/manifest.json"],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(result.returncode, 2)

    def test_cli_returns_two_for_invalid_json(self):
        result = subprocess.run(
            [sys.executable, str(ROOT / "scripts" / "validate_request.py"), "/dev/stdin"],
            input="{not json}",
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(result.returncode, 2)

    def test_cli_rejects_duplicate_json_keys(self):
        result = subprocess.run(
            [sys.executable, str(ROOT / "scripts" / "validate_request.py"), "/dev/stdin"],
            input='{"model_id":"model_bytedance-seedance-2-5","mode":"text","parameters":{"prompt":"Test.","duration":4,"duration":5}}',
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(result.returncode, 2)
        self.assertIn("ERROR [invalid-json]", result.stderr)

    def test_cli_rejects_nonfinite_json_numbers(self):
        for value in ["NaN", "Infinity", "-Infinity", "1e400"]:
            with self.subTest(value=value):
                result = subprocess.run(
                    [
                        sys.executable,
                        str(ROOT / "scripts" / "validate_request.py"),
                        "/dev/stdin",
                    ],
                    input=f'{{"model_id":"model_bytedance-seedance-2-5","mode":"text","parameters":{{"prompt":"Test.","futureOption":{value}}}}}',
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertEqual(result.returncode, 2)
                self.assertIn("ERROR [invalid-json]", result.stderr)

    def test_unknown_parameter_name_cannot_forge_diagnostic_lines(self):
        result = subprocess.run(
            [sys.executable, str(ROOT / "scripts" / "validate_request.py"), "/dev/stdin"],
            input=json.dumps(
                {
                    "model_id": "model_bytedance-seedance-2-5",
                    "mode": "text",
                    "parameters": {"prompt": "Test.", "line\nERROR [forged]": True},
                }
            ),
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(result.returncode, 0)
        self.assertEqual(len(result.stdout.splitlines()), 1)
        self.assertIn(r"\n", result.stdout)
        self.assertNotIn("\nERROR [forged]", result.stdout)

    def test_cli_returns_two_for_non_object_json(self):
        result = subprocess.run(
            [sys.executable, str(ROOT / "scripts" / "validate_request.py"), "/dev/stdin"],
            input="[]",
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(result.returncode, 2)

    def test_cli_prints_one_diagnostic_per_line(self):
        result = subprocess.run(
            [sys.executable, str(ROOT / "scripts" / "validate_request.py"), "/dev/stdin"],
            input=json.dumps({
                "model_id": "model_bytedance-seedance-2-5",
                "mode": "edit",
                "parameters": {
                    "prompt": "Replace the lamp.",
                    "referenceVideos": ["asset_source"],
                    "duration": 12,
                    "aspectRatio": "9:16",
                },
            }),
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(
            result.stdout.splitlines(),
            [
                "ERROR [edit-duration-auto] Edit mode requires duration -1 (Auto).",
                "WARNING [ignored-aspect-ratio] Edit mode inherits source geometry and ignores aspectRatio.",
            ],
        )

    def test_cli_rejects_container_valued_enums_without_traceback(self):
        cases = {
            "model_id": ([], "invalid-model"),
            "mode": ({}, "invalid-mode"),
            "resolution": ([], "invalid-resolution"),
            "aspectRatio": ({}, "invalid-aspect-ratio"),
            "outputFormat": (["mp4"], "invalid-output-format"),
        }
        for field, (value, expected_code) in cases.items():
            with self.subTest(field=field):
                manifest = {
                    "model_id": "model_bytedance-seedance-2-5",
                    "mode": "text",
                    "parameters": {"prompt": "Test."},
                }
                if field in ("model_id", "mode"):
                    manifest[field] = value
                else:
                    manifest["parameters"][field] = value
                result = subprocess.run(
                    [
                        sys.executable,
                        str(ROOT / "scripts" / "validate_request.py"),
                        "/dev/stdin",
                    ],
                    input=json.dumps(manifest),
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertEqual(result.returncode, 1)
                self.assertIn(expected_code, result.stdout)
                self.assertNotIn("Traceback", result.stderr)

    def test_cli_rejects_huge_numeric_reference_tag_without_traceback(self):
        manifest = {
            "model_id": "model_bytedance-seedance-2-5",
            "mode": "reference",
            "parameters": {
                "prompt": "Use @image" + ("9" * 10000) + ".",
                "referenceImages": ["asset_image"],
            },
        }
        result = subprocess.run(
            [sys.executable, str(ROOT / "scripts" / "validate_request.py"), "/dev/stdin"],
            input=json.dumps(manifest),
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(result.returncode, 1)
        self.assertIn("unbound-reference-tag", result.stdout)
        self.assertNotIn("Traceback", result.stderr)


if __name__ == "__main__":
    unittest.main()
