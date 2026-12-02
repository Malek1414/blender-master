# SPDX-FileCopyrightText: 2026 Scenario Inc.
# SPDX-License-Identifier: GPL-3.0-or-later
"""Scene-level property groups: one lane state per generation lane, schema-driven parameter values."""

import time

import bpy
from bpy.props import (
    BoolProperty,
    CollectionProperty,
    EnumProperty,
    FloatProperty,
    IntProperty,
    PointerProperty,
    StringProperty,
)

from ..core.api.catalog import EDIT3D_TASKS
from ..core.scene import blockout as blockout_core
from ..core.scene import panorama_contract
from . import runtime

# Lane tabs. Edit 3D lives under the 3D tab (its "Edit" mode); Jobs, Generations and Agents are panels, not tabs.
# A saved blend stores the tab as its item index, so new tabs are appended: never insert or reorder.
LANE_ITEMS = [
    ("image", "Image", "Text and reference images to images"),
    ("video", "Video", "Text, images or a Blender playblast to video"),
    (
        "3d",
        "3D",
        "Text or images to 3D models; Edit mode runs Scenario's 3D tools on the selected mesh",
    ),
    ("material", "Materials", "Seamless textures and PBR materials"),
    ("audio", "Audio", "Speech, music and sound effects; results can go on the sequencer"),
    (
        "render_image",
        "Render Image",
        "Render the viewport or the camera view as a finished still: capture + optional style images + look prompt",
    ),
    (
        "render_video",
        "Render Video",
        "Render a playblast of the timeline as a finished clip: captured video + optional images + look prompt",
    ),
    (
        "blockout",
        "Blockout",
        "Prompt to Blockout: design a greybox of a whole scene from a description, then refine or replace it with generated 3D assets",
    ),
    ("panorama", "Environment", "360 panoramas and HDRIs for the scene World"),
]
TAB_ICON = {
    "image": "image",
    "video": "video",
    "3d": "3d",
    "material": "image",
    "audio": "audio",
    "render_image": "image",
    "render_video": "video",
    "blockout": "3d",
    "panorama": "image",
}
# Every lane a request can be built for (the tabs plus edit3d, reached through the 3D tab's Edit mode).
GENERATION_LANES = (
    "image",
    "video",
    "3d",
    "material",
    "audio",
    "render_image",
    "render_video",
    "edit3d",
    "panorama",
)
LANE_ATTR = {
    "image": "image",
    "video": "video",
    "3d": "three_d",
    "material": "material",
    "audio": "audio",
    "render_image": "render_image",
    "render_video": "render_video",
    "edit3d": "edit3d",
    "panorama": "panorama",
}
ATTR_LANE = {attr: lane for lane, attr in LANE_ATTR.items()}
REFERENCE_SOURCES = [
    ("FILE", "File", "An image, video, audio or 3D file on disk"),
    (
        "VIEWPORT",
        "Viewport still",
        "Capture the active 3D viewport as an image when you choose Upload reference",
    ),
    (
        "CAMERA",
        "Camera still",
        "Render the scene camera view as an image when you choose Upload reference",
    ),
    (
        "VIEWPORT_CLIP",
        "Viewport clip",
        "Playblast the active viewport over the timeline when you choose Upload reference",
    ),
    (
        "CAMERA_CLIP",
        "Camera clip",
        "Playblast the scene camera over the timeline when you choose Upload reference",
    ),
    ("RENDER", "Render Result", "The latest render result"),
    ("ASSET", "Scenario asset", "An asset already in your Scenario project"),
    (
        "MESH",
        "Selected mesh",
        "Export the selected mesh objects as GLB when you choose Upload reference",
    ),
]
CAPTURE_SOURCES = ("VIEWPORT", "CAMERA", "VIEWPORT_CLIP", "CAMERA_CLIP")
CLIP_SOURCES = ("VIEWPORT_CLIP", "CAMERA_CLIP")
ADDABLE_SOURCES = [
    item for item in REFERENCE_SOURCES if item[0] not in ("ASSET", "MESH")
]  # asset ids come from the MCP tools, the mesh from the selection
# The sources that make sense for a file input, by its kind. A 3D input (a character mesh) takes the selected scene
# mesh or an uploaded model, never an image capture; an image input takes stills, a video input takes clips.
_SOURCES_BY_KIND = {
    "3d": ("FILE",),  # the selection has its own explicit upload control
    "image": ("FILE", "RENDER", "VIEWPORT", "CAMERA"),
    "video": ("FILE", "VIEWPORT_CLIP", "CAMERA_CLIP"),
    "audio": ("FILE",),
}


