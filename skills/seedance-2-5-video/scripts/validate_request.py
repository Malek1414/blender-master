#!/usr/bin/env python3
"""Validate a Scenario Seedance 2.5 request manifest."""

from __future__ import annotations

from dataclasses import dataclass
import json
import math
from pathlib import Path
import re
import sys
from typing import Any, Literal


MODEL_ID = "model_bytedance-seedance-2-5"
MODES = {"text", "first_frame", "first_last_frame", "reference", "edit", "extend"}
RESOLUTIONS = {"480p", "720p"}
ASPECT_RATIOS = {"21:9", "16:9", "4:3", "1:1", "3:4", "9:16", "adaptive"}
OUTPUT_FORMATS = {"mp4", "mov"}
KNOWN_PARAMETERS = {
    "prompt",
    "duration",
    "resolution",
    "aspectRatio",
    "generateAudio",
    "outputFormat",
    "image",
    "lastFrameImage",
    "referenceImages",
    "referenceVideos",
    "referenceAudio",
}
UNSUPPORTED_PARAMETERS = {
    "aspect_ratio",
    "camera",
    "duration_seconds",
    "mask",
    "mask_video",
    "negative_prompt",
    "reference3D",
    "region",
    "seed",
}
REFERENCE_FIELDS = {
    "referenceImages": (30, "too-many-reference-images", "referenceImages"),
    "referenceVideos": (10, "too-many-reference-videos", "referenceVideos"),
    "referenceAudio": (10, "too-many-reference-audio", "referenceAudio"),
}
INHERITED_GEOMETRY_MODES = {
    "first_frame": "First-frame",
    "first_last_frame": "First-and-last-frame",
    "edit": "Edit",
    "extend": "Extend",
}
SOURCE_MEDIA_FIELDS = {
    "image",
    "lastFrameImage",
    "referenceImages",
    "referenceVideos",
    "referenceAudio",
}
ASSET_ID = re.compile(r"asset_[A-Za-z0-9_-]+\Z")
REFERENCE_TAG_CANDIDATE = re.compile(r"@(image|video|audio)([A-Za-z0-9_-]*)")
POSITIVE_REFERENCE_INDEX = re.compile(r"[1-9]\d*\Z")


@dataclass(frozen=True)
class Diagnostic:
    level: Literal["error", "warning"]
    code: str
    message: str


