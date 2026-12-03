# ComfyUI runbook

This page records what we learned running Blender Master's local server against a
real ComfyUI: the setup that worked, the exact model files, measured times, and the
problems we hit along the way. [LOCAL_SERVER.md](LOCAL_SERVER.md) is the reference for
the server. [PREVIS_TO_FILM.md](PREVIS_TO_FILM.md) explains the depth-pass workflow.

Nothing here downloads anything by itself. The commands are written out so you can run
them when you choose to.

## Tested machine

| Item | Value |
| --- | --- |
| Computer | MacBook, Apple M2, 24 GB unified memory |
| Blender | 5.2.2 |
| ComfyUI | 0.47.0, plain `git clone`, no custom nodes |
| Python / PyTorch | 3.12 / 2.15.0, device `mps` (Metal) |
| ffmpeg | Homebrew build, on the `PATH` |

ComfyUI prints `Total VRAM 24576 MB, total RAM 24576 MB` on Apple silicon: it is the
same shared memory. The startup warning about `triton` missing is harmless on a Mac.

## 1. Install ComfyUI (about 1 GB with PyTorch)

```sh
mkdir -p ~/ComfyUI-local && cd ~/ComfyUI-local
git clone --depth 1 https://github.com/comfyanonymous/ComfyUI.git ComfyUI && cd ComfyUI
uv venv --python 3.12 .venv
uv pip install --python .venv/bin/python torch torchvision torchaudio
uv pip install --python .venv/bin/python -r requirements.txt
```

Start it, and leave it running while Blender generates:

```sh
cd ~/ComfyUI-local/ComfyUI
.venv/bin/python main.py --listen 127.0.0.1 --port 8188
```

Check that it answers, and that it is new enough for Scene to Video:

```sh
curl -s http://127.0.0.1:8188/system_stats | head -c 300
curl -s http://127.0.0.1:8188/object_info/WanVaceToVideo | head -c 80   # must not be {}
curl -s http://127.0.0.1:8188/object_info/LoadVideo | head -c 80        # must not be {}
```

An older ComfyUI without `WanVaceToVideo`, `LoadVideo`, `GetVideoComponents` or
`TrimVideoLatent` makes the Scene to Video job fail with a message that says which
node is missing. Update ComfyUI with `git pull` and reinstall `requirements.txt`.

## 2. Model files: download only what you need

Check free disk space first (`df -h ~`). The disk on the test machine was at 96 % after
these downloads. `curl -C -` resumes a download that was cut off.

### Images and materials: Stable Diffusion 1.5 (4.3 GB)

```sh
cd ~/ComfyUI-local/ComfyUI/models
curl -L -C - -o checkpoints/v1-5-pruned-emaonly.safetensors \
  https://huggingface.co/stable-diffusion-v1-5/stable-diffusion-v1-5/resolve/main/v1-5-pruned-emaonly.safetensors
```

CreativeML Open RAIL-M licence. Use 512 px with it; larger images need an SDXL
checkpoint (see LOCAL_SERVER.md).

### Scene to Video: Wan 2.1 VACE 1.3B (11.3 GB in total)

```sh
cd ~/ComfyUI-local/ComfyUI/models
B=https://huggingface.co/Comfy-Org/Wan_2.1_ComfyUI_repackaged/resolve/main/split_files
curl -L -C - -o vae/wan_2.1_vae.safetensors                          $B/vae/wan_2.1_vae.safetensors                          # 254 MB
curl -L -C - -o diffusion_models/wan2.1_vace_1.3B_fp16.safetensors   $B/diffusion_models/wan2.1_vace_1.3B_fp16.safetensors   # 4.3 GB
curl -L -C - -o text_encoders/umt5_xxl_fp8_e4m3fn_scaled.safetensors $B/text_encoders/umt5_xxl_fp8_e4m3fn_scaled.safetensors # 6.7 GB
```

All Apache 2.0. For a large NVIDIA GPU, add
`diffusion_models/wan2.1_vace_14B_fp16.safetensors` (34.7 GB) from the same folder.
With `vace_unet` on `auto` the server picks 14B when it is there, otherwise 1.3B.

To free the space again, delete the same files. Nothing else refers to them.

## 3. Measured times

All on the M2 above, Engine set to ComfyUI.

| Job | Size | Time |
| --- | --- | --- |
| Image, SD 1.5, 25 steps | 512 × 512 | about 40 s |
| Material set, SD 1.5 (texture plus derived maps) | 512 × 512 | about 30 s |
| Scene to Video, VACE 1.3B, 20 steps | 832 × 464, 29 frames (2 s at 16 fps) | **72 min 36 s** |

The Scene to Video run broke down like this:

| Stage | Memory loaded | Time |
| --- | --- | --- |
| Text encoder (umt5 fp8) | 6.4 GB | seconds |
| VACE 1.3B model | 4.1 GB | seconds |
| Sampling | | 20 steps at 180 to 235 s each, 68 min |
| VAE decode | 0.24 GB | a few minutes |

