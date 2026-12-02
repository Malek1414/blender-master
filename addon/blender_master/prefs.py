# SPDX-FileCopyrightText: 2026 Scenario Inc.
# SPDX-License-Identifier: GPL-3.0-or-later
"""Add-on preferences: credentials, output folder, composer, MCP, usage data and feedback."""

import textwrap

import bpy
from bpy.props import BoolProperty, EnumProperty, FloatProperty, IntProperty, StringProperty

from .blender import updates
from .core.ui.costs import CONFIRM_ABOVE_DEFAULT

PORTAL_KEYS_URL = "https://app.scenario.com/team"
ISSUES_URL = "https://github.com/Malek1414/blender-master/issues"


def credentials_changed(self, context):
    from .blender import runtime

    runtime.state.account_label = ""
    runtime.sync_catalog_context()


def usage_sharing_changed(self, context):
    from .blender import prompts, usage

    usage.set_sharing(self.share_usage)
    prompts.sharing_answered()


def feedback_field(name):
    """get and set for a Send feedback dialog field (see blender.feedback.CONTROLS)."""

    def get(self):
        from .blender import feedback

        return feedback.field(name)

    def set_value(self, value):
        from .blender import feedback

        feedback.edit(name, value)

    return {"get": get, "set": set_value}


def feedback_ratings(self, context):
    from .blender import feedback

    return feedback.RATINGS


