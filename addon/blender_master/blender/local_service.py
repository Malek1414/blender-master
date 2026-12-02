# SPDX-FileCopyrightText: 2026 Blender Master contributors
# SPDX-License-Identifier: GPL-3.0-or-later
"""Owns the built-in local server inside Blender: start on demand, report state, stop on exit.

The server itself (blender_master.local_server) is stdlib-only and knows nothing of
bpy. When another process already answers on the configured port (for example a
server started from a terminal), Blender uses it and starts nothing.
"""

import logging
import socket
import threading

import bpy

from ..core.api import endpoints

log = logging.getLogger("blender_master.local")

_lock = threading.RLock()
_handle = None
_last_error = ""


def _prefs():
    from . import runtime

    return runtime.prefs()


def _settings():
    p = _prefs()
    return {
        "port": int(getattr(p, "local_port", endpoints.LOCAL_PORT) or endpoints.LOCAL_PORT),
        "backend": getattr(p, "local_engine", "auto") or "auto",
        "comfyui_url": (getattr(p, "comfyui_url", "") or "http://127.0.0.1:8188").strip(),
        "autostart": bool(getattr(p, "local_autostart", True)),
    }


def _answers(port, timeout=0.25):
    try:
        with socket.create_connection((endpoints.LOCAL_HOST, port), timeout=timeout):
            return True
    except OSError:
        return False


def _data_dir():
    from . import runtime

    return runtime.paths().state_dir / "local-server"


def running():
    with _lock:
        return _handle is not None


def ensure_running(*, force=False):
    """Start the in-process server unless something already answers on the port.

    Returns True when the port answers afterwards. Never raises for a busy port.
    """
    global _handle, _last_error
    settings = _settings()
    port = settings["port"]
    with _lock:
        if _handle is not None:
            return True
        if _answers(port):
            return True
        if not (settings["autostart"] or force):
            _last_error = "The local server is not running; start it in the preferences"
            return False
        try:
            from ..local_server import start

            data_dir = _data_dir()
            data_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
            _handle = start(
                host=endpoints.LOCAL_HOST,
                port=port,
                data_dir=str(data_dir),
                backend=settings["backend"],
                comfyui_url=settings["comfyui_url"],
            )
            _last_error = ""
            log.info("Local server started on %s", getattr(_handle, "base_url", port))
            return True
        except Exception as error:  # reported in the preferences, never fatal
            _handle = None
            _last_error = f"Could not start the local server: {error}"
            log.warning(_last_error)
            return False


def stop():
    global _handle
    with _lock:
        handle, _handle = _handle, None
    if handle is not None:
        try:
            handle.stop()
        except Exception:  # teardown must not raise
            log.debug("Local server stop failed", exc_info=True)


def restart():
    """Apply changed engine settings to the server this Blender owns."""
    with _lock:
        owned = _handle is not None
    if owned:
        stop()
        ensure_running(force=True)


def status_text():
    settings = _settings()
    port = settings["port"]
    with _lock:
        owned = _handle is not None
        error = _last_error
    if owned:
        return f"Local server running inside Blender on port {port} ({settings['backend']} engine)"
    if _answers(port, timeout=0.05):
        return f"A local server answers on port {port}"
    return error or f"Local server stopped (port {port})"


class SCENARIO_OT_local_server_start(bpy.types.Operator):
    bl_idname = "scenario.local_server_start"
    bl_label = "Start local server"
    bl_description = "Start the built-in local generation server on this computer"

    def execute(self, context):
        if ensure_running(force=True):
            self.report({"INFO"}, status_text())
            return {"FINISHED"}
        self.report({"ERROR"}, status_text())
        return {"CANCELLED"}


classes = (SCENARIO_OT_local_server_start,)


def register():
    for cls in classes:
        bpy.utils.register_class(cls)


def unregister():
    stop()
    for cls in reversed(classes):
        bpy.utils.unregister_class(cls)