Time grows about linearly with frames and with pixels. Expect a full 5-second clip
(81 frames) at 480p to take about three hours on an M2. Use the Mac to check that a
shot works, with short clips. For real work, run ComfyUI on an NVIDIA machine
(see section 5).

### What the output looked like

The test was a grey street blockout (box buildings, a stick figure of cylinders and a
sphere, a 35 mm camera dollying in over 2 s) with this look:

> a woman in a red wool coat walks down a narrow old European street at golden hour,
> cobblestones, weathered stone buildings with shuttered windows, warm sunlight,
> photorealistic live-action film shot, 35mm lens, shallow depth of field

VACE 1.3B gave a believable golden-hour street with cobblestones and shuttered
houses, and placed the woman where the figure block stood. The camera move matched
the previs exactly. Faces were soft and the buildings followed the depth only loosely.
It looks good, but not photoreal. The 14B model is the one the online demos use.

## 4. Reproduce the test

The two scripts in [`tools/previs_e2e/`](../tools/previs_e2e/) are the ones used above.
Run them from `addon/`.

```sh
# 1. Blender, no window: build the street previs and render its depth clip.
blender --background --factory-startup \
  --python tools/previs_e2e/street_depth.py -- /tmp/previs "$PWD"

# 2. With ComfyUI running: send the clip through the local server to Wan VACE.
PYTHONPATH=$PWD uv run --frozen --no-env-file \
  python tools/previs_e2e/scene_video_run.py /tmp/previs
```

The second script starts its own local server on a free port with the `comfyui`
backend, uploads the clip, runs `model_local-scene-video` for 2 seconds with seed 42,
waits, and saves `scene_video.mp4` next to the clip. Without `PYTHONPATH` it fails
with `ModuleNotFoundError: blender_master`.

ComfyUI also keeps the raw frames in `output/blender-master/`. If the server gave up
early, you can still build the clip from them:

```sh
ffmpeg -framerate 16 -pattern_type glob -i 'output/blender-master/scene-video_*.png' \
  -c:v libx264 -pix_fmt yuv420p scene_video.mp4
```

## 5. Use a faster machine for ComfyUI

ComfyUI does not have to run on the computer with Blender. Start it on a GPU machine
you own, bound to its own loopback address, and bring the port to your computer
through an SSH tunnel or a VPN:

```sh
ssh -N -L 8188:127.0.0.1:8188 you@gpu-machine
```

Blender Master then uses `http://127.0.0.1:8188` as usual. If the machine has its own
remote-access tool (for example a vendor sync app that already keeps tunnels open),
use that tunnel instead of opening new SSH sessions. Run one video job at a time on a
shared machine. Keep the model files on the GPU machine; only the clip and the result
cross the network.

## 6. Problems we hit, and the fixes

| Symptom | Cause | Fix |
| --- | --- | --- |
| Job failed after exactly 1 hour with "ComfyUI took too long to finish", while ComfyUI kept working | The server waited at most 3600 s for any job | Video jobs now wait up to 6 hours (`ComfyBackend(video_timeout=…)`), and a timeout sends ComfyUI an interrupt so it stops working on an abandoned job |
| Depth clip had almost no contrast | The near distance came from object bounding boxes, so the ground plane under the camera set it to 0.18 m | The range now comes from rays cast through the camera's view on up to 24 frames, with 15 % padding on the near side |
| `depth_range` gave near > far in an empty or tiny scene | No clamp | Near is clamped to at most half the clip end |
| With ComfyUI stopped, Scene to Video said "This ComfyUI is too old", and kept saying so after ComfyUI started | A failed node lookup was cached as "node missing" | An unreachable ComfyUI now fails with "ComfyUI is not answering at <url>" (in Auto mode the job falls back to the preview), and failed lookups are not cached |
| `ModuleNotFoundError: blender_master` in the run script | `addon/` not on the import path | Run with `PYTHONPATH=$PWD` from `addon/` |
| `timeout` command not found on macOS | GNU coreutils is not installed by default | Use the script's own time limit, or `gtimeout` from Homebrew |
| Generated video looked like the prompt but ignored the cloud-style instructions | Local models got the long Seedance/Prompt Spark template | Local models now get the plain look text (`render_prompt.local_prompt`) and no Prompt Spark |

## 7. Settings worth knowing

- Scene to Video always resamples the Blender clip to **16 fps** (Wan's native rate,
  so motion keeps its speed) and a **4n + 1** frame count, at most 81.
- Size: 832 px on the long side for 480p, 1280 px for 720p, both multiples of 16.
  720p is only practical with the 14B model.
- `controlStrength` 1.0 follows the depth closely; only 1.0 was tested. A lower value
  should give the model more freedom when the previs is rough.
- A **Reference Image** keeps a character's look across shots. Use the same image and
  the same wording for that character in every shot.
- The workflow runs 20 steps at CFG 6 with a fixed negative prompt (`SCENE_NEGATIVE`).
  Fewer steps save time almost linearly but lose detail.