def addable_sources_for(kind):
    """Reference sources offered for a file input of this kind, as (id, label, description) tuples."""
    wanted = _SOURCES_BY_KIND.get((kind or "image").lower(), _SOURCES_BY_KIND["image"])
    by_id = {item[0]: item for item in REFERENCE_SOURCES}
    return [by_id[s] for s in wanted if s in by_id]


EDIT3D_TASK_ITEMS = [
    (task_id, label, description) for task_id, label, description, _models in EDIT3D_TASKS
]
THREE_D_MODES = [
    ("TEXT", "Text", "Describe the object"),
    ("IMAGE", "Image", "One reference image"),
    ("MULTI", "Multi-view", "Several views of the same object"),
    ("EDIT", "Edit", "Remesh, retexture, unwrap, rig, animate or split the selected mesh"),
]
# Environment modes, each listing only its verified panorama contract models. A
# saved blend stores the mode and size as item indexes: append, never reorder; the
# size a new scene starts at is the contract's default, not the first item.
PANORAMA_MODES = [
    (mode, panorama_contract.MODE_LABELS[mode], panorama_contract.MODE_DESCRIPTIONS[mode])
    for mode in panorama_contract.PANORAMA_MODES
]
PANORAMA_SIZES = [
    (f"{width}x{height}", f"{width} x {height}", f"A {width} x {height} pixel 2:1 panorama")
    for width, height in panorama_contract.SIZE_PRESETS
]
PANORAMA_DEFAULT_SIZE = "{}x{}".format(*panorama_contract.DEFAULT_SIZE)


def panorama_size(scene):
    """The chosen 2:1 size preset as (width, height)."""
    width, height = scene.scenario.panorama_size.split("x")
    return int(width), int(height)


_T0 = time.monotonic()
_lane_items_cache = []


def clock():
    """Seconds since the add-on loaded. Blender FloatProperty is 32-bit: an epoch timestamp (1.8e9) would round to
    the nearest 128 s and make debounce comparisons fail at random, so timers stored on properties use this small clock."""
    return time.monotonic() - _T0


def mark_estimate_dirty(lane_state):
    lane_state.estimate_state = "PENDING"
    lane_state.estimate_dirty_at = clock()
    lane_state.estimate_key = ""  # a quote already in flight belongs to the previous form


def lane_of(lane_state):
    """Lane name derived from where the state lives on the scene, so drawing never has to write it."""
    try:
        path = lane_state.path_from_id()
    except (ValueError, AttributeError):
        return lane_state.lane or "image"
    attr = path.rsplit(".", 1)[-1]
    return ATTR_LANE.get(attr, lane_state.lane or "image")


def effective_lane(scene, lane=None):
    """The lane whose form `lane` (default: the visible tab) prices and submits.

    The 3D tab in Edit mode drives the edit3d lane. The pricing pump, the sidebar and Settings
    forms, the composer and the Generate operator share this rule.
    """
    lane = scene.scenario.lane if lane is None else lane
    if lane == "3d" and scene.scenario.three_d_mode == "EDIT":
        return "edit3d"
    return lane


def form_tab(lane):
    """The tab that shows `lane`'s form: the inverse of effective_lane (Edit 3D is the 3D tab)."""
    return "3d" if lane == "edit3d" else lane


def active_lane(scene):
    """The lane the visible form builds requests for: the 3D tab in Edit mode drives the edit3d lane."""
    return effective_lane(scene)


