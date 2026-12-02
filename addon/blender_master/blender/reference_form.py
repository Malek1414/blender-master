# SPDX-FileCopyrightText: 2026 Scenario Inc.
# SPDX-License-Identifier: GPL-3.0-or-later
"""Typed reference upload controls with guarded main-thread attachment."""

import hashlib
import json
import textwrap
import uuid
from dataclasses import asdict, dataclass
from pathlib import Path

import bpy
from bpy.app.handlers import persistent
from bpy.props import EnumProperty, IntProperty, StringProperty

from ..core.api.errors import ScenarioError
from ..core.jobs.upload_store import UploadState
from ..core.jobs.uploads import UploadRecoveryAction
from . import file_state, panorama_lane, props, runtime

_MARKER = "_scenario_reference_upload"
_SCOPE = "_scenario_reference_scope"
_REQUEST = "_scenario_reference_request"
_ASSET = "_scenario_reference_asset"
_KIND = "_scenario_reference_kind"
# Provenance of a slot handed from a saved result; never an authorization.
_RESULT = "_scenario_reference_result"
_KINDS = {"image", "audio", "video", "3d"}
RENDER_ROLE = "_scenario_render_role"
WORKFLOW_LANE = "workflow"  # Saved-upload dialogs for the loaded workflow form.


def scope_key(scope):
    return hashlib.sha256(json.dumps(asdict(scope), sort_keys=True).encode()).hexdigest()


def reference_values(ref):
    return ref.param_name, ref.source, ref.filepath, ref.asset_id


def input_kind(lane, param_name):
    from . import generation

    schema = generation.schema_for(lane.model_id)
    spec = schema.by_name(param_name) if schema is not None else None
    kind = (spec.kind or "image").lower() if spec is not None and spec.is_file else None
    return kind if kind in _KINDS else None


def _kind_matches(lane, param_name, expected):
    """None means the schema is unavailable, not that the input changed."""
    from . import generation

    if generation.schema_for(lane.model_id) is None:
        return None
    return input_kind(lane, param_name) == expected


def _lane(scene, name):
    if name not in props.GENERATION_LANES:
        raise ScenarioError(0, "Choose a generation form for this reference")
    return scene.scenario.lane_state(name)


def _destination_key(scene, name, param_name=""):
    if name == WORKFLOW_LANE:
        from . import workflow_uploads

        return workflow_uploads.destination(scene, param_name)
    lane = _lane(scene, name)
    value = (scene.as_pointer(), name, lane.model_id, _form_snapshot(lane))
    return hashlib.sha256(json.dumps(value).encode()).hexdigest()


def _upload_sources(kind):
    return {
        "image": {"FILE", "VIEWPORT", "CAMERA", "RENDER"},
        "video": {"FILE", "VIEWPORT_CLIP", "CAMERA_CLIP"},
        "3d": {"FILE", "MESH"},
    }.get(kind, {"FILE"})


def _binding(owner, ref):
    """Copied ID properties do not transfer ownership of an in-flight upload."""
    if owner is not None:
        binding = owner.forms.get(ref.get(_MARKER))
        try:
            # RNA wrappers need equality, not Python object identity.
            if binding is not None and binding.scene == ref.id_data and binding.reference == ref:
                return binding
        except (ReferenceError, RuntimeError):
            return None
    return None


def _release_binding(owner, token, binding):
    if binding.error:
        owner.form_errors.append(binding.error)
    owner.forms.pop(token, None)


def _form_snapshot(lane):
    # The pump may publish a request ID while staging finishes. It is progress
    # metadata, not a change to the selected source, scope or upload identity.
    return tuple(
        (
            ref.as_pointer(),
            reference_values(ref),
            ref.get(_MARKER),
            ref.get(_SCOPE),
            ref.get(_ASSET),
            ref.get(_KIND),
            ref.get(RENDER_ROLE),
            ref.get(_RESULT),
            *(ref.get(marker) for marker in panorama_lane.MARKERS),
        )
        for ref in lane.references
    )


@dataclass(frozen=True)
class AttachmentApproval:
    identifier: str
    record: object
    origin: object
    scene: object
    scene_name: str
    model_id: str
    model_label: str
    param_name: str
    input_label: str
    reference: object
    reference_label: str
    form: tuple
    lane_name: str


