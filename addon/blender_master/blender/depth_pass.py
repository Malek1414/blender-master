# SPDX-FileCopyrightText: 2026 Blender Master contributors
# SPDX-License-Identifier: GPL-3.0-or-later
"""Render an exact depth pass from the scene camera instead of the scene's look.

Every object gets a temporary emission material that shows inverse depth (white
near, black far) over a black world, with colour management off, motion blur off
and the compositor and sequencer skipped. The range is measured once over the clip.
Everything is restored afterwards and the temporary datablocks are removed. Works
in background Blender too: it uses the render engine, not the viewport.
"""

import logging

import bpy
from mathutils import Vector

from ..core.scene import depth_range

log = logging.getLogger("blender_master.depth_pass")

MATERIAL = "Blender Master Depth"
WORLD = "Blender Master Depth World"


def engine():
    items = {i.identifier for i in bpy.types.RenderSettings.bl_rna.properties["engine"].enum_items}
    for name in ("BLENDER_EEVEE", "BLENDER_EEVEE_NEXT"):
        if name in items:
            return name
    return "CYCLES"


def _raw_view(view):
    items = {i.identifier for i in view.bl_rna.properties["view_transform"].enum_items}
    return "Raw" if "Raw" in items else "Standard"


GRID = (24, 14)  # rays across the frame for each sampled frame


def camera_depths(scene, camera, frames, grid=GRID):
    """Camera-space depths of the surfaces the camera sees, by ray casts across the frame.

    Only visible surfaces count, so a wall that runs past the camera does not pull the
    near limit to the lens. Rays that hit nothing see the sky, which renders black.
    """
    depths = []
    columns, rows = grid
    for frame in frames:
        scene.frame_set(frame)
        depsgraph = bpy.context.evaluated_depsgraph_get()
        evaluated = camera.evaluated_get(depsgraph)
        matrix = evaluated.matrix_world
        to_camera = matrix.inverted()
        data = evaluated.data
        corners = list(data.view_frame(scene=scene))  # top-right, bottom-right, bottom-left, top-left
        top_right, bottom_left = corners[0], corners[2]
        ortho = data.type == "ORTHO"
        origin_world = matrix.translation
        forward = (matrix.to_3x3() @ Vector((0.0, 0.0, -1.0))).normalized()
        for row in range(rows):
            v = row / (rows - 1)  # the frame's edges included
            for column in range(columns):
                u = column / (columns - 1)
                local = Vector(
                    (
                        bottom_left.x + (top_right.x - bottom_left.x) * u,
                        bottom_left.y + (top_right.y - bottom_left.y) * v,
                        top_right.z,
                    )
                )
                if ortho:
                    origin = matrix @ Vector((local.x, local.y, 0.0))
                    direction = forward
                else:
                    origin = origin_world
                    direction = (matrix @ local - origin_world).normalized()
                hit, location, *_ = scene.ray_cast(
                    depsgraph, origin, direction, distance=data.clip_end
                )
                if hit:
                    depths.append(-(to_camera @ location).z)
    return depths


def measure(scene, camera, start, end):
    """(near, far) for a clip of this camera; restores the current frame."""
    current = scene.frame_current
    try:
        depths = camera_depths(scene, camera, depth_range.sample_frames(start, end))
    finally:
        scene.frame_set(current)
    data = camera.data
    return depth_range.depth_range(depths, data.clip_start, data.clip_end)


def _material(near, far):
    a, b = depth_range.inverse_depth_weights(near, far)
    material = bpy.data.materials.new(MATERIAL)
    material.use_nodes = True
    tree = material.node_tree
    tree.nodes.clear()
    camera = tree.nodes.new("ShaderNodeCameraData")
    inverse = tree.nodes.new("ShaderNodeMath")
    inverse.operation = "DIVIDE"
    inverse.inputs[0].default_value = 1.0
    scaled = tree.nodes.new("ShaderNodeMath")
    scaled.operation = "MULTIPLY_ADD"
    scaled.use_clamp = True
    scaled.inputs[1].default_value = a
    scaled.inputs[2].default_value = b
    emission = tree.nodes.new("ShaderNodeEmission")
    emission.inputs["Strength"].default_value = 1.0
    output = tree.nodes.new("ShaderNodeOutputMaterial")
    tree.links.new(camera.outputs["View Z Depth"], inverse.inputs[1])
    tree.links.new(inverse.outputs[0], scaled.inputs[0])
    tree.links.new(scaled.outputs[0], emission.inputs["Color"])
    tree.links.new(emission.outputs[0], output.inputs["Surface"])
    return material