def _lane_items(self, context):
    """Lane tabs with Scenario's modality icons when the icon set is loaded (kept alive in a module list for Blender)."""
    global _lane_items_cache
    try:
        from . import icons

        icon_for = icons.icon
    except ImportError:
        icon_for = None
    items = []
    for index, (ident, name, desc) in enumerate(LANE_ITEMS):
        value = icon_for(TAB_ICON.get(ident, "image")) if icon_for else 0
        items.append((ident, name, desc, value, index) if value else (ident, name, desc))
    if items != _lane_items_cache:
        _lane_items_cache = items
    return _lane_items_cache


def _param_items(self, context):
    key = ("param", self.model_id, self.name)
    cached = runtime.state.enum_cache.get(key)
    if cached:
        return cached
    # Cache miss: the params were restored from a saved .blend before sync_params re-ran, so the in-memory enum cache
    # is empty and the dropdown would show "Loading..." forever. Rebuild the choices from the schema on the spot
    # (draw-safe: it reads the record and writes only the plain enum-cache dict, never ID data).
    from . import generation

    schema = generation.schema_for(self.model_id)
    spec = schema.by_name(self.name) if schema is not None else None
    if spec is not None and not spec.allowed_values:
        from ..core.api.catalog import choice_items

        if options := choice_items(self.model_id, self.name):
            runtime.set_enum_items(key, options)
            return runtime.state.enum_cache[key]
    if spec is not None and spec.allowed_values and spec.ptype != "string_array":
        options = [
            (str(v), spec.label_for(v), spec.description)
            for v in spec.allowed_values
            if str(v) != ""
        ]
        if options:
            runtime.set_enum_items(key, options)
            return runtime.state.enum_cache[key]
    return runtime.enum_items(key)


def _find_lane_state(context, lane, item=None):
    """The lane state an edited form item belongs to: its own scene, else the context's.

    A default applied to another scene's form must not reprice the visible one.
    """
    scene = getattr(item, "id_data", None)
    if not isinstance(scene, bpy.types.Scene):
        scene = getattr(context, "scene", None) or bpy.context.scene
    if scene is None or not lane:
        return None
    return scene.scenario.lane_state(lane)


def clamp_param(item, assign=setattr):
    """Keep both numeric fields inside the item's schema range."""
    if not item.has_range:
        return
    if item.float_value < item.fmin:
        assign(item, "float_value", item.fmin)
    elif item.float_value > item.fmax:
        assign(item, "float_value", item.fmax)
    if item.int_value < int(item.fmin):
        assign(item, "int_value", int(item.fmin))
    elif item.int_value > int(item.fmax):
        assign(item, "int_value", int(item.fmax))


def _on_param_update(self, context):
    clamp_param(self)
    if self.follows_scene:
        self.follows_scene = False  # an edit makes the value the user's own
    lane_state = _find_lane_state(context, self.lane, self)
    if lane_state is not None:
        mark_estimate_dirty(lane_state)
    if self.name == "duration":
        from . import generation

        generation.sync_shot_duration(getattr(context, "scene", None) or bpy.context.scene)


class ScenarioParamValue(bpy.types.PropertyGroup):
    name: StringProperty()
    model_id: StringProperty()
    lane: StringProperty()
    ptype: StringProperty()
    label: StringProperty()
    str_value: StringProperty(update=_on_param_update)
    int_value: IntProperty(update=_on_param_update)
    float_value: FloatProperty(update=_on_param_update, precision=3)
    bool_value: BoolProperty(update=_on_param_update)
    enum_value: EnumProperty(items=_param_items, update=_on_param_update)
    multi_value: StringProperty(description="Comma separated selection for list parameters")
    enabled: BoolProperty(default=True, update=_on_param_update)
    fmin: FloatProperty(default=-1e9)
    fmax: FloatProperty(default=1e9)
    has_range: BoolProperty(default=False)
    follows_scene: BoolProperty(
        default=False,
        description="The value was set from the scene (a music length) and follows it until edited",
    )