def _owner(context_id):
    owner = runtime.ensure_reference_uploads()
    if runtime.state.job_context_id != context_id:
        raise ScenarioError(0, "The connection changed; inspect saved uploads again")
    return owner


def prepare_attachment(
    context,
    context_id,
    request_id,
    revision,
    index,
    param_name,
    *,
    lane_name="image",
    destination_key="",
):
    from . import generation

    if lane_name == WORKFLOW_LANE:
        from . import workflow_uploads

        return workflow_uploads.prepare_saved(
            context,
            context_id,
            request_id,
            revision,
            param_name,
            destination_key=destination_key,
        )
    lane = _lane(context.scene, lane_name)
    if destination_key and destination_key != _destination_key(context.scene, lane_name):
        raise ScenarioError(0, "The destination changed; open saved uploads from the form again")
    owner = _owner(context_id)
    if len(owner.attachments) >= 128:
        raise ScenarioError(0, "Close an existing attachment confirmation before opening another")
    record = owner.session.inspect_upload(request_id)
    if (
        record is None
        or record.revision != revision
        or record.state != UploadState.IMPORTED
        or record.intent.kind not in _KINDS
    ):
        raise ScenarioError(0, "Choose a current imported reference upload")
    ref = None
    if index >= 0:
        if index >= len(lane.references):
            raise ScenarioError(0, "The selected reference no longer exists")
        ref = lane.references[index]
        param_name = ref.param_name
    schema = generation.schema_for(lane.model_id)
    if schema is None:
        raise ScenarioError(0, "Model not loaded yet; review the saved upload after loading")
    spec = schema.by_name(param_name) if schema is not None else None
    if input_kind(lane, param_name) != record.intent.kind:
        raise ScenarioError(0, "Choose a matching input type for this saved upload")
    if panorama_lane.is_panorama_input(lane, param_name):
        # A saved upload's pixels were never checked as a 2:1 panorama.
        raise ScenarioError(0, "Upload a 2:1 panorama file or choose Use saved panorama")
    matching = [item for item in lane.references if item.param_name == param_name]
    if ref is None and spec.ptype == "file" and matching:
        if len(matching) != 1:
            raise ScenarioError(0, "Choose the specific reference slot to replace")
        ref = matching[0]
    if ref is None and spec.max_length and len(matching) >= spec.max_length:
        raise ScenarioError(0, "This input is full; choose a reference slot to replace")
    bpy.context.view_layer.update()
    approval = AttachmentApproval(
        uuid.uuid4().hex,
        record,
        owner.session.capture(context.scene),
        context.scene,
        context.scene.name,
        lane.model_id,
        runtime.state.records[lane.model_id].name,
        param_name,
        spec.label,
        ref,
        (ref.label or Path(ref.filepath).name or ref.source)
        if ref is not None
        else "New reference",
        _form_snapshot(lane),
        lane_name,
    )
    owner.attachments[approval.identifier] = approval
    return owner, approval


