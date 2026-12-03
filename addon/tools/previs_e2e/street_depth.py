# SPDX-FileCopyrightText: 2026 Blender Master contributors
# SPDX-License-Identifier: GPL-3.0-or-later
"""Build a street previs in background Blender and render its depth clip.

Usage, from addon/:
    blender --background --factory-startup \
      --python tools/previs_e2e/street_depth.py -- <out_dir> <addon_dir>

Writes <out_dir>/street_depth.mp4 (2 s, 24 fps, 832x464) and street_depth_mid.png.
See docs/COMFYUI_RUNBOOK.md.
"""

import sys
from pathlib import Path

import bpy

ARGS = sys.argv[sys.argv.index("--") + 1 :]
OUT = Path(ARGS[0])
sys.path.insert(0, ARGS[1])

from blender_master.blender import capture  # noqa: E402

BLOCKS = [(4, 9), (5, 12), (4, 8), (6, 14), (5, 10), (4, 11)]  # (depth, height) in metres


def build():
    bpy.ops.wm.read_factory_settings(use_empty=True)
    scene = bpy.context.scene
    scene.render.fps = 24
    scene.frame_start, scene.frame_end = 1, 48
    scene.render.resolution_x, scene.render.resolution_y = 832, 464
    bpy.ops.mesh.primitive_plane_add(size=80)
    for side in (-1, 1):
        y = -2.0
        for depth, height in BLOCKS:
            location = (side * 6.5, y + depth / 2, height / 2)
            bpy.ops.mesh.primitive_cube_add(
                location=location, scale=(2.5, depth / 2 - 0.1, height / 2)
            )
            y += depth
    # A 1.75 m person: legs, body, head.
    bpy.ops.mesh.primitive_cylinder_add(radius=0.22, depth=0.91, location=(0.4, 6, 0.45))
    bpy.ops.mesh.primitive_cylinder_add(radius=0.25, depth=0.62, location=(0.4, 6, 1.2))
    bpy.ops.mesh.primitive_uv_sphere_add(radius=0.12, location=(0.4, 6, 1.64))
    bpy.ops.object.shade_smooth()
    # A 35 mm camera at eye height dollying in 6.5 m over 2 seconds.
    bpy.ops.object.camera_add(location=(0, -6, 1.6), rotation=(1.53, 0, 0))
    camera = bpy.context.object
    camera.data.lens = 35
    scene.camera = camera
    camera.keyframe_insert("location", frame=1)
    camera.location = (0, 0.5, 1.6)
    camera.keyframe_insert("location", frame=48)
    return scene


def main():
    OUT.mkdir(parents=True, exist_ok=True)
    scene = build()
    info = capture.capture_playblast(
        bpy.context, OUT / "street_depth.mp4", source="CAMERA", width=832, height=464, depth=True
    )
    scene.frame_set(24)
    capture.capture_still(
        bpy.context,
        OUT / "street_depth_mid.png",
        source="CAMERA",
        width=832,
        height=464,
        depth=True,
    )
    print("DEPTH", info)


main()
