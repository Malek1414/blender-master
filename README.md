# Blender Master

Free, local AI generation inside Blender: images, PBR materials, 3D models, video and music,
made on your own computer instead of a paid cloud.

Blender Master is an open-source fork of [Scenario for Blender](https://github.com/scenario-labs/blender-plugin)
(GPL-3.0-or-later). The upstream extension is a polished Blender client for the paid Scenario
cloud. Blender Master keeps that client and adds a built-in **local server** that speaks the
same API, so every panel, the floating composer, the Studio view and the local MCP server for
agents work with free, open models.

## What is in this repository

| Folder | What it is | License |
|---|---|---|
| [`addon/`](addon/) | The Blender extension (`blender_master`), its 8,700+ tests and tools | GPL-3.0-or-later |
| [`addon/blender_master/local_server/`](addon/blender_master/local_server/) | The local server: a stdlib-only Python reimplementation of the API subset the extension uses, with ComfyUI and procedural engines | GPL-3.0-or-later |
| [`skills/`](skills/) | Agent skills for Blender, 3D, image, video and game-engine work (see [Skills](#skills)) | per folder |
| [`licenses/`](licenses/) | License texts of the imported material | |

## How it works

```
Blender (Blender Master extension)
   │  same REST calls the cloud client makes (models, quotes, jobs, assets, uploads)
   ▼
local server  http://127.0.0.1:8790/v1   ← starts inside Blender automatically
   │
   ├── ComfyUI (if running)  → SDXL / FLUX images, Hunyuan3D-2 meshes, Wan 2.2 video,
   │                           Wan 2.1 VACE scene-to-video, ACE-Step music
   └── procedural engine     → no GPU, no downloads: seamless textures, PBR maps, test meshes, tones
```

Every price quote is 0. Nothing leaves your computer unless you point the ComfyUI URL at
another machine you own, or switch the credential source back to the Scenario cloud.

## From Blender previs to a realistic shot

Block out a shot in Blender (simple shapes, [MPFB](https://extensions.blender.org/add-ons/mpfb/)
people, an animated camera), turn on **Depth pass** in Render Video and pick
**Local Scene to Video**. Blender renders exact camera depth, and Wan 2.1 VACE paints a
realistic clip that keeps your layout, camera move and timing. Guide:
[`addon/docs/PREVIS_TO_FILM.md`](addon/docs/PREVIS_TO_FILM.md). The tested ComfyUI setup,
model downloads and measured times: [`addon/docs/COMFYUI_RUNBOOK.md`](addon/docs/COMFYUI_RUNBOOK.md).

## Install

1. Build the extension ZIP: `cd addon && make build` (needs [uv](https://docs.astral.sh/uv/)).
   The ZIP lands in `addon/dist/blender_master-<version>.zip`.
2. In Blender 5.0 or later: Edit > Preferences > Get Extensions > Install from Disk, pick the ZIP.
3. Open Preferences > Add-ons > Blender Master. **Credentials** defaults to
   **Local (free, this computer)**. Press **Test connection**.
4. Optional, for real generations: install [ComfyUI](https://github.com/comfyanonymous/ComfyUI)
   and the open model files listed in [`addon/docs/LOCAL_SERVER.md`](addon/docs/LOCAL_SERVER.md),
   start it, and leave **Engine** on **Auto**.

The sidebar tab is **Blender Master** (N panel in the 3D viewport).

### Run the local server on its own

```
cd addon
python -m blender_master.local_server --port 8790 --backend auto --comfyui-url http://127.0.0.1:8188
```

Blender uses a server that already answers on the port instead of starting its own, so the
server can also run on a GPU box you own (forward the port over SSH or a VPN).

## Differences from upstream

- New extension id `blender_master` and name "Blender Master", as upstream's
  [TRADEMARKS.md](addon/TRADEMARKS.md) requires for modified builds. No Scenario logo.
- New default credential source **Local**. The three Scenario cloud sources (browser sign-in,
  API key, environment) still work for people who have a Scenario account.
- HTTPS stays mandatory for every remote host. Plain HTTP is accepted only for literal loopback
  origins (`127.0.0.1:<port>`), in the API client, the job store scope, result downloads and
  upload parts ([`endpoints.py`](addon/blender_master/core/api/endpoints.py)).
- No telemetry: usage data and feedback, which upstream sends to Scenario's relay, are disabled.
- Upstream's CI, release, website and fuzzing infrastructure is removed, with the tests that
  covered it.

## Skills

`skills/` collects agent skills (Claude Code, Codex, Cursor) for this kind of work:

- `skills/scenario-labs/` (MIT, from [scenario-labs/skills](https://github.com/scenario-labs/skills)):
  185 skills. `dcc/` (Blender, Maya, 3ds Max, ZBrush) and `game-engines/` (Godot, Unity, Unreal,
  Roblox) are tool-agnostic. The `scenario-*` skills call the hosted Scenario MCP.
- `skills/blender-plugin-dev/` (GPL-3.0, from the upstream plugin's `.agents/skills`): development
  workflow skills.
- `skills/seedance-2-5-video/`: a Seedance 2.5 video skill by Emmanuel de Maistre, copied from
  [edemaistre/scenario-seedance-2-5-video](https://github.com/edemaistre/scenario-seedance-2-5-video).
  That repository declares no license, so its author keeps all rights to it. It is included
  here with credit; it will be removed on the author's request.

## Credits

Blender Master exists because Scenario Inc. published Scenario for Blender under the GPL.
The upstream code is by Hervé Nivon, Emmanuel de Maistre and the Scenario team. This fork is not
affiliated with, sponsored or endorsed by Scenario Inc. "Scenario" is a trademark of Scenario Inc.
Blender is a registered trademark of the Blender Foundation; this project is not affiliated with
the Blender Foundation.

## License

GPL-3.0-or-later for `addon/`. See each `skills/` folder and `licenses/` for the skills.