def apply_attachment(context_id, identifier):
    owner = _owner(context_id)
    approval = owner.attachments.pop(identifier, None)
    if approval is None:
        raise ScenarioError(0, "Review this saved upload and destination again")
    if owner.session.inspect_upload(approval.record.intent.request_id) != approval.record:
        raise ScenarioError(0, "The saved upload changed; review it again")
    owner.session.validate_destination(approval.origin)
    if approval.lane_name == WORKFLOW_LANE:
        from . import workflow_uploads

        return workflow_uploads.apply_saved(owner, approval)
    lane = _lane(approval.scene, approval.lane_name)
    kind_matches = _kind_matches(lane, approval.param_name, approval.record.intent.kind)
    if (
        lane.model_id != approval.model_id
        or _form_snapshot(lane) != approval.form
        or kind_matches is False
    ):
        raise ScenarioError(0, "The model or references changed; review the destination again")
    if kind_matches is None:
        raise ScenarioError(0, "Model not loaded yet; review the saved upload after loading")
    ref = approval.reference
    added = ref is None
    if added:
        ref = lane.references.add()
    marker_keys = (_MARKER, _SCOPE, _REQUEST, _ASSET, _KIND, _RESULT, *panorama_lane.MARKERS)
    previous = (
        reference_values(ref),
        ref.label,
        {key: ref[key] for key in marker_keys if key in ref},
    )
    try:
        if added:
            ref.param_name = approval.param_name
        old_marker = ref.get(_MARKER)
        binding = _binding(owner, ref)
        ref[_MARKER] = uuid.uuid4().hex
        ref[_SCOPE] = scope_key(owner.session.scope)
        ref[_REQUEST] = approval.record.intent.request_id
        ref[_ASSET] = approval.record.asset_id
        ref[_KIND] = approval.record.intent.kind
        if _RESULT in ref:
            del ref[_RESULT]  # The upload replaces a slot handed from a saved result.
        for key in panorama_lane.MARKERS:
            if key in ref:
                del ref[key]
        ref.asset_id = approval.record.asset_id
        ref.source = "ASSET"
        ref.label = approval.record.intent.file_name + " (uploaded snapshot)"
        props.mark_estimate_dirty(lane)
        if binding is not None:
            binding.attached = True
            _release_binding(owner, old_marker, binding)
    except Exception:
        if added:
            lane.references.remove(len(lane.references) - 1)
        else:
            values, ref.label, markers = previous
            ref.param_name, ref.source, ref.filepath, ref.asset_id = values
            for key in marker_keys:
                if key in ref:
                    del ref[key]
            for key, value in markers.items():
                ref[key] = value
        raise
    return ref


@dataclass
class FormUpload:
    scene: object
    reference: object
    model_id: str
    values: tuple
    ticket: object = None
    error: str = ""
    attached: bool = False
    lane_name: str = "image"
    kind: str = "image"
    render_role: str = ""

    def current(self, token):
        try:
            lane = _lane(self.scene, self.lane_name)
            return (
                lane.model_id == self.model_id
                and any(ref == self.reference for ref in lane.references)
                and self.reference.get(_MARKER) == token
                and self.reference.get(RENDER_ROLE, "") == self.render_role
                and reference_values(self.reference) == self.values
                and _kind_matches(lane, self.reference.param_name, self.kind) is not False
            )
        except (ReferenceError, RuntimeError):
            return False


def start(context, index, *, lane_name="image"):
    from .reference_uploads import UploadNotStarted, capture_upload

    owner = runtime.ensure_reference_uploads()
    lane = _lane(context.scene, lane_name)
    if not 0 <= index < len(lane.references):
        raise ScenarioError(0, "Select a reference to upload")
    ref = lane.references[index]
    if ref.get(_MARKER):
        reason = (
            "This reference already has an upload; inspect its saved progress"
            if _binding(owner, ref) is not None
            else "This reference has a saved upload; inspect it and confirm the destination"
        )
        raise ScenarioError(0, reason)
    if len(owner.forms) + len(owner.workflow_forms) >= 128:
        raise ScenarioError(0, "Reference upload capacity reached; inspect existing uploads")
    kind = input_kind(lane, ref.param_name)
    if kind is None:
        raise ScenarioError(0, "Choose an image, audio, video or 3D input before uploading")
    if ref.source not in _upload_sources(kind):
        raise ScenarioError(0, "Choose a local file or a supported snapshot for this input")
    if ref.source == "FILE" and not ref.filepath:
        raise ScenarioError(0, f"Choose a file for this {kind} input first")
    checked = None
    if panorama_lane.is_panorama_input(lane, ref.param_name):
        if ref.source != "FILE":
            raise ScenarioError(0, "Upload a 2:1 panorama file or choose Use saved panorama")
        # Measured before any marker, so a refused file leaves the slot unchanged.
        checked = panorama_lane.preflight_file(bpy.path.abspath(ref.filepath))
    token = uuid.uuid4().hex
    ref[_MARKER] = token
    ref[_SCOPE] = scope_key(owner.session.scope)
    if checked is not None:
        ref[panorama_lane.PANORAMA_SIZE] = f"{checked[0].width}x{checked[0].height}"
    binding = FormUpload(
        context.scene,
        ref,
        lane.model_id,
        reference_values(ref),
        lane_name=lane_name,
        kind=kind,
        render_role=ref.get(RENDER_ROLE, ""),
    )
    owner.forms[token] = binding
    props.mark_estimate_dirty(lane)
    try:
        if ref.source == "FILE":
            binding.ticket = owner.start(
                context.scene,
                bpy.path.abspath(ref.filepath),
                kind=kind,
                # Staging must copy the exact bytes the panorama preflight checked.
                expected_sha256=checked[1] if checked is not None else None,
                external=True,
            )
        else:
            binding.ticket = capture_upload(
                context,
                source=ref.source,
                camera=ref.asset_id or None,
                force_solid=bool(lane.force_solid),
                depth=bool(getattr(lane, "depth_pass", False)),
            )
    except UploadNotStarted:
        # The typed result proves no task was admitted. Keep uncertain or
        # asynchronous failures marked, even when their receipt is missing.
        del owner.forms[token]
        del ref[_MARKER]
        del ref[_SCOPE]
        if panorama_lane.PANORAMA_SIZE in ref:
            del ref[panorama_lane.PANORAMA_SIZE]
        raise
    except Exception:
        binding.error = "Upload did not start; inspect progress before choosing another reference"
        _release_binding(owner, token, binding)
        raise ScenarioError(0, binding.error) from None
    return binding