# The RNA default of every LoRA strength field (the form's and the picker's), which
# Blender's Reset to Default Value (Backspace over the field) assigns. No base
# declares it: each update replaces it with the LoRA's starting strength instead
# of a 0.0 that would switch the LoRA off. A power of two, so 32-bit storage keeps
# it exact.
STRENGTH_RESET = -(2.0**100)


def _reset_strength(lane_state, item):
    """The strength a reset LoRA gets: the start a newly chosen one gets in the picker.

    That is the LoRA's own declared strength, otherwise the Scenario web app's
    default, within its base's declared range (trained_models.lora_strength).
    Before the base is described, the update bounds it to the range the item kept.
    """
    from ..core.api import trained_offers
    from . import trained_models

    if lane_state is not None:
        strength = trained_models.lora_strength(lane_state.model_id, item.model_id)
        if strength is not None:
            return strength.initial
    return trained_offers.starting_strength(runtime.state.trained_records.get(item.model_id))


def _on_trained_update(self, context):
    if self.has_scale:
        if self.scale == STRENGTH_RESET:
            # This assignment runs the callback once more, which bounds it and reprices.
            self.scale = _reset_strength(_find_lane_state(context, self.lane, self), self)
            return
        value = min(max(self.scale, self.fmin), self.fmax)
        if value != self.scale:
            self.scale = value  # this assignment runs the callback once more, within bounds
            return
    lane_state = _find_lane_state(context, self.lane, self)
    if lane_state is not None:
        mark_estimate_dirty(lane_state)


class ScenarioTrainedSlot(bpy.types.PropertyGroup):
    """One trained model chosen for a lane's base model (#97).

    Only its identity and strength are saved; the routing is derived again from
    the base's REST schema at every request, and the quote reads it fresh.
    """

    model_id: StringProperty()
    name: StringProperty()
    kind: StringProperty(description="lora or composition")
    lane: StringProperty()
    scale: FloatProperty(
        name="Strength",
        description="LoRA strength, within the range the base model declares",
        default=STRENGTH_RESET,
        precision=2,
        step=5,
        update=_on_trained_update,
    )
    has_scale: BoolProperty(default=False)
    fmin: FloatProperty(default=0.0)
    fmax: FloatProperty(default=0.0)


class ScenarioReference(bpy.types.PropertyGroup):
    param_name: StringProperty()
    source: EnumProperty(items=REFERENCE_SOURCES, default="FILE")
    filepath: StringProperty(subtype="FILE_PATH")
    asset_id: StringProperty()
    label: StringProperty()


def _model_items(self, context):
    return runtime.enum_items(("models", lane_of(self)))


def _on_model_change(self, context):
    from . import generation

    if self.model_id and self.model_id != "NONE":
        self.model_key = self.model_id
    generation.on_model_changed(context, self)


def _on_prompt_update(self, context):
    mark_estimate_dirty(self)


def _on_first_frame_path(self, context):
    mark_estimate_dirty(self)
    from .reference_uploads import note_chosen_file

    # The user's choice here lets local MCP upload this file (an agent's change does not).
    note_chosen_file(self.first_frame_path)


def _on_match_timeline(self, context):
    mark_estimate_dirty(self)
    from . import generation

    generation.sync_shot_duration(getattr(context, "scene", None) or bpy.context.scene)


def _on_mode_change(self, context):
    from . import generation

    if self.three_d_mode == "EDIT":
        generation.refresh_edit3d_models(context)
    else:
        generation.refresh_3d_models(context)


def _on_task_change(self, context):
    from . import generation

    generation.refresh_edit3d_models(context)


def _on_panorama_mode_change(self, context):
    from . import generation

    mark_estimate_dirty(self.panorama)
    generation.refresh_panorama_models(context)


def _on_panorama_size_change(self, context):
    mark_estimate_dirty(self.panorama)


