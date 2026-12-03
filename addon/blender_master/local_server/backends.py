# SPDX-FileCopyrightText: 2026 Blender Master contributors
# SPDX-License-Identifier: GPL-3.0-or-later
"""Generation backends: a built-in procedural one and a local ComfyUI client.

A backend's ``run(model_id, params, context)`` returns a list of ``Output``.
``context`` gives referenced input files, progress reporting and cancellation.
"""

import json
import logging
import random
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from dataclasses import dataclass, field
from pathlib import Path

from . import media

log = logging.getLogger("blender_master.local_server")

WORKFLOWS = Path(__file__).resolve().parent / "workflows"


class JobFailed(Exception):
    """A job failure with plain-text error and hint for the addon."""

    def __init__(self, error, hint=None, detail=None):
        super().__init__(error)
        self.error = error
        self.hint = hint
        self.detail = detail


class Canceled(Exception):
    pass


class Unreachable(JobFailed):
    """ComfyUI did not answer; auto mode falls back to the procedural backend."""


class MissingWeights(JobFailed):
    def __init__(self, filename, folder, source):
        # The addon shows plain words only, so the hint names the folder and the guide;
        # the exact file name and download link go to the server log and errorDetails.
        super().__init__(
            "The ComfyUI model file for this generation is not installed",
            f"Put the file named in the Blender Master local server guide into the ComfyUI "
            f"models {folder.replace('_', ' ')} folder, then try again",
            {"file": filename, "folder": f"ComfyUI/models/{folder}", "download": source},
        )
        self.filename = filename
        log.warning("Missing ComfyUI model file %s in models/%s: %s", filename, folder, source)


@dataclass
class Output:
    name: str
    mime: str
    data: bytes
    asset_type: str
    width: int | None = None
    height: int | None = None
    parent: int | None = None  # index of another output this one derives from
    extra: dict = field(default_factory=dict)


@dataclass
class Context:
    files: dict  # input name -> list of (bytes, mime)
    progress: object  # callable(fraction)
    canceled: object  # callable() -> bool
    notes: list = field(default_factory=list)

    def check(self):
        if self.canceled():
            raise Canceled()

    def first_image(self, *names):
        for name in names:
            for data, mime in self.files.get(name, ()):
                if mime.startswith("image/"):
                    return data, mime
        return None


def _int(params, name, default, low, high):
    value = params.get(name, default)
    try:
        value = int(round(float(value)))
    except (TypeError, ValueError):
        value = default
    return max(low, min(high, value))


def _float(params, name, default, low, high):
    try:
        value = float(params.get(name, default))
    except (TypeError, ValueError):
        value = default
    return max(low, min(high, value))


def _seed(params):
    value = params.get("seed")
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return int(value) & 0x7FFFFFFF
    return random.randrange(2**31)


def _video_size(aspect):
    return {"9:16": (224, 400), "1:1": (320, 320)}.get(aspect, (400, 224))


def _png_output(name, width, height, rgb, asset_type, channels=3, parent=None):
    return Output(
        name,
        "image/png",
        media.png_bytes(width, height, rgb, channels),
        asset_type,
        width,
        height,
        parent,
    )


def _decode_reference(found):
    """(width, height, rgb) for a PNG reference, else None (JPEG needs ComfyUI)."""
    if found is None:
        return None
    data, _ = found
    try:
        return media.read_png(data)
    except (ValueError, Exception):
        return None


def material_outputs(prompt, width, height, seed, maps, base_rgb=None, base_type=None):
    result = media.pbr_maps(prompt, width, height, seed, maps=maps, base_rgb=base_rgb)
    channels, base = result.pop("base")
    outputs = [
        _png_output(
            "base.png", width, height, base, base_type or "inference-txt2img-texture", channels
        )
    ]
    types = {
        "albedo": "texture-albedo",
        "normal": "texture-normal",
        "smoothness": "texture-smoothness",
        "metallic": "texture-metallic",
        "height": "texture-height",
    }
    for role, (channels, data) in result.items():
        outputs.append(
            _png_output(f"{role}.png", width, height, data, types[role], channels, parent=0)
        )
    return outputs