def deliver(owner):
    """Called only by the maintenance pump; never mutate properties during drawing."""
    for token, binding in tuple(owner.forms.items()):
        _deliver_binding(owner, token, binding)
        if binding.attached or binding.error:
            _release_binding(owner, token, binding)


def _deliver_binding(owner, token, binding):
    """Deliver only into the binding's original reference; callers retire finished bindings."""
    ticket = binding.ticket
    if binding.attached or binding.error or ticket is None:
        return
    if not binding.current(token):
        binding.error = "The scene, model or reference changed; the upload was not attached"
        return
    if ticket.error:
        binding.error = ticket.error
        return
    if ticket.record is not None and ticket.record.state in {
        UploadState.FAILED,
        UploadState.CANCELED,
        UploadState.ABANDONED,
    }:
        binding.error = "Upload finished without an asset; inspect saved progress"
        return
    if binding.scene != bpy.context.scene:
        return
    if ticket.record is not None:
        binding.reference[_REQUEST] = ticket.record.intent.request_id
    if ticket.record is None or ticket.record.state != UploadState.IMPORTED:
        return
    if (
        _kind_matches(
            _lane(binding.scene, binding.lane_name), binding.reference.param_name, binding.kind
        )
        is None
    ):
        return  # Keep the binding until current model inputs can be checked.
    try:
        owner.session.validate_destination(ticket.record.intent.origin)
    except Exception:
        binding.error = "The scene changed; inspect the saved upload before attaching it"
        return
    ref = binding.reference
    ref.asset_id = ticket.record.asset_id
    ref[_ASSET] = ticket.record.asset_id
    ref[_KIND] = binding.kind
    ref.source = "ASSET"
    ref.label = (ref.label or "Reference") + " (uploaded snapshot)"
    binding.attached = True
    props.mark_estimate_dirty(_lane(binding.scene, binding.lane_name))
    from . import generation

    # Scenario may not price the asset it just imported yet; the form retries a few times.
    generation.note_fresh_upload(binding.scene, binding.lane_name)
    # Delivered by maintenance, after the upload operator or tool has returned.
    file_state.mark_modified("Scenario reference upload")


def scope_error(lane_state, *, references=None):
    """Persisted scoped asset IDs may only be quoted in their selected scope."""
    for ref in lane_state.references if references is None else references:
        if ref.get(_MARKER) and ref.source != "ASSET":
            return "Finish the reference upload or inspect its saved progress before generating"
        if ref.source != "ASSET" or not ref.get(_SCOPE):
            continue
        store = runtime.state.job_store
        if (
            store is None
            or ref.get(_SCOPE) != scope_key(store.scope)
            or ref.asset_id != ref.get(_ASSET)
            or _kind_matches(lane_state, ref.param_name, ref.get(_KIND, "image")) is False
        ):
            return "This reference belongs to another connection or was edited; choose it again"
    return None


