# SPDX-FileCopyrightText: 2026 Blender Master contributors
# SPDX-License-Identifier: GPL-3.0-or-later
"""The local model catalog, shaped like the Scenario `GET /models/{id}` records.

Capabilities decide which addon lanes list a model (core/api/catalog.py), and
the `sc:texture` tag adds a model to the Materials lane.
"""

import copy

OWNER = "proj_local000000000000000000"
AUTHOR = "apiu_local000000000000000000"
CREATED = "2026-12-01T00:00:00.000Z"

_COMPLIANCE = {
    "modelProvider": "Blender Master",
    "maintainer": "Blender Master",
    "licenseTerms": "GPL-3.0-or-later",
    "dataProcessingComment": "local",
}


def _prompt(description, max_length=2048, required=True):
    entry = {
        "description": description,
        "label": "Prompt",
        "maxLength": max_length,
        "name": "prompt",
        "costImpact": False,
        "prompt": True,
        "type": "string",
        "promptSpark": True,
    }
    if required:
        entry["required"] = {"always": True}
    return entry


def _number(name, label, description, default, minimum, maximum, step=1, group="Settings"):
    return {
        "description": description,
        "default": default,
        "group": group,
        "label": label,
        "max": maximum,
        "min": minimum,
        "name": name,
        "costImpact": False,
        "step": step,
        "type": "number",
    }


def _seed():
    return {
        "description": "Seed for reproducible results. Leave empty for a random seed.",
        "group": "Settings",
        "label": "Seed",
        "max": 2147483647,
        "min": 0,
        "name": "seed",
        "costImpact": False,
        "step": 1,
        "type": "number",
    }


def _choice(name, label, description, values, default, group="Settings"):
    return {
        "allowedValues": list(values),
        "description": description,
        "default": default,
        "group": group,
        "label": label,
        "name": name,
        "costImpact": False,
        "type": "string",
    }


def _resolution(presets):
    return {
        "widthInput": "width",
        "heightInput": "height",
        "label": "Dimensions",
        "presets": [{"width": w, "height": h, "label": label} for label, w, h in presets],
    }


_IMAGE_PRESETS = [
    ("1:1 (512x512)", 512, 512),
    ("1:1 (1024x1024)", 1024, 1024),
    ("4:3 (1024x768)", 1024, 768),
    ("3:4 (768x1024)", 768, 1024),
    ("16:9 (1024x576)", 1024, 576),
    ("9:16 (576x1024)", 576, 1024),
]


def _record(identifier, name, description, capabilities, tags, inputs, ui_config=None):
    return {
        "id": identifier,
        "userId": AUTHOR,
        "authorId": AUTHOR,
        "ownerId": OWNER,
        "createdAt": CREATED,
        "updatedAt": CREATED,
        "name": name,
        "shortDescription": description,
        "type": "custom",
        "privacy": "public",
        "capabilities": list(capabilities),
        "source": "other",
        "status": "trained",
        "trainingProgress": {},
        "parameters": {},
        "trainingImagesNumber": 0,
        "trainingImagePairs": [],
        "tags": ["sc:featured", "local", *tags],
        "collectionIds": [],
        "exampleAssetIds": [],
        "custom": True,
        "accessRestrictions": 0,
        "complianceMetadata": dict(_COMPLIANCE),
        "inputs": inputs,
        "uiConfig": ui_config or {},
    }


IMAGE = _record(
    "model_local-image",
    "Local Image",
    "Text to image and image to image on your own machine. Uses ComfyUI with any Stable "
    "Diffusion checkpoint when it is running, otherwise a built-in procedural generator. Free.",
    ("txt2img", "img2img"),
    ("Local", "Free"),
    [
        _prompt("Text description of the image to generate."),
        {
            "description": "Optional reference images. The first one is used as the starting image.",
            "kind": "image",
            "label": "Reference Images",
            "maxLength": 4,
            "name": "referenceImages",
            "costImpact": False,
            "parent": True,
            "type": "file_array",
        },
        _number(
            "strength",
            "Reference Strength",
            "How much to change the reference image. Only used with a reference.",
            0.6,
            0.05,
            1,
            0.01,
        ),
        _number("numOutputs", "Image Count", "Number of images to generate", 1, 1, 4),
        _number("width", "Width", "Output width in pixels.", 1024, 256, 2048, 16),
        _number("height", "Height", "Output height in pixels.", 1024, 256, 2048, 16),
        _seed(),
    ],
    {"resolutionComponent": _resolution(_IMAGE_PRESETS)},
)

_MAPS = ("basecolor", "normal", "roughness", "metalness", "height")

