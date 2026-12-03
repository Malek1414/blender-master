# Local server

Blender Master generates images, PBR materials, 3D models, video and music on your
own machine. The addon talks to a small local server that answers the same REST
calls the Scenario cloud API does, so every lane, the job history, uploads and the
local MCP tools work unchanged. Generation is free: there are no accounts, credits
or network calls beyond your own computer.

The server lives in `blender_master/local_server/`. It uses only the Python standard
library, so it runs inside Blender's Python or on its own.

## Run it on its own

```sh
cd addon
python -m blender_master.local_server --port 8790 --backend auto \
  --data-dir ~/.blender-master/server --comfyui-url http://127.0.0.1:8188
```

The API is then at `http://127.0.0.1:8790/v1`. Any API key and secret work; a request
without an `Authorization` header gets HTTP 401, so **Test connection** stays
meaningful. The server binds to `127.0.0.1` only.

From Python:

```python
from blender_master.local_server import start

handle = start(port=0, backend="auto")  # port 0 picks a free port
print(handle.base_url)                  # http://127.0.0.1:<port>/v1
handle.stop()
```

## Backends

| Backend | What it needs | What you get |
| --- | --- | --- |
| `procedural` | Nothing | Deterministic images, tiling PBR materials, a GLB mesh, a WAV piece and an H.264 MP4, all made in pure Python in seconds. Good for layout, blocking and testing. |
| `comfyui` | A running [ComfyUI](https://github.com/comfyanonymous/ComfyUI) with the model files below | Real diffusion results. A job whose model file is missing fails and names the file to download. |
| `auto` (default) | Nothing | ComfyUI when it answers, the procedural backend otherwise. A job whose ComfyUI model file is missing falls back to the procedural backend; `metadata.local.fallbackReason` in the job says why. |

Every finished job records the backend it used in `metadata.local.backend`.

## Models

| Model id | Lane | ComfyUI workflow | Procedural fallback |
| --- | --- | --- | --- |
| `model_local-image` | Image, Render Image | Any Stable Diffusion checkpoint: text to image, or image to image from the first reference | Prompt-coloured noise picture |
| `model_local-pbr-material` | Material | The image checkpoint makes a texture, the server makes it tile and derives the maps | Tiling noise texture and maps |
| `model_local-3d` | 3D | Hunyuan3D-2 image to mesh; text first makes a reference picture | Displaced, vertex-coloured sphere |
| `model_local-video` | Video | Wan 2.2 TI2V 5B, text or first frame to video | Drifting noise animation |
| `model_local-scene-video` | Render Video, Video | Wan 2.1 VACE: a Blender clip (best: a depth pass) controls layout, camera and motion; an optional reference image sets the look or character | The clip's depth coloured by the prompt, with haze (needs `ffmpeg`) |
| `model_local-music` | Audio | ACE-Step v1 3.5B text to music | Chord progression with bass and arpeggio |

Material jobs return the same asset types as Scenario's PATINA material models:
`inference-txt2img-texture` (base), `texture-albedo`, `texture-normal`,
`texture-smoothness`, `texture-metallic` and `texture-height`. Maps are derived from the
texture's luminance with wrap-around neighbours, so they tile like the texture.

## Quick setup that was tested

On a MacBook with an Apple M2 and 24 GB of memory (Blender 5.2.2, ComfyUI 0.47.0,
PyTorch 2.15 with Metal), with Stable Diffusion 1.5:

```sh
git clone --depth 1 https://github.com/comfyanonymous/ComfyUI.git && cd ComfyUI
uv venv --python 3.12 .venv
uv pip install --python .venv/bin/python torch torchvision torchaudio
uv pip install --python .venv/bin/python -r requirements.txt
curl -L -o models/checkpoints/v1-5-pruned-emaonly.safetensors \
  https://huggingface.co/stable-diffusion-v1-5/stable-diffusion-v1-5/resolve/main/v1-5-pruned-emaonly.safetensors
.venv/bin/python main.py --listen 127.0.0.1 --port 8188
```

The checkpoint is 4.3 GB under the CreativeML Open RAIL-M licence. With Engine on
Auto, Blender Master then used ComfyUI for the Image and Material lanes: a 512 px image
took about 40 seconds and a 512 px material set about 30 seconds. Use 512 px with
Stable Diffusion 1.5; larger sizes need an SDXL checkpoint.

## Model files for ComfyUI

All files below are free downloads. Put each one in the ComfyUI folder shown.

| Lane | File | Folder | Download | Licence |
| --- | --- | --- | --- | --- |
| Image, Material | `sd_xl_base_1.0.safetensors` (6.9 GB), or any other checkpoint | `models/checkpoints` | [stabilityai/stable-diffusion-xl-base-1.0](https://huggingface.co/stabilityai/stable-diffusion-xl-base-1.0) | CreativeML Open RAIL++-M |
| 3D | `hunyuan3d-dit-v2-0/model.fp16.safetensors` (4.9 GB), saved as `hunyuan3d-dit-v2-0-fp16.safetensors` | `models/checkpoints` | [tencent/Hunyuan3D-2](https://huggingface.co/tencent/Hunyuan3D-2) | Tencent Hunyuan Community Licence, see the note below |
| Video | `split_files/diffusion_models/wan2.2_ti2v_5B_fp16.safetensors` | `models/diffusion_models` | [Comfy-Org/Wan-2.2](https://huggingface.co/Comfy-Org/Wan-2.2) | Apache 2.0 |
| Video | `split_files/vae/wan2.2_vae.safetensors` | `models/vae` | [Comfy-Org/Wan-2.2](https://huggingface.co/Comfy-Org/Wan-2.2) | Apache 2.0 |
| Video | `split_files/text_encoders/umt5_xxl_fp8_e4m3fn_scaled.safetensors` | `models/text_encoders` | [Comfy-Org/Wan-2.1](https://huggingface.co/Comfy-Org/Wan-2.1) | Apache 2.0 |
| Scene to Video | `split_files/diffusion_models/wan2.1_vace_1.3B_fp16.safetensors` (4.3 GB), or `wan2.1_vace_14B_fp16.safetensors` (34.7 GB) for a large NVIDIA GPU | `models/diffusion_models` | [Comfy-Org/Wan_2.1_ComfyUI_repackaged](https://huggingface.co/Comfy-Org/Wan_2.1_ComfyUI_repackaged) | Apache 2.0 |
| Scene to Video | `split_files/vae/wan_2.1_vae.safetensors` (254 MB) | `models/vae` | [Comfy-Org/Wan_2.1_ComfyUI_repackaged](https://huggingface.co/Comfy-Org/Wan_2.1_ComfyUI_repackaged) | Apache 2.0 |
| Scene to Video | `split_files/text_encoders/umt5_xxl_fp8_e4m3fn_scaled.safetensors` (6.7 GB, shared with Video) | `models/text_encoders` | [Comfy-Org/Wan_2.1_ComfyUI_repackaged](https://huggingface.co/Comfy-Org/Wan_2.1_ComfyUI_repackaged) | Apache 2.0 |
| Music | `all_in_one/ace_step_v1_3.5b.safetensors` | `models/checkpoints` | [Comfy-Org/ACE-Step](https://huggingface.co/Comfy-Org/ACE-Step) | Apache 2.0 |

With `image_checkpoint` left at `auto`, the image and material lanes use the first
installed checkpoint whose name does not belong to a 3D, video or music model. A
checkpoint named `turbo`, `lightning` or `schnell` runs with 4 steps and CFG 1; any
other with 25 steps and CFG 6. [SDXL Turbo](https://huggingface.co/stabilityai/sdxl-turbo)
is much faster but its licence allows non-commercial use only.

**Hunyuan3D-2 licence.** The Tencent Hunyuan Community Licence does not cover use in
the European Union, the United Kingdom or South Korea. If that applies to you, leave
the 3D model file out; the 3D lane then uses the procedural mesh.

To use other file names, write `<data-dir>/config.json`:

```json
{"weights": {"image_checkpoint": "juggernautXL_v9.safetensors",
             "hunyuan3d_checkpoint": "hunyuan3d-dit-v2-0-fp16.safetensors",
             "wan_unet": "wan2.2_ti2v_5B_fp16.safetensors",
             "wan_text_encoder": "umt5_xxl_fp8_e4m3fn_scaled.safetensors",
             "wan_vae": "wan2.2_vae.safetensors",
             "ace_step_checkpoint": "ace_step_v1_3.5b.safetensors",
             "vace_unet": "auto",
             "vace_vae": "wan_2.1_vae.safetensors"}}
```

With `vace_unet` left at `auto`, Scene to Video uses the 14B VACE file when it is
installed, otherwise the 1.3B one. Scene to Video resamples the clip to 16 frames per
second (Wan's rate, so motion keeps its speed), at most 81 frames (5 seconds), at 832 px
on the long side (1280 px with Resolution 720p, which needs the 14B file). It needs
`ffmpeg` on the `PATH` and a ComfyUI recent enough to have the `WanVaceToVideo`,
`LoadVideo` and `GetVideoComponents` nodes. See [PREVIS_TO_FILM.md](PREVIS_TO_FILM.md).
Measured times, the exact download commands and known problems are in
[COMFYUI_RUNBOOK.md](COMFYUI_RUNBOOK.md).

The workflows use ComfyUI core nodes only. They are API-format JSON files in
`blender_master/local_server/workflows/` and can be edited. Video frames come back
as PNG files and the server encodes the MP4: with `ffmpeg` on the `PATH` as H.264 with
libx264, otherwise with a built-in encoder that stores uncompressed H.264 (I_PCM) frames,
which play everywhere but are large. Music uses `SaveAudioMP3` when ComfyUI has it,
otherwise `SaveAudio` plus `ffmpeg` to convert to WAV.

## What it emulates

All paths are under `/v1`. Responses use the field names and wrappers of the Scenario
API, as read by `core/api/sdk_adapter.py` through `scenario-sdk` 2.5.0.

| Method and path | Behaviour |
| --- | --- |
| `GET /teams`, `GET /projects` | One local team and project |
| `GET /models`, `GET /models/{id}`, `POST /models/get-bulk` | The five local models; the private list is empty |
| `POST /generate/custom/{modelId}` | `dryRun=true` answers HTTP 269 with a cost of 0; otherwise queues a job and returns `{"job": ...}` |
| `GET /jobs`, `GET /jobs/{id}`, `POST /jobs/{id}/action` | History, polling and `cancel`. Status moves pending, queued, in-progress, finalizing, then success, failure or canceled |
| `GET /assets`, `GET /assets/{id}`, `POST /assets/get-bulk`, `PUT /assets/{id}/tags` | Asset records with `url` pointing to `/files/{assetId}/{name}` on the same server |
| `POST /search/assets` | Word match on prompt, name, model and tags |
| `GET/POST /collections`, `GET/PUT/DELETE /collections/{id}`, `PUT/DELETE /collections/{id}/assets` | Collections and membership |
| `POST /uploads`, `GET /uploads/{id}`, `POST /uploads/{id}/action` | Multipart uploads: part URLs on `/upload-parts/{id}/{n}` accept `PUT`; `complete` imports the asset and sets `entityId` |
| `POST /generate/prompt`, `POST /generate/translate` | Prompt Spark adds style phrases; translation returns the text unchanged |
| `GET /workflows` | An empty list; running workflows is not supported |

`GET /files/...` supports `HEAD`, `Range` and `If-Range` with a strong `ETag`.
Records and files are kept in the data directory, so history survives a restart; jobs
that were still running are run again on start.

## Limits

- Workflows, model training, LoRAs, upscalers, 3D editing (remesh, retexture, rigging),
  360 environments and IP detection are not provided.
- Procedural results are placeholders, not diffusion output.
- Generation runs one job at a time.