def draw(layout, lane_state, index, ref):
    lane_name = props.lane_of(lane_state)
    kind = input_kind(lane_state, ref.param_name)
    if kind is None:
        return
    marker = ref.get(_MARKER)
    if ref.get(panorama_lane.PROJECTION):
        layout.label(text="Saved 360 panorama result", icon="WORLD")
        return
    panorama_input = panorama_lane.is_panorama_input(lane_state, ref.param_name)
    if not marker:
        if ref.source in _upload_sources(kind) and (not panorama_input or ref.source == "FILE"):
            op = layout.operator(
                "scenario.upload_reference", text="Upload reference", icon="EXPORT"
            )
            op.index, op.lane = index, lane_name
        if panorama_input:
            # Saved uploads were never checked as panoramas; draw the remedy instead.
            if ref.source != "FILE":
                layout.label(text="Use a 2:1 file or saved 360 panorama", icon="ERROR")
            return
        op = layout.operator("scenario.inspect_uploads", text="Use saved upload", icon="VIEWZOOM")
        op.index, op.lane = index, lane_name
        return
    if ref.source == "ASSET":
        op = layout.operator("scenario.inspect_uploads", text="Inspect uploads", icon="VIEWZOOM")
        op.index, op.lane = index, lane_name
        return
    owner = runtime.state.reference_uploads
    binding = _binding(owner, ref)
    row = layout.row(align=True)
    if binding is None:
        row.label(text="Saved upload: inspect before continuing", icon="INFO")
    elif binding.error or (binding.ticket is not None and binding.ticket.error):
        row.label(text="Upload needs review", icon="ERROR")
    else:
        row.label(text="Uploading reference…", icon="TIME")
    op = row.operator("scenario.inspect_uploads", text="Inspect uploads", icon="VIEWZOOM")
    op.index, op.lane = index, lane_name


class SCENARIO_OT_upload_reference(bpy.types.Operator):
    bl_idname = "scenario.upload_reference"
    bl_label = "Upload reference"
    bl_description = (
        "Upload this reference snapshot to Scenario before requesting its generation price"
    )
    index: IntProperty(min=0)
    lane: StringProperty(default="image", options={"HIDDEN"})

    @classmethod
    def poll(cls, context):
        from .operators import _network_poll

        return _network_poll(cls, context)

    def execute(self, context):
        try:
            start(context, self.index, lane_name=self.lane)
        except ScenarioError as error:
            self.report({"ERROR"}, error.reason)
            return {"CANCELLED"}
        except Exception:
            self.report({"ERROR"}, "Upload could not start; inspect saved uploads")
            return {"CANCELLED"}
        return {"FINISHED"}


class SCENARIO_OT_prepare_render_reference(bpy.types.Operator):
    bl_idname = "scenario.prepare_render_reference"
    bl_label = "Prepare render reference"
    bl_description = (
        "Capture the scene and upload it with the chosen first frame; the price follows"
    )
    lane: StringProperty(default="render_image", options={"HIDDEN"})
    role: EnumProperty(
        items=[
            ("all", "Scene and first frame", "Capture the scene, upload the first frame it uses"),
            ("scene", "Scene", "Scene capture"),
            ("first_frame", "First frame", "First-frame image"),
        ],
        default="all",
    )

    @classmethod
    def description(cls, context, properties):
        if properties.role == "first_frame":
            return "Upload the chosen first-frame image before requesting a generation price"
        if properties.role == "scene" or properties.lane != "render_video":
            return "Capture the scene and upload it; the price follows"
        return cls.bl_description

    @classmethod
    def poll(cls, context):
        return SCENARIO_OT_upload_reference.poll(context)

    def execute(self, context):
        from . import render_references

        try:
            if self.role == render_references.ALL:
                render_references.capture_form(context, self.lane)
            else:
                render_references.prepare(context, self.lane, self.role)
        except Exception as error:
            reason = (
                error.reason
                if isinstance(error, ScenarioError)
                else "Could not prepare the reference; inspect saved uploads"
            )
            self.report({"ERROR"}, reason)
            return {"CANCELLED"}
        return {"FINISHED"}