def validate_manifest(manifest: dict[str, Any]) -> list[Diagnostic]:
    """Return deterministic diagnostics for a decoded request manifest."""
    diagnostics: list[Diagnostic] = []

    model_id = manifest.get("model_id")
    if not isinstance(model_id, str) or model_id != MODEL_ID:
        diagnostics.append(
            Diagnostic(
                "error",
                "invalid-model",
                f"model_id must equal {MODEL_ID}.",
            )
        )

    mode = manifest.get("mode")
    valid_mode = isinstance(mode, str) and mode in MODES
    if not valid_mode:
        diagnostics.append(
            Diagnostic(
                "error",
                "invalid-mode",
                "mode must be text, first_frame, first_last_frame, reference, edit, or extend.",
            )
        )

    parameters = manifest.get("parameters")
    if not isinstance(parameters, dict):
        diagnostics.append(
            Diagnostic("error", "invalid-parameters", "parameters must be an object.")
        )
        return diagnostics

    prompt = parameters.get("prompt")
    if "prompt" in parameters and not isinstance(prompt, str):
        diagnostics.append(
            Diagnostic("error", "invalid-prompt", "prompt must be a string.")
        )
    elif isinstance(prompt, str) and len(prompt) > 6000:
        diagnostics.append(
            Diagnostic(
                "error",
                "prompt-too-long",
                "prompt must not exceed 6000 characters.",
            )
        )

    media_values = (
        parameters.get("image"),
        parameters.get("lastFrameImage"),
        parameters.get("referenceImages"),
        parameters.get("referenceVideos"),
        parameters.get("referenceAudio"),
    )
    has_prompt = isinstance(prompt, str) and bool(prompt.strip())
    has_media = any(bool(value) for value in media_values)
    if not has_prompt and not has_media:
        diagnostics.append(
            Diagnostic(
                "error",
                "missing-content",
                "Request requires a prompt or at least one supported media input.",
            )
        )

    if "duration" in parameters:
        duration = parameters["duration"]
        valid_duration = (
            isinstance(duration, int)
            and not isinstance(duration, bool)
            and (duration == -1 or 4 <= duration <= 30)
        )
        if not valid_duration:
            diagnostics.append(
                Diagnostic(
                    "error",
                    "invalid-duration",
                    "duration must be -1 (Auto) or an integer from 4 through 30.",
                )
            )

    if "resolution" in parameters:
        resolution = parameters["resolution"]
        if not isinstance(resolution, str) or resolution not in RESOLUTIONS:
            diagnostics.append(
                Diagnostic(
                    "error",
                    "invalid-resolution",
                    "resolution must be 480p or 720p.",
                )
            )

    if "aspectRatio" in parameters:
        aspect_ratio = parameters["aspectRatio"]
        if not isinstance(aspect_ratio, str) or aspect_ratio not in ASPECT_RATIOS:
            diagnostics.append(
                Diagnostic(
                    "error",
                    "invalid-aspect-ratio",
                    "aspectRatio must be 21:9, 16:9, 4:3, 1:1, 3:4, 9:16, or adaptive.",
                )
            )

    if "generateAudio" in parameters and not isinstance(parameters["generateAudio"], bool):
        diagnostics.append(
            Diagnostic(
                "error",
                "invalid-generate-audio",
                "generateAudio must be a boolean.",
            )
        )

    if "outputFormat" in parameters:
        output_format = parameters["outputFormat"]
        if not isinstance(output_format, str) or output_format not in OUTPUT_FORMATS:
            diagnostics.append(
                Diagnostic(
                    "error",
                    "invalid-output-format",
                    "outputFormat must be mp4 or mov.",
                )
            )

    for field in ("image", "lastFrameImage"):
        if field in parameters and not _is_asset_id(parameters[field]):
            diagnostics.append(
                Diagnostic(
                    "error",
                    "invalid-asset-id",
                    f"{field} must be a Scenario asset ID beginning with asset_.",
                )
            )

    reference_counts = {"image": 0, "video": 0, "audio": 0}
    tag_type_by_field = {
        "referenceImages": "image",
        "referenceVideos": "video",
        "referenceAudio": "audio",
    }
    for field, (limit, limit_code, label) in REFERENCE_FIELDS.items():
        if field not in parameters:
            continue
        references = parameters[field]
        if not isinstance(references, list):
            diagnostics.append(
                Diagnostic(
                    "error",
                    "invalid-reference-array",
                    f"{field} must be an array of Scenario asset IDs.",
                )
            )
            continue
        reference_counts[tag_type_by_field[field]] = len(references)
        if len(references) > limit:
            diagnostics.append(
                Diagnostic(
                    "error",
                    limit_code,
                    f"{label} accepts at most {limit} assets.",
                )
            )
        for index, asset_id in enumerate(references, start=1):
            if not _is_asset_id(asset_id):
                diagnostics.append(
                    Diagnostic(
                        "error",
                        "invalid-asset-id",
                        f"{field}[{index}] must be a Scenario asset ID beginning with asset_.",
                    )
                )

    if mode == "edit" and parameters.get("duration") != -1:
        diagnostics.append(
            Diagnostic(
                "error",
                "edit-duration-auto",
                "Edit mode requires duration -1 (Auto).",
            )
        )

    if mode == "edit" and not has_prompt:
        diagnostics.append(
            Diagnostic(
                "error",
                "edit-requires-prompt",
                "Edit mode requires a nonempty bounded edit prompt.",
            )
        )

    if mode == "extend" and not has_prompt:
        diagnostics.append(
            Diagnostic(
                "error",
                "extend-requires-prompt",
                "Extend mode requires a nonempty boundary prompt.",
            )
        )

    if parameters.get("image") is not None and (
        parameters.get("referenceImages") is not None
        or parameters.get("referenceVideos") is not None
    ):
        diagnostics.append(
            Diagnostic(
                "error",
                "mutually-exclusive-inputs",
                "image cannot be combined with referenceImages or referenceVideos.",
            )
        )

    if parameters.get("lastFrameImage") is not None and parameters.get("image") is None:
        diagnostics.append(
            Diagnostic(
                "error",
                "last-frame-needs-first",
                "lastFrameImage requires image.",
            )
        )

    if mode == "edit" and not (
        _has_nonempty_reference_array(parameters, "referenceVideos")
    ):
        diagnostics.append(
            Diagnostic(
                "error",
                "edit-requires-video",
                "Edit mode requires at least one referenceVideos asset.",
            )
        )

    if mode == "text":
        if not has_prompt:
            diagnostics.append(
                Diagnostic(
                    "error",
                    "text-requires-prompt",
                    "Text mode requires a nonempty prompt.",
                )
            )
        if SOURCE_MEDIA_FIELDS.intersection(parameters):
            diagnostics.append(
                Diagnostic(
                    "error",
                    "text-forbids-media",
                    "Text mode does not accept source media inputs.",
                )
            )

    if mode == "first_frame":
        if not _is_asset_id(parameters.get("image")):
            diagnostics.append(
                Diagnostic(
                    "error",
                    "first-frame-requires-image",
                    "First-frame mode requires image.",
                )
            )
        if "lastFrameImage" in parameters:
            diagnostics.append(
                Diagnostic(
                    "error",
                    "first-frame-forbids-last",
                    "First-frame mode does not accept lastFrameImage.",
                )
            )

    if mode == "first_last_frame":
        if not _is_asset_id(parameters.get("image")):
            diagnostics.append(
                Diagnostic(
                    "error",
                    "first-last-requires-image",
                    "First-and-last-frame mode requires image.",
                )
            )
        if not _is_asset_id(parameters.get("lastFrameImage")):
            diagnostics.append(
                Diagnostic(
                    "error",
                    "first-last-requires-last",
                    "First-and-last-frame mode requires lastFrameImage.",
                )
            )

    if mode == "reference":
        if not any(
            _has_nonempty_reference_array(parameters, field)
            for field in REFERENCE_FIELDS
        ):
            diagnostics.append(
                Diagnostic(
                    "error",
                    "reference-requires-media",
                    "Reference mode requires at least one nonempty reference media array.",
                )
            )
        if {"image", "lastFrameImage"}.intersection(parameters):
            diagnostics.append(
                Diagnostic(
                    "error",
                    "reference-forbids-frame-inputs",
                    "Reference mode does not accept image or lastFrameImage.",
                )
            )

    if mode == "edit" and {"image", "lastFrameImage"}.intersection(parameters):
        diagnostics.append(
            Diagnostic(
                "error",
                "edit-forbids-frame-inputs",
                "Edit mode does not accept image or lastFrameImage.",
            )
        )

    if mode == "extend":
        if not _has_nonempty_reference_array(parameters, "referenceVideos"):
            diagnostics.append(
                Diagnostic(
                    "error",
                    "extend-requires-video",
                    "Extend mode requires at least one referenceVideos asset.",
                )
            )
        if {"image", "lastFrameImage"}.intersection(parameters):
            diagnostics.append(
                Diagnostic(
                    "error",
                    "extend-forbids-frame-inputs",
                    "Extend mode does not accept image or lastFrameImage.",
                )
            )

    if valid_mode and mode in INHERITED_GEOMETRY_MODES and "aspectRatio" in parameters:
        mode_label = INHERITED_GEOMETRY_MODES[mode]
        diagnostics.append(
            Diagnostic(
                "warning",
                "ignored-aspect-ratio",
                f"{mode_label} mode inherits source geometry and ignores aspectRatio.",
            )
        )

    if isinstance(prompt, str):
        if valid_mode and mode in {"first_frame", "first_last_frame"}:
            reference_counts["image"] = 1 if parameters.get("image") else 0
            if parameters.get("image") and parameters.get("lastFrameImage"):
                reference_counts["image"] = 2
        for tag_type, raw_index in REFERENCE_TAG_CANDIDATE.findall(prompt):
            if POSITIVE_REFERENCE_INDEX.fullmatch(raw_index) is None:
                display_suffix = (
                    raw_index if len(raw_index) <= 32 else raw_index[:29] + "..."
                )
                diagnostics.append(
                    Diagnostic(
                        "error",
                        "malformed-reference-tag",
                        f"@{tag_type}{display_suffix} must use a positive integer index without leading zeroes or suffixes.",
                    )
                )
                continue
            if _reference_tag_is_unbound(raw_index, reference_counts[tag_type]):
                display_index = raw_index if len(raw_index) <= 32 else raw_index[:29] + "..."
                diagnostics.append(
                    Diagnostic(
                        "error",
                        "unbound-reference-tag",
                        f"@{tag_type}{display_index} does not resolve to a supplied asset.",
                    )
                )

    for field in sorted(UNSUPPORTED_PARAMETERS.intersection(parameters)):
        diagnostics.append(
            Diagnostic(
                "error",
                "unsupported-parameter",
                f"{field} is not supported by this Scenario model contract.",
            )
        )

    recognized_parameters = KNOWN_PARAMETERS | UNSUPPORTED_PARAMETERS
    for field in sorted(set(parameters) - recognized_parameters):
        diagnostics.append(
            Diagnostic(
                "warning",
                "unknown-parameter",
                f"{json.dumps(field, ensure_ascii=True)} is not in this dated validator contract; check the live Scenario schema.",
            )
        )

    return diagnostics