class ScenarioLaneState(bpy.types.PropertyGroup):
    lane: StringProperty()
    model_id: EnumProperty(name="Model", items=_model_items, update=_on_model_change)
    model_key: StringProperty(
        description="Chosen model id, the source of truth that survives catalog changes"
    )
    prompt: StringProperty(name="Prompt", description="What to generate", update=_on_prompt_update)
    prompt_rows: IntProperty(
        name="Prompt height",
        description="Drag to make the prompt box taller",
        default=1,
        min=1,
        max=8,
    )
    params: CollectionProperty(type=ScenarioParamValue)
    references: CollectionProperty(type=ScenarioReference)
    trained: CollectionProperty(type=ScenarioTrainedSlot)
    estimate_state: EnumProperty(
        items=[
            ("IDLE", "Idle", ""),
            ("PENDING", "Pending", ""),
            ("READY", "Ready", ""),
            ("ERROR", "Error", ""),
            ("UNAVAILABLE", "Unavailable", ""),
        ],
        default="IDLE",
    )
    estimate_cu: FloatProperty(default=-1.0)
    estimate_dirty_at: FloatProperty(default=0.0)
    estimate_key: StringProperty()
    estimate_error: StringProperty()
    estimate_partial: BoolProperty(
        default=False, description="The quote excludes references that are not uploaded yet"
    )
    last_error: StringProperty()
    match_timeline: BoolProperty(
        name="Match timeline",
        default=True,
        description="Link model and camera-path duration settings; uploaded clips remain unchanged",
        update=_on_match_timeline,
    )
    force_solid: BoolProperty(
        name="Grey clay capture",
        default=False,
        description="Capture with solid single-colour shading so the model reads shapes and motion, not materials",
    )
    depth_pass: BoolProperty(
        name="Depth pass",
        default=False,
        description=(
            "Capture exact depth from the scene camera (white near, black far) instead of the "
            "look. The video model then paints a realistic shot that keeps your layout, camera "
            "and motion. Best with Local Scene to Video"
        ),
        update=_on_prompt_update,
    )
    capture_source: EnumProperty(
        name="Source",
        items=[
            ("VIEWPORT", "Viewport", "The active 3D viewport, as you see it"),
            ("CAMERA", "Scene camera", "The scene camera view"),
        ],
        default="CAMERA",
        update=_on_prompt_update,
    )
    # Render lanes
    spark_enabled: BoolProperty(
        name="Write the look with Prompt Spark",
        default=True,
        description="Request a separate look price from uploaded images; approve it before pricing the render, or turn this off for the photoreal default",
        update=_on_prompt_update,
    )
    spark_look: StringProperty(description="The look Prompt Spark wrote for the last generation")
    render_style_open: BoolProperty(
        name="Rendering Style",
        default=True,
        description="Show the look, style images and first frame",
    )
    first_frame_path: StringProperty(
        name="First frame",
        description="Choose an image to upload as the first frame of the video",
        subtype="FILE_PATH",
        update=_on_first_frame_path,
    )
    use_first_frame: BoolProperty(
        name="Use as first frame",
        default=True,
        description="Include the chosen uploaded image as the video first frame",
        update=_on_prompt_update,
    )
    # Edit 3D
    source_object: StringProperty(description="Name of the mesh object sent to the 3D tool")
    concept_path: StringProperty()  # kept for scenes saved with 0.5.x
    concept_job: StringProperty()