class SCENARIO_OT_upload_selected_mesh(bpy.types.Operator):
    bl_idname = "scenario.upload_selected_mesh"
    bl_label = "Upload selected mesh"
    bl_description = "Export the selected meshes as one GLB and upload this snapshot before pricing"
    lane: StringProperty(default="edit3d", options={"HIDDEN"})
    param_name: StringProperty(options={"HIDDEN"})

    @classmethod
    def poll(cls, context):
        return SCENARIO_OT_upload_reference.poll(context)

    def execute(self, context):
        lane = _lane(context.scene, self.lane)
        if input_kind(lane, self.param_name) != "3d" or any(
            ref.param_name == self.param_name for ref in lane.references
        ):
            self.report({"ERROR"}, "Choose an empty 3D input for the selected mesh")
            return {"CANCELLED"}
        index = len(lane.references)
        ref = lane.references.add()
        ref.param_name, ref.source, ref.label = self.param_name, "MESH", "Selected mesh"
        try:
            start(context, index, lane_name=self.lane)
        except Exception as error:
            # An unmarked slot proves no upload was admitted. Preserve markers
            # after uncertain admission so another click cannot duplicate it.
            if not ref.get(_MARKER):
                lane.references.remove(index)
            reason = error.reason if isinstance(error, ScenarioError) else "Inspect saved uploads"
            self.report({"ERROR"}, reason)
            return {"CANCELLED"}
        return {"FINISHED"}


class SCENARIO_OT_inspect_uploads(bpy.types.Operator):
    bl_idname = "scenario.inspect_uploads"
    bl_label = "Saved reference uploads"
    bl_description = "Inspect saved uploads and choose an explicit recovery or attachment action"
    index: IntProperty(default=-1)
    param_name: StringProperty()
    page: IntProperty(default=0, min=0)
    lane: StringProperty(default="image", options={"HIDDEN"})

    def invoke(self, context, event):
        try:
            self._destination_key = _inspected_key(self, context.scene)
            self._owner = runtime.ensure_reference_uploads()
            self._context_id = runtime.state.job_context_id
            self._records = self._owner.inspect_saved()
            self._errors = tuple(self._owner.form_errors)
            self._owner.form_errors.clear()
        except Exception:
            self.report({"ERROR"}, "Could not inspect uploads; preserve local storage for recovery")
            return {"CANCELLED"}
        return context.window_manager.invoke_props_dialog(self, width=560)

    def draw(self, context):
        layout = self.layout
        for error in getattr(self, "_errors", ()):
            for line in textwrap.wrap(error, 70):
                layout.label(text=line, icon="ERROR")
        owner = getattr(self, "_owner", None)
        valid = (
            owner is not None and owner is runtime.state.reference_uploads and owner.session.active
        )
        if valid:
            # Lets the pump refresh suggestions only while this popup is shown.
            owner.note_view_drawn()
        else:
            layout.label(text="The connection changed; close and reopen this view", icon="ERROR")
        records = getattr(self, "_records", ())
        if not records:
            layout.label(text="No saved uploads for this connection")
        navigation = layout.row(align=True)
        for label, page in (
            ("Previous", self.page - 1),
            ("Reload", self.page),
            ("Next", self.page + 1),
        ):
            row = navigation.row(align=True)
            row.enabled = valid and page >= 0 and (page == 0 or page * 6 < len(records))
            op = row.operator("scenario.inspect_uploads", text=label)
            op.page, op.index, op.param_name = max(0, page), self.index, self.param_name
            op.lane = self.lane
        destination_valid, kind = _inspected_destination(self, context)
        if not destination_valid:
            layout.label(
                text="The destination changed; reopen saved uploads from the form", icon="ERROR"
            )
        for snapshot in records[self.page * 6 : (self.page + 1) * 6]:
            record = owner.saved.get(snapshot.intent.request_id, snapshot) if valid else snapshot
            box = layout.box()
            for line in textwrap.wrap(
                f"{record.intent.file_name}: {record.state.value.replace('_', ' ')}", 65
            ):
                box.label(text=line)
            box.label(text=f"Request: {record.intent.request_id}")
            busy = valid and record.intent.request_id in owner._recovering
            if busy:
                box.label(text="Recovery in progress", icon="TIME")
            error = owner.recovery_errors.get(record.intent.request_id) if valid else None
            if error:
                box.label(text=error, icon="ERROR")
            row = box.row(align=True)
            row.enabled = valid and not busy
            actions = []
            if record.state == UploadState.PREPARED:
                actions.append(("cancel_prepared", "Cancel preparation"))
            elif record.state in {
                UploadState.IMPORTED,
                UploadState.FAILED,
                UploadState.CANCELED,
                UploadState.ABANDONED,
            }:
                actions.append(("cleanup", "Clean staged copy"))
            elif record.upload_id:
                actions.append(("refresh", "Refresh status"))
                if (
                    valid
                    and record.state in {UploadState.UPLOADING, UploadState.PART_UNCERTAIN}
                    and owner.saved_actions.get(record.intent.request_id)
                    == UploadRecoveryAction.RESTART_UPLOAD
                ):
                    actions.append(("restart", "Upload again"))
            for action, label in actions:
                op = row.operator("scenario.recover_upload", text=label)
                op.context_id, op.request_id = self._context_id, record.intent.request_id
                op.expected_revision, op.action = record.revision, action
            if (
                record.state == UploadState.IMPORTED
                and record.intent.kind == kind
                and (self.index >= 0 or self.param_name)
            ):
                op = row.operator(
                    "scenario.attach_saved_upload", text="Use this reference", icon="IMPORT"
                )
                op.context_id, op.request_id = self._context_id, record.intent.request_id
                op.lane, op.destination_key = self.lane, self._destination_key
                op.expected_revision, op.index, op.param_name = (
                    record.revision,
                    self.index,
                    self.param_name,
                )
        for line in textwrap.wrap(
            "Uncertain uploads are preserved and never resent. Upload again abandons an "
            "unfinished upload and sends its saved copy as a new upload.",
            70,
        ):
            layout.label(text=line)

    def execute(self, context):
        return {"FINISHED"}