def _world():
    world = bpy.data.worlds.new(WORLD)
    world.use_nodes = True
    background = world.node_tree.nodes.get("Background")
    if background is not None:
        background.inputs["Color"].default_value = (0.0, 0.0, 0.0, 1.0)
        background.inputs["Strength"].default_value = 0.0
    else:
        world.color = (0.0, 0.0, 0.0)
    return world


class DepthPass:
    """While active, the scene renders inverse depth between `near` and `far`."""

    def __init__(self, scene, near, far):
        self.scene, self.near, self.far = scene, near, far
        self.saved = {}
        self.material = self.world = None

    def __enter__(self):
        scene, r = self.scene, self.scene.render
        view = scene.view_settings
        self.saved = {
            "engine": r.engine,
            "motion_blur": r.use_motion_blur,
            "compositing": r.use_compositing,
            "sequencer": r.use_sequencer,
            "freestyle": r.use_freestyle,
            "film_transparent": r.film_transparent,
            "view": (view.view_transform, view.look, view.exposure, view.gamma),
            "curve": view.use_curve_mapping,
            "world": scene.world,
            "overrides": [(layer, layer.material_override) for layer in scene.view_layers],
        }
        eevee = getattr(scene, "eevee", None)
        if eevee is not None and hasattr(eevee, "taa_render_samples"):
            self.saved["samples"] = eevee.taa_render_samples
        try:
            self.material = _material(self.near, self.far)
            self.world = _world()
            r.engine = engine()
            if eevee is not None and "samples" in self.saved:
                eevee.taa_render_samples = 8
            if r.engine == "CYCLES":
                self.saved["cycles_samples"] = scene.cycles.samples
                scene.cycles.samples = 8
            r.use_motion_blur = False
            r.use_compositing = False
            r.use_sequencer = False
            r.use_freestyle = False
            r.film_transparent = False
            view.view_transform = _raw_view(view)
            view.look = "None"
            view.exposure, view.gamma = 0.0, 1.0
            view.use_curve_mapping = False
            scene.world = self.world
            for layer in scene.view_layers:
                layer.material_override = self.material
        except BaseException:
            self.__exit__(None, None, None)
            raise
        return self

    def __exit__(self, *exc):
        scene, r = self.scene, self.scene.render
        saved = self.saved
        try:
            for layer, material in saved.get("overrides", ()):
                layer.material_override = material
            if "world" in saved:
                scene.world = saved["world"]
            if "view" in saved:
                view = scene.view_settings
                view.view_transform, view.look, view.exposure, view.gamma = saved["view"]
                view.use_curve_mapping = saved["curve"]
            if "engine" in saved:
                if "cycles_samples" in saved:
                    scene.cycles.samples = saved["cycles_samples"]
                r.engine = saved["engine"]
                r.use_motion_blur = saved["motion_blur"]
                r.use_compositing = saved["compositing"]
                r.use_sequencer = saved["sequencer"]
                r.use_freestyle = saved["freestyle"]
                r.film_transparent = saved["film_transparent"]
            if "samples" in saved:
                scene.eevee.taa_render_samples = saved["samples"]
        finally:
            if self.material is not None:
                bpy.data.materials.remove(self.material)
            if self.world is not None:
                bpy.data.worlds.remove(self.world)
            self.material = self.world = None
        return False


def render_runner(kind, context, scene):
    """Render with the render engine (no viewport needed): a still or the frame range."""
    bpy.ops.render.render(animation=(kind == "animation"), write_still=(kind == "still"))