MATERIAL = _record(
    "model_local-pbr-material",
    "Local PBR Material",
    "A seamlessly tiling PBR material from a text prompt or a starting image: base color, "
    "normal, roughness, metalness and height maps, made on your own machine. Free.",
    ("txt2img", "img2img"),
    ("Material Generation", "PBR", "Texture", "sc:texture"),
    [
        _prompt(
            "Text description of the material to generate, for example weathered copper "
            "patina or mossy stone wall."
        ),
        {
            "description": "An optional starting texture to derive the maps from.",
            "group": "Reference Image",
            "kind": "image",
            "label": "Image",
            "name": "image",
            "costImpact": False,
            "parent": True,
            "type": "file",
        },
        _number(
            "imageStrength",
            "Image Strength",
            "How much to transform the input image. Only used when an image is provided.",
            0.6,
            0.01,
            1,
            0.01,
            group="Reference Image",
        ),
        _number("width", "Width", "Output width in pixels.", 1024, 256, 2048, 16),
        _number("height", "Height", "Output height in pixels.", 1024, 256, 2048, 16),
        {
            "allowedValues": list(_MAPS),
            "description": "Which PBR maps to make. Deselect all to only generate the texture.",
            "default": list(_MAPS),
            "group": "Settings",
            "label": "Maps",
            "maxLength": 5,
            "name": "maps",
            "costImpact": False,
            "type": "string_array",
        },
        _choice(
            "tilingMode",
            "Tiling Mode",
            "Which directions the material repeats seamlessly.",
            ("both", "horizontal", "vertical"),
            "both",
        ),
        _number("numOutputs", "Image Count", "Number of materials to generate.", 1, 1, 4),
        _seed(),
    ],
    {
        "selects": {
            "tilingMode": {"both": "Both", "horizontal": "Horizontal", "vertical": "Vertical"},
            "maps": {
                "basecolor": "Base Color",
                "normal": "Normal",
                "roughness": "Roughness",
                "metalness": "Metalness",
                "height": "Height",
            },
        },
        "resolutionComponent": _resolution(
            [("1:1 (512x512)", 512, 512), ("1:1 (1024x1024)", 1024, 1024)]
        ),
    },
)

MESH = _record(
    "model_local-3d",
    "Local 3D",
    "Image or text to a textured 3D mesh (GLB). Uses Hunyuan3D-2 in ComfyUI when it is "
    "installed, otherwise a built-in procedural mesh. Free.",
    ("img23d", "txt23d"),
    ("3D", "Local", "Free"),
    [
        _prompt("Describe the object. Used when no image is given.", required=False),
        {
            "description": "A picture of the object on a plain background.",
            "kind": "image",
            "label": "Image",
            "name": "image",
            "costImpact": False,
            "parent": True,
            "type": "file",
        },
        _number(
            "octreeResolution",
            "Mesh Detail",
            "Voxel resolution of the mesh. Higher is finer and slower.",
            256,
            64,
            512,
            32,
        ),
        _seed(),
    ],
)

VIDEO = _record(
    "model_local-video",
    "Local Video",
    "Text or image to video (MP4). Uses Wan 2.2 5B in ComfyUI when it is installed, "
    "otherwise a built-in procedural animation. Free.",
    ("txt2video", "img2video"),
    ("Video", "Local", "Free"),
    [
        _prompt("Describe the shot."),
        {
            "description": "Optional first frame.",
            "kind": "image",
            "label": "First Frame",
            "name": "image",
            "costImpact": False,
            "parent": True,
            "type": "file",
        },
        _number("duration", "Duration", "Length in seconds.", 3, 1, 5, 1),
        _choice(
            "aspectRatio",
            "Aspect Ratio",
            "Frame shape.",
            ("16:9", "9:16", "1:1"),
            "16:9",
        ),
        _seed(),
    ],
    {"selects": {"aspectRatio": {"16:9": "16:9", "9:16": "9:16", "1:1": "1:1"}}},
)

SCENE_VIDEO = _record(
    "model_local-scene-video",
    "Local Scene to Video",
    "Turns a Blender clip into a realistic shot that keeps its layout, camera and motion. "
    "Capture the scene with Depth pass on for the best result. Uses Wan 2.1 VACE in "
    "ComfyUI when it is installed, otherwise a built-in preview that tints the clip. Free.",
    ("video2video",),
    ("Video", "Render", "Local", "Free"),
    [
        _prompt("Describe the finished shot: people, place, light, lens and mood."),
        {
            "description": "The scene clip from Blender. A depth pass works best.",
            "kind": "video",
            "label": "Scene Clip",
            "name": "video",
            "costImpact": False,
            "parent": True,
            "required": {"always": True},
            "type": "file",
        },
        {
            "description": "Optional picture of the look or the character to keep.",
            "kind": "image",
            "label": "Reference Image",
            "name": "image",
            "costImpact": False,
            "type": "file",
        },
        _number(
            "controlStrength",
            "Follow the Clip",
            "How closely the shot follows the clip's shapes and motion.",
            1.0,
            0.0,
            2.0,
            0.05,
        ),
        _number("duration", "Duration", "Length in seconds, at 16 frames per second.", 5, 1, 5, 1),
        _choice(
            "resolution",
            "Resolution",
            "480p is quicker; 720p needs the 14B model and a large GPU.",
            ("480p", "720p"),
            "480p",
        ),
        _seed(),
    ],
)

MUSIC = _record(
    "model_local-music",
    "Local Music",
    "Text to music (WAV). Uses ACE-Step in ComfyUI when it is installed, otherwise a "
    "built-in procedural composer. Free.",
    ("txt2audio",),
    ("Music", "Audio", "Local", "Free"),
    [
        _prompt("Genre, mood and instruments, for example calm ambient piano."),
        {
            "description": "Optional lyrics. Leave empty for instrumental music.",
            "label": "Lyrics",
            "maxLength": 4000,
            "name": "lyrics",
            "costImpact": False,
            "type": "string",
        },
        _number("duration", "Duration", "Length in seconds.", 20, 5, 120, 1),
        _seed(),
    ],
)

MODELS = {record["id"]: record for record in (IMAGE, MATERIAL, MESH, VIDEO, SCENE_VIDEO, MUSIC)}


def models():
    return [copy.deepcopy(record) for record in MODELS.values()]


def model(identifier):
    record = MODELS.get(identifier)
    return copy.deepcopy(record) if record is not None else None