def _inspected_key(operator, scene):
    # Model lanes key the whole reference form; workflows key the chosen input.
    if operator.lane == WORKFLOW_LANE:
        return _destination_key(scene, WORKFLOW_LANE, operator.param_name)
    return _destination_key(scene, operator.lane)


def _inspected_destination(operator, context):
    """Read the captured destination's current input kind without changing it."""
    if operator._destination_key != _inspected_key(operator, context.scene):
        return False, None
    if operator.lane == WORKFLOW_LANE:
        from . import workflow_uploads

        return True, workflow_uploads.input_kind(
            context.scene.scenario_workflow, operator.param_name
        )
    lane_state = _lane(context.scene, operator.lane)
    param = operator.param_name
    if 0 <= operator.index < len(lane_state.references):
        param = lane_state.references[operator.index].param_name
    return True, input_kind(lane_state, param)


class SCENARIO_OT_recover_upload(bpy.types.Operator):
    bl_idname = "scenario.recover_upload"
    bl_label = "Recover reference upload"
    bl_description = (
        "Refresh saved progress, cancel unclaimed preparation, upload an unfinished "
        "upload again or remove its finished staged copy"
    )
    context_id: StringProperty(options={"HIDDEN"})
    request_id: StringProperty(options={"HIDDEN"})
    expected_revision: IntProperty(min=0, options={"HIDDEN"})
    action: EnumProperty(
        items=[
            ("refresh", "Refresh status", "Read known remote progress"),
            ("cancel_prepared", "Cancel preparation", "Cancel only an unclaimed local preparation"),
            (
                "restart",
                "Upload again",
                "Abandon this unfinished upload and upload its saved copy as a new one",
            ),
            ("cleanup", "Clean staged copy", "Delete only a verified finished private copy"),
        ]
    )

    def invoke(self, context, event):
        if self.action in {"cancel_prepared", "restart", "cleanup"}:
            return context.window_manager.invoke_confirm(self, event)
        return self.execute(context)

    def execute(self, context):
        try:
            _owner(self.context_id).recover(self.request_id, self.expected_revision, self.action)
        except Exception:
            self.report({"ERROR"}, "Recovery did not start; inspect the current saved state")
            return {"CANCELLED"}
        runtime.set_message("Recovery requested; the original file is preserved")
        return {"FINISHED"}