class ScenarioSceneProps(bpy.types.PropertyGroup):
    lane: EnumProperty(name="Lane", items=_lane_items)
    three_d_mode: EnumProperty(
        name="Input", items=THREE_D_MODES, default="TEXT", update=_on_mode_change
    )
    edit3d_task: EnumProperty(
        name="Task", items=EDIT3D_TASK_ITEMS, default="RETEXTURE", update=_on_task_change
    )
    image: PointerProperty(type=ScenarioLaneState)
    video: PointerProperty(type=ScenarioLaneState)
    three_d: PointerProperty(type=ScenarioLaneState)
    material: PointerProperty(type=ScenarioLaneState)
    audio: PointerProperty(type=ScenarioLaneState)
    render_image: PointerProperty(type=ScenarioLaneState)
    render_video: PointerProperty(type=ScenarioLaneState)
    edit3d: PointerProperty(type=ScenarioLaneState)
    panorama: PointerProperty(type=ScenarioLaneState)
    panorama_mode: EnumProperty(
        name="Mode", items=PANORAMA_MODES, default="GENERATE", update=_on_panorama_mode_change
    )
    panorama_size: EnumProperty(
        name="Size",
        items=PANORAMA_SIZES,
        default=PANORAMA_DEFAULT_SIZE,
        description="The 2:1 output size; free sizes are not offered",
        update=_on_panorama_size_change,
    )
    retexture_keep_head: BoolProperty(
        name="Keep the head's texture",
        default=True,
        description=(
            "On a mesh that reads as a standing character, Replace textures paints its "
            "original texture back on the head, so the face stays as it was. Faces selected "
            "in Edit Mode are kept instead"
        ),
    )
    show_cloud_history: BoolProperty(
        name="Cloud history",
        default=True,
        description="List the project's generations made elsewhere (web app, agents, other machines)",
    )

    def lane_state(self, lane=None):
        lane = lane or self.lane
        attr = LANE_ATTR.get(lane)
        if attr is None:
            return None
        return getattr(self, attr)


def _blockout_image_chosen(self, context):
    from .reference_uploads import note_chosen_file

    note_chosen_file(self.image_path)
    # An uploaded asset belongs to the file it came from; another choice needs a new upload.
    self.image_asset_id = ""
    self.image_scope = ""


class ScenarioBlockoutProps(bpy.types.PropertyGroup):
    prompt: StringProperty(
        name="Scene",
        description="Describe the scene to block out, e.g. 'a medieval market square: a central well, a stone gate, stalls around the edge, a watchtower'",
    )
    density: EnumProperty(
        name="Density",
        items=[(k, label, desc) for k, label, desc, _range in blockout_core.DENSITIES],
        default=blockout_core.DEFAULT_DENSITY,
        description="How many primitives the plan uses: more means finer, more recognisable detail",
    )
    tier: EnumProperty(
        name="Model",
        items=blockout_core.TIERS,
        default=blockout_core.DEFAULT_TIER,
        description="Which Scenario LLM designs the plan; the price is on the Generate button",
    )
    dress_scene: BoolProperty(
        name="Colours, camera and light",
        default=True,
        description="Give each group its own colour and material, and add a camera framing the blockout and a sun light when the scene has none. Your own cameras and lights are never moved",
    )
    image_path: StringProperty(
        name="Reference image",
        subtype="FILE_PATH",
        description="Optional picture or concept to block out; upload it before getting the price",
        update=_blockout_image_chosen,
    )
    image_asset_id: StringProperty(
        description="The uploaded reference image asset (internal)", options={"HIDDEN"}
    )
    image_scope: StringProperty(
        description="The connection the reference image was uploaded with (internal)",
        options={"HIDDEN"},
    )
    refine: StringProperty(
        name="Refine",
        description="A change to apply to the current blockout, e.g. 'add a second floor', 'make the tower taller', 'more stalls on the left'",
    )
    plan_json: StringProperty(description="The current blockout plan as JSON (internal)")
    built_collection: PointerProperty(type=bpy.types.Collection, options={"HIDDEN"})


CLASSES = (
    ScenarioParamValue,
    ScenarioTrainedSlot,
    ScenarioReference,
    ScenarioLaneState,
    ScenarioSceneProps,
    ScenarioBlockoutProps,
)


def register():
    for cls in CLASSES:
        bpy.utils.register_class(cls)
    bpy.types.Scene.scenario = PointerProperty(type=ScenarioSceneProps)
    bpy.types.Scene.scenario_blockout = PointerProperty(type=ScenarioBlockoutProps)


def unregister():
    del bpy.types.Scene.scenario_blockout
    del bpy.types.Scene.scenario
    for cls in reversed(CLASSES):
        bpy.utils.unregister_class(cls)
