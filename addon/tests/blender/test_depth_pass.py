# SPDX-FileCopyrightText: 2026 Blender Master contributors
# SPDX-License-Identifier: GPL-3.0-or-later
"""Depth-pass captures: exact camera depth, one range per clip, everything restored."""

import tempfile
import unittest
from pathlib import Path

import bpy
from helpers import GPU_REASON, GPU_RENDERS, reset_scene, submodule


def _scene():
    scene = bpy.context.scene
    scene.frame_start, scene.frame_end = 1, 24
    bpy.ops.mesh.primitive_plane_add(size=20)
    bpy.ops.mesh.primitive_cube_add(location=(0, 0, 1))
    bpy.ops.object.camera_add(location=(0, -8, 1.5), rotation=(1.5, 0, 0))
    camera = bpy.context.object
    scene.camera = camera
    camera.keyframe_insert("location", frame=1)
    camera.location = (0, -4, 1.5)
    camera.keyframe_insert("location", frame=24)
    return scene, camera


class DepthPassTests(unittest.TestCase):
    def setUp(self):
        reset_scene()
        self.capture = submodule("blender.capture")
        self.depth = submodule("blender.depth_pass")
        self.tmp = Path(tempfile.mkdtemp(prefix="blender-master-depth-"))
        self.seen = []

    def runner(self, kind, context, scene):
        layer = scene.view_layers[0]
        self.seen.append(
            {
                "kind": kind,
                "engine": scene.render.engine,
                "override": layer.material_override.name if layer.material_override else None,
                "world": scene.world.name if scene.world else None,
                "view": scene.view_settings.view_transform,
                "camera": scene.camera.name if scene.camera else None,
                "sequencer": scene.render.use_sequencer,
            }
        )
        Path(bpy.path.abspath(scene.render.filepath)).write_bytes(b"x")

    def test_clip_renders_depth_through_the_camera_and_restores_the_scene(self):
        scene, camera = _scene()
        scene.render.engine = "CYCLES"
        transform = scene.view_settings.view_transform
        materials, worlds = len(bpy.data.materials), len(bpy.data.worlds)
        info = self.capture.capture_playblast(
            bpy.context,
            str(self.tmp / "clip.mp4"),
            source="VIEWPORT",  # a depth pass always looks through the camera
            width=320,
            height=180,
            runner=self.runner,
            depth=True,
        )
        seen = self.seen[0]
        self.assertEqual(seen["kind"], "animation")
        self.assertEqual(seen["engine"], self.depth.engine())
        self.assertEqual(seen["override"], self.depth.MATERIAL)
        self.assertEqual(seen["world"], self.depth.WORLD)
        self.assertIn(seen["view"], ("Raw", "Standard"))
        self.assertEqual(seen["camera"], camera.name)
        self.assertFalse(seen["sequencer"])
        near, far = info["depth_range"]
        # the camera dollies from 8 m to 4 m off a 2 m cube on a 20 m plane
        self.assertLess(near, 3.5)
        self.assertGreater(far, 10)
        self.assertEqual(scene.render.engine, "CYCLES")
        self.assertEqual(scene.view_settings.view_transform, transform)
        self.assertIsNone(scene.view_layers[0].material_override)
        self.assertEqual((len(bpy.data.materials), len(bpy.data.worlds)), (materials, worlds))
        self.assertEqual(scene.frame_current, 1)

    def test_depth_needs_a_camera(self):
        bpy.ops.mesh.primitive_cube_add()
        with self.assertRaises(RuntimeError):
            self.capture.capture_still(
                bpy.context, str(self.tmp / "x.png"), runner=self.runner, depth=True
            )
        self.assertEqual(
            self.capture.unavailable_reason(bpy.context, "CAMERA_CLIP", depth=True),
            "Add a camera to capture a depth pass",
        )

    def test_a_failed_render_still_restores_the_scene(self):
        scene, _ = _scene()
        engine = scene.render.engine

        def broken(kind, context, scene):
            raise RuntimeError("render failed")

        with self.assertRaises(RuntimeError):
            self.capture.capture_still(
                bpy.context, str(self.tmp / "x.png"), source="CAMERA", runner=broken, depth=True
            )
        self.assertEqual(scene.render.engine, engine)
        self.assertIsNone(bpy.data.materials.get(self.depth.MATERIAL))
        self.assertIsNone(scene.view_layers[0].material_override)

    @unittest.skipUnless(GPU_RENDERS, GPU_REASON)
    def test_a_real_depth_still_is_white_near_and_black_sky(self):
        _scene()
        path = self.capture.capture_still(
            bpy.context, str(self.tmp / "depth.png"), source="CAMERA", width=160, height=90,
            depth=True,
        )  # fmt: skip
        image = bpy.data.images.load(path)
        try:
            width, height = image.size
            pixels = list(image.pixels)

            def value(x, y):
                return pixels[(y * width + x) * 4]

            ground, cube, sky = value(width // 2, 1), value(width // 2, height // 2), value(
                width // 2, height - 2
            )  # pixel rows start at the bottom
            self.assertLess(sky, 0.05)  # nothing there: black
            self.assertGreater(cube, 0.3)
            self.assertGreater(ground, cube)  # the street at the bottom edge is nearest
        finally:
            bpy.data.images.remove(image)