class SCENARIO_OT_attach_saved_upload(bpy.types.Operator):
    bl_idname = "scenario.attach_saved_upload"
    bl_label = "Use saved upload"
    bl_description = (
        "Review this imported reference and the selected form destination before attaching it"
    )
    bl_options = {"UNDO"}
    context_id: StringProperty(options={"HIDDEN"})
    request_id: StringProperty(options={"HIDDEN"})
    expected_revision: IntProperty(min=0, options={"HIDDEN"})
    index: IntProperty(default=-1, options={"HIDDEN"})
    param_name: StringProperty(options={"HIDDEN"})
    approval_id: StringProperty(options={"HIDDEN", "SKIP_SAVE"})
    lane: StringProperty(default="image", options={"HIDDEN"})
    destination_key: StringProperty(options={"HIDDEN", "SKIP_SAVE"})

    def invoke(self, context, event):
        try:
            self._owner, self._approval = prepare_attachment(
                context,
                self.context_id,
                self.request_id,
                self.expected_revision,
                self.index,
                self.param_name,
                lane_name=self.lane,
                destination_key=self.destination_key,
            )
            self.approval_id = self._approval.identifier
        except Exception:
            self.report(
                {"ERROR"},
                "Could not prepare attachment; inspect the upload and selected input again",
            )
            return {"CANCELLED"}
        return context.window_manager.invoke_props_dialog(self, width=500)

    def draw(self, context):
        approval = self._approval
        if approval.lane_name == WORKFLOW_LANE:
            from . import workflow_uploads

            for text in workflow_uploads.summary(approval):
                for line in textwrap.wrap(text, 65):
                    self.layout.label(text=line)
            return
        for text in (
            f"Scene: {approval.scene_name}",
            f"Form: {approval.lane_name.replace('_', ' ').title()}",
            f"Model: {approval.model_label}",
            f"Input: {approval.input_label}",
            f"Reference: {approval.reference_label}",
            f"File: {approval.record.intent.file_name}",
        ):
            for line in textwrap.wrap(text, 65):
                self.layout.label(text=line)
        self.layout.label(
            text="Replace the selected reference."
            if approval.reference is not None
            else "Add this file as a new reference."
        )
        self.layout.label(text="The next generation requires a fresh price and approval.")

    def cancel(self, context):
        owner = getattr(self, "_owner", None)
        if owner is not None:
            owner.attachments.pop(self.approval_id, None)

    def execute(self, context):
        try:
            apply_attachment(self.context_id, self.approval_id)
        except Exception:
            self.report(
                {"ERROR"},
                "Attachment was not completed; review the saved reference and destination again",
            )
            return {"CANCELLED"}
        return {"FINISHED"}


CLASSES = (
    SCENARIO_OT_upload_reference,
    SCENARIO_OT_upload_selected_mesh,
    SCENARIO_OT_prepare_render_reference,
    SCENARIO_OT_inspect_uploads,
    SCENARIO_OT_recover_upload,
    SCENARIO_OT_attach_saved_upload,
)


@persistent
def _history_post(_):
    # Undo restores RNA, not these Python bindings or consumed approvals. Keep
    # durable uploads and restored duplicate guards, then require fresh review.
    # Workflow notes that nothing was sent stay: they match inputs by value.
    owner = runtime.state.reference_uploads
    if owner is not None:
        owner.forms.clear()
        owner.workflow_forms.clear()
        owner.form_errors.clear()
        owner.attachments.clear()


def register():
    for cls in CLASSES:
        bpy.utils.register_class(cls)
    for handlers in (bpy.app.handlers.undo_post, bpy.app.handlers.redo_post):
        if _history_post not in handlers:
            handlers.append(_history_post)


def unregister():
    for handlers in (bpy.app.handlers.undo_post, bpy.app.handlers.redo_post):
        if _history_post in handlers:
            handlers.remove(_history_post)
    for cls in reversed(CLASSES):
        bpy.utils.unregister_class(cls)