class ScenarioPreferences(bpy.types.AddonPreferences):
    bl_idname = __package__

    credential_source: EnumProperty(
        name="Credentials",
        # Explicit values: Blender saves the selection as its integer, so the two
        # existing choices keep 0 and 1 for every saved userpref.blend.
        items=[
            (
                "LOCAL",
                "Local (free, this computer)",
                "Generate with the built-in local server: ComfyUI when it runs, else procedural",
                "NONE",
                3,
            ),
            (
                "BROWSER",
                "Scenario cloud: sign in",
                "Use a Scenario cloud account through your web browser (paid)",
                "NONE",
                2,
            ),
            (
                "PREFERENCES",
                "Scenario cloud: API key",
                "Use the Scenario cloud API key and secret entered below (paid)",
                "NONE",
                0,
            ),
            (
                "ENVIRONMENT",
                "Scenario cloud: environment",
                "Use SCENARIO_API_KEY and SCENARIO_API_SECRET from Blender's launch environment",
                "NONE",
                1,
            ),
        ],
        default="LOCAL",
        update=credentials_changed,
    )
    local_port: IntProperty(
        name="Local server port",
        default=8790,
        min=1024,
        max=65535,
        description="Loopback port of the built-in local server",
        update=credentials_changed,
    )
    local_autostart: BoolProperty(
        name="Start the local server with Blender",
        default=True,
        description="Start the built-in server inside Blender when nothing answers on the port",
    )
    local_engine: EnumProperty(
        name="Engine",
        items=[
            ("auto", "Auto", "ComfyUI when it answers, else the procedural engine"),
            ("comfyui", "ComfyUI", "Always use ComfyUI; a job fails when it is not running"),
            ("procedural", "Procedural", "Built-in placeholder generators, no GPU or downloads"),
        ],
        default="auto",
        update=lambda self, context: __import__(
            __package__ + ".blender.local_service", fromlist=["restart"]
        ).restart(),
    )
    comfyui_url: StringProperty(
        name="ComfyUI URL",
        default="http://127.0.0.1:8188",
        description="Where ComfyUI listens. Any machine you run it on, free and open source",
        update=lambda self, context: __import__(
            __package__ + ".blender.local_service", fromlist=["restart"]
        ).restart(),
    )
    api_key: StringProperty(
        update=credentials_changed,
        name="API Key",
        subtype="PASSWORD",
        description="Scenario API key (Project or Team scoped). Created in the Scenario portal",
    )
    api_secret: StringProperty(
        update=credentials_changed,
        name="API Secret",
        subtype="PASSWORD",
        description="Shown once when the key is created",
    )
    project_id: StringProperty(
        name="Project ID (optional)",
        description="Leave blank to use the API key's default scope; otherwise use this project",
        default="",
        update=credentials_changed,
    )
    # The signed-in account's destination, chosen in the team and project dialog.
    # Bound to the account that chose it: another account starts with none.
    browser_project_id: StringProperty(default="", update=credentials_changed)
    browser_project_label: StringProperty(default="")
    browser_project_account: StringProperty(default="")
    output_dir: StringProperty(
        name="Output Folder",
        subtype="DIR_PATH",
        default="~/Downloads/Blender Master",
        description="Generated files are saved here, one subfolder per kind",
    )
    confirm_above_cu: IntProperty(
        name="Confirm generations above",
        default=CONFIRM_ABOVE_DEFAULT,
        min=0,
        description="Ask before a Generate whose exact price is above this many CU; 0 asks every time",
    )
    composer_enabled: BoolProperty(
        name="Floating composer in the viewport",
        default=True,
        description="Show the Blender Master prompt bar at the bottom of the 3D viewport",
        update=lambda self, context: __import__(
            __package__ + ".blender.composer", fromlist=["set_enabled"]
        ).set_enabled(self.composer_enabled),
    )
    composer_offset_x: FloatProperty(
        name="Composer offset X",
        default=0.0,
        description="Where the floating composer was dragged to, from its default bottom-centre spot (pixels)",
    )
    composer_offset_y: FloatProperty(
        name="Composer offset Y",
        default=0.0,
        description="Where the floating composer was dragged to, from its default bottom-centre spot (pixels)",
    )
    composer_width: IntProperty(
        name="Composer width",
        default=0,
        min=0,
        description="Width of the expanded composer in pixels (0 = default)",
    )
    mcp_port: IntProperty(
        name="MCP Port",
        default=9876,
        min=1024,
        max=65535,
        description="Local port agents use to reach this Blender; change it only if another app uses it",
    )
    mcp_allow_python: BoolProperty(
        name="Allow connected agents to run Python",
        default=False,
        description="Off by default: connected agents keep the read and scene tools; turn on only to let them run arbitrary bpy code in this Blender",
    )
    share_usage: BoolProperty(
        name="Share anonymous usage data",
        default=False,
        description="Send which Scenario commands and agent tools you use, never prompts, files or account details",
        update=usage_sharing_changed,
    )
    log_level: EnumProperty(
        name="Log Level",
        description="How much the plugin writes to its log; Debug helps support find a problem",
        items=[("INFO", "Info", ""), ("DEBUG", "Debug", "")],
        default="INFO",
        update=lambda self, context: __import__(
            __package__ + ".blender.registry", fromlist=["apply_log_level"]
        ).apply_log_level(self.log_level),
    )
    # The Send feedback dialog's fields, which keep nothing here: see blender.feedback.CONTROLS.
    feedback_rating: EnumProperty(name="Rating", items=feedback_ratings, **feedback_field("rating"))
    feedback_message: StringProperty(
        name="Message", description="What should we improve?", **feedback_field("message")
    )
    feedback_email: StringProperty(
        name="Email",
        description="Your email address, if you would like a reply",
        **feedback_field("email"),
    )

    def draw(self, context):
        from .blender import runtime

        layout = self.layout
        box = layout.box()
        box.label(text="Account", icon="USER")
        box.prop(self, "credential_source")
        if self.credential_source == "LOCAL":
            self._draw_local(box)
        elif self.credential_source == "BROWSER":
            self._draw_browser(box)
        elif self.credential_source == "PREFERENCES":
            box.prop(self, "api_key")
            box.prop(self, "api_secret")
            box.label(text="Saved as plain text in userpref.blend", icon="INFO")
            box.label(text="Select Environment to use SCENARIO_API_KEY + SCENARIO_API_SECRET")
        else:
            box.label(text="SCENARIO_API_KEY + SCENARIO_API_SECRET", icon="CONSOLE")
            box.label(text="From the environment used to launch Blender")
        if self.credential_source not in {"BROWSER", "LOCAL"}:
            box.prop(self, "project_id")
            box.label(text="Blank uses the API key's default scope", icon="INFO")
            if not runtime.credentials().valid:
                box.label(text="The selected source needs both a key and a secret", icon="ERROR")
            row = box.row(align=True)
            row.operator(
                "scenario.open_url", text="Create a key in the portal", icon="URL"
            ).url = PORTAL_KEYS_URL
            row.operator("scenario.test_connection", text="Test connection", icon="CHECKMARK")
        if runtime.state.account_label:
            # Labels clip instead of wrapping; permission guidance must stay readable.
            icon = "ERROR" if runtime.state.connection_status == "error" else "INFO"
            for index, line in enumerate(textwrap.wrap(runtime.state.account_label, 70)):
                box.label(text=line, icon=icon if index == 0 else "NONE")
        if not runtime.online():
            box.label(
                text="Allow Online Access is off in Blender's System preferences", icon="ERROR"
            )
        layout.prop(self, "output_dir")
        layout.prop(self, "confirm_above_cu", text="Confirm generations above (CU)")
        layout.label(
            text="0 asks every time. Agent generations keep their own approval", icon="INFO"
        )
        layout.prop(self, "composer_enabled")
        row = layout.row(align=True)
        row.enabled = self.composer_enabled
        row.label(text="Composer placement", icon="ARROW_LEFTRIGHT")
        row.prop(self, "composer_offset_x", text="X")
        row.prop(self, "composer_offset_y", text="Y")
        row.prop(self, "composer_width", text="Width")
        row.operator("scenario.composer_reset_layout", text="", icon="LOOP_BACK")
        box = layout.box()
        box.label(text="MCP server (agents)", icon="PLUGIN")
        box.prop(self, "mcp_port")
        box.prop(self, "mcp_allow_python")
        box = layout.box()
        box.label(text="Privacy", icon="LOCKED")
        box.label(text="Blender Master sends no usage data or feedback anywhere", icon="INFO")
        box.operator(
            "scenario.open_url", text="Report an issue on GitHub", icon="URL"
        ).url = ISSUES_URL
        layout.prop(self, "log_level")
        updates.draw(layout, context)

    def _draw_local(self, box):
        """The local server's settings and live state; reads only."""
        from .blender import local_service

        box.label(text="Free: runs on this computer, no account and no credits", icon="CHECKMARK")
        box.prop(self, "local_engine")
        box.prop(self, "comfyui_url")
        row = box.row(align=True)
        row.prop(self, "local_port")
        row.prop(self, "local_autostart")
        for index, line in enumerate(textwrap.wrap(local_service.status_text(), 70)):
            box.label(text=line, icon="INFO" if index == 0 else "NONE")
        row = box.row(align=True)
        row.operator("scenario.local_server_start", text="Start local server", icon="PLAY")
        row.operator("scenario.test_connection", text="Test connection", icon="CHECKMARK")

    def _draw_browser(self, box):
        """The browser account's state and actions; reads only, the timer applies changes."""
        from .blender import runtime, sign_in

        if sign_in.pending():
            box.label(text="Waiting for your web browser...", icon="TIME")
            box.operator("scenario.cancel_sign_in", text="Cancel", icon="X")
        elif runtime.browser_session() is not None:
            box.label(text="Signed in with your Scenario account", icon="CHECKMARK")
            box.label(text="Saved privately in this Blender's extension data", icon="INFO")
            sign_in.draw_destination(box)
            row = box.row(align=True)
            row.operator("scenario.sign_out", text="Sign out", icon="X")
            row.operator("scenario.test_connection", text="Test connection", icon="CHECKMARK")
        elif sign_in.unavailable_reason():
            box.label(text=sign_in.unavailable_reason(), icon="ERROR")
            box.label(text="Select Saved in Blender to use an API key")
        else:
            box.operator("scenario.sign_in", text="Sign in with Scenario", icon="URL")
            box.label(text="Opens your web browser; no API key to paste", icon="INFO")


def get_prefs(context=None):
    context = context or bpy.context
    entry = context.preferences.addons.get(__package__)
    return entry.preferences if entry else None


CLASSES = (*updates.CLASSES, ScenarioPreferences)