def _is_asset_id(value: Any) -> bool:
    return isinstance(value, str) and ASSET_ID.fullmatch(value) is not None


def _has_nonempty_reference_array(parameters: dict[str, Any], field: str) -> bool:
    value = parameters.get(field)
    return isinstance(value, list) and bool(value)


def _reference_tag_is_unbound(raw_index: str, supplied_count: int) -> bool:
    supplied = str(supplied_count)
    if len(raw_index) != len(supplied):
        return len(raw_index) > len(supplied)
    return raw_index > supplied


def _strict_object_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON object member")
        result[key] = value
    return result


def _reject_nonstandard_constant(_: str) -> Any:
    raise ValueError("non-standard JSON number")


def _strict_float(raw_value: str) -> float:
    value = float(raw_value)
    if not math.isfinite(value):
        raise ValueError("non-finite JSON number")
    return value


def _main(argv: list[str]) -> int:
    if len(argv) != 2:
        print("ERROR [usage] Usage: validate_request.py MANIFEST.json", file=sys.stderr)
        return 2

    path = Path(argv[1])
    try:
        raw_manifest = path.read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        print(f"ERROR [file-error] Could not read manifest file: {path}.", file=sys.stderr)
        return 2

    try:
        manifest = json.loads(
            raw_manifest,
            object_pairs_hook=_strict_object_pairs,
            parse_constant=_reject_nonstandard_constant,
            parse_float=_strict_float,
        )
    except (json.JSONDecodeError, ValueError):
        print("ERROR [invalid-json] Manifest is not valid JSON.", file=sys.stderr)
        return 2

    if not isinstance(manifest, dict):
        print("ERROR [top-level-type] Manifest must be a JSON object.", file=sys.stderr)
        return 2

    diagnostics = validate_manifest(manifest)
    for item in diagnostics:
        print(f"{item.level.upper()} [{item.code}] {item.message}")
    return 1 if any(item.level == "error" for item in diagnostics) else 0


if __name__ == "__main__":
    raise SystemExit(_main(sys.argv))
