# From Blender previs to a realistic shot

Blender Master can turn a blocked-out Blender shot into a realistic video clip on free,
open models. Blender decides **what is in the shot and how the camera moves**; a video
model paints **how it looks**. This is the same split the "AI renderer" workflows use.

```
script ──► shot list ──► Blender previs ──► depth pass ──► Wan 2.1 VACE ──► realistic clip
                         (blocks, people,     (exact,         (local, free)
                          camera, timing)      no flicker)
```

## 1. Block out the shot

- Put the set together from simple shapes. Shapes only need the right size and place:
  the model will invent the brick, the glass and the faces.
- For people, use [MPFB](https://extensions.blender.org/add-ons/mpfb/) (free, GPL code with
  CC0 assets): realistic, rigged human bodies with poses and walk cycles. A body with the
  right proportions and pose gives a much better person than a box.
- Add a camera and animate it. The lens, height and move you choose are kept exactly.
- Keep shots short: Scene to Video makes up to 5 seconds (81 frames at 16 fps).

## 2. Capture a depth pass

In the **Render Video** lane:

1. Pick **Local Scene to Video**.
2. Set **Source** to **Scene camera** and turn on **Depth pass**.
3. Write the look in **Look**: who, where, light, lens, mood. For example
   *"a woman in a red wool coat walks down a narrow old European street at golden hour,
   cobblestones, warm sunlight, 35mm film, shallow depth of field"*.
4. Optional: add a **Reference Image** of the character or the look you want to keep
   across shots (Wan VACE's reference image).
5. **Capture and upload scene**, then **Generate**.

The depth pass renders inverse depth from the scene camera: white near, black far, the
sky black. The range is measured once for the whole clip by casting rays through the
camera's view on up to 24 frames, so the clip never flickers. The scene's own render
settings, materials and world are restored afterwards. It works in background Blender
too, so agents can drive it through the MCP server.

## 3. Hardware

| Setup | What to expect |
| --- | --- |
| Apple silicon Mac, 1.3B VACE | Works, but slow. 480p only. Good for checking a shot. |
| NVIDIA GPU with 24 GB+, 14B VACE | The quality the online demos show; 720p possible. |
| No GPU / ComfyUI not running | The built-in preview colours the depth clip by the prompt. Not realistic; it shows the pipeline works. |

The test run behind this table, with the setup commands and timings, is in
[COMFYUI_RUNBOOK.md](COMFYUI_RUNBOOK.md).

ComfyUI does not have to run on the same computer: set **ComfyUI URL** in the
preferences to a machine you own (forward the port over SSH or a VPN).

## 4. Assemble the film

Generate each shot, then cut them together in Blender's Video Sequencer or the Film
tasks of the Studio view. Use the same reference image and the same wording for a
character in every shot to keep them consistent.

## Limits

- Wan VACE follows the depth closely: wrong proportions in the previs give wrong
  proportions in the shot.
- Faces and hands at a distance can still go wrong; close-ups are more stable.
- Grease Pencil objects are not part of the depth pass.