class ProceduralBackend:
    """Always available: deterministic media made in pure Python."""

    name = "procedural"
    IMAGE_LIMIT = 768  # pixels per side; keeps pure-Python generation to seconds

    def available(self):
        return True

    def _fit(self, width, height):
        scale = min(1.0, self.IMAGE_LIMIT / max(width, height))
        return max(16, int(width * scale) // 16 * 16), max(16, int(height * scale) // 16 * 16)

    def run(self, model_id, params, context):
        prompt = str(params.get("prompt") or "")
        seed = _seed(params)
        if model_id == "model_local-image":
            return self._image(prompt, params, seed, context)
        if model_id == "model_local-pbr-material":
            return self._material(prompt, params, seed, context)
        if model_id == "model_local-3d":
            return self._mesh(prompt, seed, context)
        if model_id == "model_local-video":
            return self._video(prompt, params, seed, context)
        if model_id == "model_local-scene-video":
            return self._scene_video(prompt, params, seed, context)
        if model_id == "model_local-music":
            seconds = _float(params, "duration", 20, 5, 120)
            context.progress(0.3)
            data = media.procedural_music(prompt, seed, seconds)
            return [Output("music.wav", "audio/wav", data, "audio")]
        raise JobFailed("This model is not available on the local server")

    def _image(self, prompt, params, seed, context):
        width, height = self._fit(
            _int(params, "width", 1024, 64, 4096), _int(params, "height", 1024, 64, 4096)
        )
        count = _int(params, "numOutputs", 1, 1, 4)
        reference = _decode_reference(context.first_image("referenceImages", "image"))
        strength = _float(params, "strength", 0.6, 0.0, 1.0)
        kind = "inference-img2img" if reference else "inference-txt2img"
        outputs = []
        for index in range(count):
            context.check()
            rgb = media.procedural_image(
                prompt, width, height, seed + index, reference=reference, strength=strength
            )
            outputs.append(_png_output(f"image-{index}.png", width, height, rgb, kind))
            context.progress((index + 1) / count)
        return outputs

    def _material(self, prompt, params, seed, context):
        width, height = self._fit(
            _int(params, "width", 1024, 64, 4096), _int(params, "height", 1024, 64, 4096)
        )
        maps = params.get("maps")
        maps = maps if isinstance(maps, list) else None
        reference = _decode_reference(context.first_image("image"))
        base = None
        if reference is not None:
            rw, rh, rgb = reference
            base = media.make_tileable(
                width, height, media.resample_rgb(rw, rh, rgb, width, height)
            )
        outputs = []
        count = _int(params, "numOutputs", 1, 1, 4)
        for index in range(count):
            context.check()
            outputs += _reindex(
                material_outputs(prompt, width, height, seed + index, maps, base),
                len(outputs),
                index,
            )
            context.progress((index + 1) / count)
        return outputs

    def _mesh(self, prompt, seed, context):
        reference = _decode_reference(context.first_image("image", "images"))
        palette = media.average_colours(reference[2]) if reference else None
        context.progress(0.5)
        return [
            Output(
                "model.glb",
                "model/gltf-binary",
                media.procedural_glb(prompt, seed, palette=palette),
                "inference-img23d" if reference else "inference-txt23d",
            )
        ]

    def _video(self, prompt, params, seed, context):
        width, height = _video_size(params.get("aspectRatio"))
        fps = 12
        count = fps * _int(params, "duration", 3, 1, 5)
        first = _decode_reference(context.first_image("image", "firstFrameImage"))
        frames = []
        for index, frame in enumerate(
            media.procedural_frames(prompt, width, height, seed, count, first=first)
        ):
            context.check()
            frames.append(frame)
            context.progress(0.8 * (index + 1) / count)
        data = media.encode_mp4(width, height, fps, frames)
        return [Output("video.mp4", "video/mp4", data, "inference-txt2video", width, height)]

    def _scene_video(self, prompt, params, seed, context):
        """A preview without a GPU: the clip's depth coloured by the prompt, with haze."""
        clip = scene_clip(context)
        try:
            cw, ch, cfps, count = media.video_probe(clip)
            width, height, length = scene_plan(
                {**params, "resolution": "480p"}, cw, ch, count, cfps
            )
            width, height = self._fit(width, height)
            frames = media.decode_video(clip, width, height, SCENE_FPS, length)
        except ValueError as error:
            raise JobFailed(str(error), "Install ffmpeg, then try again") from None
        if not frames:
            raise JobFailed("The scene clip has no frames")
        palette = media.palette_for(prompt, seed)
        tinted = []
        for index, frame in enumerate(frames):
            context.check()
            tinted.append(media.tint_depth(frame, palette))
            context.progress(0.8 * (index + 1) / len(frames))
        data = media.encode_mp4(width, height, SCENE_FPS, tinted)
        return [Output("video.mp4", "video/mp4", data, "inference-video2video", width, height)]


def _reindex(outputs, offset, index):
    for output in outputs:
        output.name = f"{index}-{output.name}"
        if output.parent is not None:
            output.parent += offset
    return outputs


# ---------------------------------------------------------------- ComfyUI


DEFAULT_WEIGHTS = {
    "image_checkpoint": "auto",
    "hunyuan3d_checkpoint": "hunyuan3d-dit-v2-0-fp16.safetensors",
    "wan_unet": "wan2.2_ti2v_5B_fp16.safetensors",
    "wan_text_encoder": "umt5_xxl_fp8_e4m3fn_scaled.safetensors",
    "wan_vae": "wan2.2_vae.safetensors",
    "ace_step_checkpoint": "ace_step_v1_3.5b.safetensors",
    "vace_unet": "auto",
    "vace_vae": "wan_2.1_vae.safetensors",
}
SOURCES = {
    "image_checkpoint": (
        "sd_xl_base_1.0.safetensors",
        "checkpoints",
        "Hugging Face stabilityai/stable-diffusion-xl-base-1.0, see docs/LOCAL_SERVER.md",
    ),
    "hunyuan3d_checkpoint": (
        None,
        "checkpoints",
        "Hugging Face tencent/Hunyuan3D-2 file hunyuan3d-dit-v2-0/model.fp16.safetensors, see docs/LOCAL_SERVER.md",
    ),
    "wan_unet": (
        None,
        "diffusion_models",
        "Hugging Face Comfy-Org/Wan-2.2 file split_files/diffusion_models, see docs/LOCAL_SERVER.md",
    ),
    "wan_text_encoder": (
        None,
        "text_encoders",
        "Hugging Face Comfy-Org/Wan-2.1 file split_files/text_encoders, see docs/LOCAL_SERVER.md",
    ),
    "wan_vae": (
        None,
        "vae",
        "Hugging Face Comfy-Org/Wan-2.2 file split_files/vae, see docs/LOCAL_SERVER.md",
    ),
    "ace_step_checkpoint": (
        None,
        "checkpoints",
        "Hugging Face Comfy-Org/ACE-Step file all_in_one, see docs/LOCAL_SERVER.md",
    ),
    "vace_unet": (
        "wan2.1_vace_1.3B_fp16.safetensors",
        "diffusion_models",
        "Hugging Face Comfy-Org/Wan_2.1_ComfyUI_repackaged file split_files/diffusion_models, "
        "see docs/LOCAL_SERVER.md",
    ),
    "vace_vae": (
        None,
        "vae",
        "Hugging Face Comfy-Org/Wan_2.1_ComfyUI_repackaged file split_files/vae, see docs/LOCAL_SERVER.md",
    ),
}
# Loader node and input that list each weight file in /object_info.
LOADERS = {
    "image_checkpoint": ("CheckpointLoaderSimple", "ckpt_name"),
    "hunyuan3d_checkpoint": ("ImageOnlyCheckpointLoader", "ckpt_name"),
    "wan_unet": ("UNETLoader", "unet_name"),
    "wan_text_encoder": ("CLIPLoader", "clip_name"),
    "wan_vae": ("VAELoader", "vae_name"),
    "ace_step_checkpoint": ("CheckpointLoaderSimple", "ckpt_name"),
    "vace_unet": ("UNETLoader", "unet_name"),
    "vace_vae": ("VAELoader", "vae_name"),
}
_NOT_IMAGE = ("hunyuan", "ace_step", "wan", "svd", "ltx", "cosmos", "hidream_e1")


def pick_vace(installed):
    """The installed Wan VACE file to use: the 14B model when present, else the 1.3B one."""
    vace = [n for n in installed if "vace" in n.lower()]
    big = [n for n in vace if "14b" in n.lower()]
    return (big or vace or [None])[0]


SCENE_FPS = 16  # Wan 2.1 generates 16 frames per second
SCENE_NEGATIVE = (
    "cartoon, cgi, render, grey clay, untextured, flat shading, blurry, low quality, "
    "deformed hands, extra fingers, distorted face, watermark, text, static"
)


def scene_plan(params, clip_width, clip_height, clip_frames, clip_fps):
    """Generation size and frame count for a control clip: (width, height, length)."""
    long_side = 1280 if params.get("resolution") == "720p" else 832
    width, height = media.control_size(clip_width, clip_height, long_side)
    seconds = _int(params, "duration", 5, 1, 5)
    available = clip_frames * SCENE_FPS / clip_fps if clip_fps > 0 and clip_frames else 81
    length = media.wan_length(min(seconds * SCENE_FPS + 1, max(1, int(available))))
    return width, height, length


def scene_clip(context):
    for data, mime in context.files.get("video", ()):
        if mime.startswith("video/"):
            return data
    raise JobFailed("Add the scene clip from Blender", "Capture the scene in Render Video first")


def load_workflow(name, values):
    """Read a template and replace every "{{key}}" string with its typed value."""
    template = json.loads((WORKFLOWS / f"{name}.json").read_text(encoding="utf-8"))
    template.pop("_comment", None)

    def fill(node):
        if isinstance(node, dict):
            return {k: fill(v) for k, v in node.items()}
        if isinstance(node, list):
            return [fill(v) for v in node]
        if isinstance(node, str) and node.startswith("{{") and node.endswith("}}"):
            return values[node[2:-2]]
        return node

    return fill(template)


class ComfyBackend:
    """Run the local models through a ComfyUI server's HTTP API."""

    name = "comfyui"

    def __init__(self, url, weights=None, timeout=3600, video_timeout=6 * 3600):
        self.url = url.rstrip("/")
        self.weights = {**DEFAULT_WEIGHTS, **(weights or {})}
        self.timeout = timeout
        # Video models can take an hour or more on a laptop GPU (Wan VACE 1.3B on an M2:
        # about 200 s per step), so their jobs may run longer than images.
        self.video_timeout = video_timeout
        self.client_id = uuid.uuid4().hex
        self._info = {}

    # ------------------------------------------------------------ HTTP

    def _request(self, path, data=None, headers=None, timeout=30):
        request = urllib.request.Request(self.url + path, data=data, headers=headers or {})
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return response.read()

    def _json(self, path, body=None, timeout=30):
        data = None if body is None else json.dumps(body).encode()
        headers = {"Content-Type": "application/json"} if body is not None else {}
        return json.loads(self._request(path, data, headers, timeout))

    def available(self):
        try:
            self._json("/system_stats", timeout=2)
            return True
        except (OSError, ValueError):
            return False

    def object_info(self, node):
        # Only real answers are cached: asked before ComfyUI started, a node must not
        # stay "missing" once it runs.
        if node not in self._info:
            try:
                reply = self._json(f"/object_info/{urllib.parse.quote(node)}")
            except OSError:
                raise Unreachable(
                    f"ComfyUI is not answering at {self.url}",
                    "Start ComfyUI, or check the ComfyUI URL in the preferences",
                ) from None
            except ValueError:
                return {}
            self._info[node] = reply.get(node, {})
        return self._info[node]

    def has_node(self, node):
        return bool(self.object_info(node))

    def choices(self, node, field_name):
        info = self.object_info(node).get("input", {})
        for group in ("required", "optional"):
            spec = info.get(group, {}).get(field_name)
            if isinstance(spec, list) and spec:
                options = spec[0]
                if isinstance(options, list):
                    return options
                if isinstance(spec[1:], list) and spec[1:] and isinstance(spec[1], dict):
                    return list(spec[1].get("options", []))
        return []

    def weight(self, key):
        node, field_name = LOADERS[key]
        installed = self.choices(node, field_name)
        wanted = self.weights[key]
        if key == "image_checkpoint" and wanted == "auto":
            usable = [n for n in installed if not any(t in n.lower() for t in _NOT_IMAGE)]
            if usable:
                return usable[0]
            filename, folder, source = SOURCES[key]
            raise MissingWeights(filename, folder, source)
        if key == "vace_unet" and wanted == "auto":
            found = pick_vace(installed)
            if found:
                return found
            filename, folder, source = SOURCES[key]
            raise MissingWeights(filename, folder, source)
        if wanted in installed:
            return wanted
        _, folder, source = SOURCES[key]
        raise MissingWeights(wanted, folder, source)

    def upload_image(self, data, mime):
        suffix = {"image/png": "png", "image/jpeg": "jpg", "image/webp": "webp"}.get(mime, "png")
        return self.upload_file(data, mime, suffix)

    def upload_file(self, data, mime, suffix):
        """Put a file in ComfyUI's input folder (its upload route takes videos too)."""
        name = f"blender-master-{uuid.uuid4().hex}.{suffix}"
        boundary = uuid.uuid4().hex
        body = (
            (
                f'--{boundary}\r\nContent-Disposition: form-data; name="image"; '
                f'filename="{name}"\r\nContent-Type: {mime}\r\n\r\n'
            ).encode()
            + data
            + (
                f'\r\n--{boundary}\r\nContent-Disposition: form-data; name="overwrite"'
                f"\r\n\r\ntrue\r\n--{boundary}--\r\n"
            ).encode()
        )
        reply = json.loads(
            self._request(
                "/upload/image",
                body,
                {"Content-Type": f"multipart/form-data; boundary={boundary}"},
                timeout=120,
            )
        )
        return (reply.get("subfolder") + "/" if reply.get("subfolder") else "") + reply["name"]

    def _interrupt(self):
        try:
            self._json("/interrupt", {})
        except (OSError, ValueError):
            pass

    def execute(self, workflow, context, *, start=0.0, span=1.0, timeout=None):
        """Queue a prompt, wait for it and return its output files as (name, bytes)."""
        timeout = timeout or self.timeout
        try:
            reply = self._json("/prompt", {"prompt": workflow, "client_id": self.client_id})
        except urllib.error.HTTPError as error:
            detail = error.read().decode("utf-8", "replace")[:2000]
            raise JobFailed(
                "ComfyUI rejected the workflow",
                "Update ComfyUI to a recent version",
                {"comfyui": detail},
            ) from None
        prompt_id = reply.get("prompt_id")
        if not prompt_id:
            raise JobFailed("ComfyUI did not queue the workflow", detail={"comfyui": reply})
        began = time.monotonic()
        while True:
            if context.canceled():
                self._interrupt()
                raise Canceled()
            history = self._json(f"/history/{prompt_id}").get(prompt_id)
            if history:
                status = history.get("status", {})
                if status.get("status_str") == "error":
                    messages = [m for m in status.get("messages", []) if m[0] == "execution_error"]
                    detail = messages[-1][1] if messages else status
                    raise JobFailed(
                        "ComfyUI failed to run the workflow", detail={"comfyui": detail}
                    )
                if status.get("completed", True):
                    return self._collect(history.get("outputs", {}))
            elapsed = time.monotonic() - began
            if elapsed > timeout:
                self._interrupt()  # never leave ComfyUI busy with a job nobody waits for
                raise JobFailed(
                    "ComfyUI took too long to finish",
                    "Try a shorter clip, or point the ComfyUI URL at a faster GPU",
                )
            context.progress(start + span * min(0.95, elapsed / (elapsed + 30)))
            time.sleep(0.5)

    def _collect(self, outputs):
        files = []
        for node_id in sorted(outputs, key=lambda k: int(k) if str(k).isdigit() else 0):
            for values in outputs[node_id].values():
                if not isinstance(values, list):
                    continue
                for item in values:
                    if isinstance(item, dict) and item.get("filename"):
                        query = urllib.parse.urlencode(
                            {
                                "filename": item["filename"],
                                "subfolder": item.get("subfolder", ""),
                                "type": item.get("type", "output"),
                            }
                        )
                        files.append(
                            (item["filename"], self._request(f"/view?{query}", timeout=300))
                        )
        if not files:
            raise JobFailed("ComfyUI finished without saving a file")
        return files

    # ------------------------------------------------------------ models

    def run(self, model_id, params, context):
        prompt = str(params.get("prompt") or "")
        seed = _seed(params)
        if model_id == "model_local-image":
            return self._images(prompt, params, seed, context)
        if model_id == "model_local-pbr-material":
            return self._material(prompt, params, seed, context)
        if model_id == "model_local-3d":
            return self._mesh(prompt, params, seed, context)
        if model_id == "model_local-video":
            return self._video(prompt, params, seed, context)
        if model_id == "model_local-scene-video":
            return self._scene_video(prompt, params, seed, context)
        if model_id == "model_local-music":
            return self._music(prompt, params, seed, context)
        raise JobFailed("This model is not available on the local server")

    def _sampler_settings(self, checkpoint):
        name = checkpoint.lower()
        if "turbo" in name or "lightning" in name or "schnell" in name:
            return 4, 1.0, "euler_ancestral"
        return 25, 6.0, "dpmpp_2m"

    def _generate_images(self, prompt, width, height, seed, count, context, reference=None,
                         strength=0.6, start=0.0, span=1.0, negative=None):  # fmt: skip
        checkpoint = self.weight("image_checkpoint")
        steps, cfg, sampler = self._sampler_settings(checkpoint)
        values = {
            "checkpoint": checkpoint,
            "prompt": prompt,
            "negative": negative or "blurry, low quality, watermark, text",
            "width": width,
            "height": height,
            "batch": count,
            "seed": seed,
            "steps": steps,
            "cfg": cfg,
            "sampler": sampler,
            "prefix": "blender-master/image",
        }
        if reference is not None:
            values["image"] = self.upload_image(*reference)
            values["denoise"] = max(0.05, min(1.0, strength))
            workflow = load_workflow("img2img", values)
        else:
            workflow = load_workflow("txt2img", values)
        return self.execute(workflow, context, start=start, span=span)

    def _images(self, prompt, params, seed, context):
        width = _int(params, "width", 1024, 64, 4096) // 8 * 8
        height = _int(params, "height", 1024, 64, 4096) // 8 * 8
        count = _int(params, "numOutputs", 1, 1, 4)
        reference = context.first_image("referenceImages", "image")
        files = self._generate_images(
            prompt, width, height, seed, count, context, reference,
            _float(params, "strength", 0.6, 0.0, 1.0),
        )  # fmt: skip
        kind = "inference-img2img" if reference else "inference-txt2img"
        outputs = []
        for index, (_, data) in enumerate(files):
            size = media.image_size(data) or (width, height)
            outputs.append(Output(f"image-{index}.png", "image/png", data, kind, *size))
        return outputs

    def _material(self, prompt, params, seed, context):
        width = _int(params, "width", 1024, 64, 4096) // 16 * 16
        height = _int(params, "height", 1024, 64, 4096) // 16 * 16
        maps = params.get("maps") if isinstance(params.get("maps"), list) else None
        reference = context.first_image("image")
        # "Tileable" makes Stable Diffusion draw a grid of tiles; ask for one continuous
        # close-up surface instead and let make_tileable handle the wrap.
        texture_prompt = (
            f"{prompt}, close-up of one continuous surface, flat top-down photo, "
            "even diffuse lighting, material texture, high detail"
        )
        files = self._generate_images(
            texture_prompt, width, height, seed, _int(params, "numOutputs", 1, 1, 4), context,
            reference, _float(params, "imageStrength", 0.6, 0.0, 1.0), span=0.7,
            negative=(
                "tiles, tile grid, panels, squares, border, frame, seams, repeated pattern, "
                "shadows, perspective, object, text, watermark, blurry, low quality"
            ),
        )  # fmt: skip
        outputs = []
        for index, (_, data) in enumerate(files):
            context.check()
            try:
                w, h, rgb = media.read_png(data)
            except ValueError as error:
                raise JobFailed("ComfyUI returned an image that is not an 8-bit PNG") from error
            rgb = media.make_tileable(w, h, rgb)
            outputs += _reindex(
                material_outputs(
                    prompt, w, h, seed + index, maps, rgb,
                    "inference-img2img-texture" if reference else "inference-txt2img-texture",
                ),
                len(outputs),
                index,
            )  # fmt: skip
        return outputs

    def _mesh(self, prompt, params, seed, context):
        checkpoint = self.weight("hunyuan3d_checkpoint")
        reference = context.first_image("image", "images")
        outputs = []
        if reference is None:
            if not prompt:
                raise JobFailed("Give an image or a prompt for the 3D model")
            files = self._generate_images(
                f"{prompt}, single object, centered, full view, plain white background, studio light",
                1024, 1024, seed, 1, context, span=0.3,
            )  # fmt: skip
            reference = (files[0][1], "image/png")
            outputs.append(
                Output("reference.png", "image/png", files[0][1], "inference-txt2img", 1024, 1024)
            )
        mesher = "VoxelToMesh" if self.has_node("VoxelToMesh") else "VoxelToMeshBasic"
        values = {
            "checkpoint": checkpoint,
            "image": self.upload_image(*reference),
            "seed": seed,
            "octree": _int(params, "octreeResolution", 256, 64, 512),
            "prefix": "blender-master/mesh",
        }
        workflow = load_workflow("hunyuan3d", values)
        workflow["9"]["class_type"] = mesher
        if mesher == "VoxelToMeshBasic":
            workflow["9"]["inputs"].pop("algorithm", None)
        files = self.execute(workflow, context, start=0.3 if outputs else 0.0, span=0.7)
        glbs = [data for name, data in files if name.lower().endswith(".glb")]
        if not glbs:
            raise JobFailed("ComfyUI did not save a GLB file")
        outputs.append(
            Output(
                "model.glb",
                "model/gltf-binary",
                glbs[0],
                "inference-img23d",
                parent=0 if outputs else None,
            )
        )
        return outputs

    def _video(self, prompt, params, seed, context):
        width, height = {"9:16": (704, 1280), "1:1": (960, 960)}.get(
            params.get("aspectRatio"), (1280, 704)
        )
        fps = 24
        seconds = _int(params, "duration", 3, 1, 5)
        length = (fps * seconds) // 4 * 4 + 1
        values = {
            "unet": self.weight("wan_unet"),
            "clip": self.weight("wan_text_encoder"),
            "vae": self.weight("wan_vae"),
            "prompt": prompt,
            "negative": "blurry, static, low quality, watermark, text",
            "width": width,
            "height": height,
            "length": length,
            "seed": seed,
            "prefix": "blender-master/video",
        }
        start_image = context.first_image("image", "firstFrameImage")
        if start_image is not None:
            values["image"] = self.upload_image(*start_image)
            workflow = load_workflow("wan22_i2v", values)
        else:
            workflow = load_workflow("wan22_t2v", values)
        files = self.execute(workflow, context, span=0.9, timeout=self.video_timeout)
        frames = []
        size = None
        for name, data in files:
            if not name.lower().endswith(".png"):
                continue
            w, h, rgb = media.read_png(data)
            size = size or (w, h)
            if (w, h) == size:
                frames.append(rgb)
        if not frames:
            raise JobFailed("ComfyUI returned no video frames")
        w, h = size
        if w % 16 or h % 16:
            cw, ch = w // 16 * 16, h // 16 * 16
            frames = [media.resample_rgb(w, h, f, cw, ch) for f in frames]
            w, h = cw, ch
        data = media.encode_mp4(w, h, fps, frames)
        kind = "inference-img2video" if start_image else "inference-txt2video"
        return [Output("video.mp4", "video/mp4", data, kind, w, h)]

    def _scene_video(self, prompt, params, seed, context):
        for node in ("WanVaceToVideo", "LoadVideo", "GetVideoComponents", "TrimVideoLatent"):
            if not self.has_node(node):
                raise JobFailed(
                    "This ComfyUI is too old for Scene to Video",
                    "Update ComfyUI to a recent version, then try again",
                    {"missing_node": node},
                )
        clip = scene_clip(context)
        try:
            cw, ch, cfps, count = media.video_probe(clip)
            width, height, length = scene_plan(params, cw, ch, count, cfps)
            # Resample to Wan's 16 fps and the generation size, so motion keeps its speed.
            frames = media.decode_video(clip, width, height, SCENE_FPS, length)
        except ValueError as error:
            raise JobFailed(str(error), "Install ffmpeg, then try again") from None
        if not frames:
            raise JobFailed("The scene clip has no frames")
        length = media.wan_length(len(frames))
        control = media.encode_mp4(width, height, SCENE_FPS, frames[:length])
        unet = self.weight("vace_unet")
        values = {
            "unet": unet,
            "clip": self.weight("wan_text_encoder"),
            "vae": self.weight("vace_vae"),
            "prompt": prompt,
            "negative": SCENE_NEGATIVE,
            "video": self.upload_file(control, "video/mp4", "mp4"),
            "width": width,
            "height": height,
            "length": length,
            "strength": _float(params, "controlStrength", 1.0, 0.0, 2.0),
            "seed": seed,
            "steps": 20,
            "cfg": 6.0,
            "prefix": "blender-master/scene-video",
        }
        workflow = load_workflow("wan21_vace", values)
        reference = context.first_image("image", "referenceImages")
        if reference is not None:
            workflow["13"] = {
                "class_type": "LoadImage",
                "inputs": {"image": self.upload_image(*reference)},
            }
            workflow["7"]["inputs"]["reference_image"] = ["13", 0]
        files = self.execute(workflow, context, span=0.9, timeout=self.video_timeout)
        frames = []
        size = None
        for name, data in files:
            if not name.lower().endswith(".png"):
                continue
            w, h, rgb = media.read_png(data)
            size = size or (w, h)
            if (w, h) == size:
                frames.append(rgb)
        if not frames:
            raise JobFailed("ComfyUI returned no video frames")
        w, h = size
        data = media.encode_mp4(w, h, SCENE_FPS, frames)
        return [Output("video.mp4", "video/mp4", data, "inference-video2video", w, h)]

    def _music(self, prompt, params, seed, context):
        values = {
            "checkpoint": self.weight("ace_step_checkpoint"),
            "tags": prompt,
            "lyrics": str(params.get("lyrics") or "[inst]"),
            "seconds": _float(params, "duration", 20, 5, 120),
            "seed": seed,
            "prefix": "blender-master/music",
        }
        workflow = load_workflow("ace_step", values)
        if not self.has_node("SaveAudioMP3"):
            workflow["8"]["class_type"] = "SaveAudio"
            workflow["8"]["inputs"].pop("quality", None)
        files = self.execute(workflow, context)
        name, data = files[0]
        mime = "audio/mpeg" if name.lower().endswith(".mp3") else None
        if mime is None:
            data = _to_wav(name, data)
            mime = "audio/wav"
        return [Output("music." + ("mp3" if mime == "audio/mpeg" else "wav"), mime, data, "audio")]


def _to_wav(name, data):
    """Convert FLAC/Opus from ComfyUI to WAV with a local ffmpeg."""
    import subprocess
    import tempfile

    tool = media.ffmpeg_path()
    if not tool:
        raise JobFailed(
            "ComfyUI saved audio that needs ffmpeg to convert",
            "Install ffmpeg or update ComfyUI so it has the SaveAudioMP3 node",
        )
    with tempfile.TemporaryDirectory(prefix="blender-master-audio-") as temporary:
        source = Path(temporary) / Path(name).name
        target = Path(temporary) / "out.wav"
        source.write_bytes(data)
        subprocess.run(
            [tool, "-hide_banner", "-loglevel", "error", "-y", "-i", str(source), str(target)],
            check=True,
            timeout=300,
        )
        return target.read_bytes()
