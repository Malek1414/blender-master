# SPDX-FileCopyrightText: 2026 Blender Master contributors
# SPDX-License-Identifier: GPL-3.0-or-later
"""Blender Master local server: the Scenario v1 API subset the addon uses, run locally for free.

Standard library only, so it runs inside Blender's Python or on its own:

    from blender_master.local_server import start
    handle = start()            # http://127.0.0.1:<port>/v1
    ...
    handle.stop()
"""

import json
from pathlib import Path

DEFAULT_DATA_DIR = Path("~/.blender-master/server")
DEFAULT_COMFYUI_URL = "http://127.0.0.1:8188"


def _weights(data_dir):
    """Optional `<data_dir>/config.json` {"weights": {...}} overrides ComfyUI file names."""
    try:
        config = json.loads((Path(data_dir).expanduser() / "config.json").read_text("utf-8"))
    except (OSError, ValueError):
        return None
    weights = config.get("weights") if isinstance(config, dict) else None
    return weights if isinstance(weights, dict) else None


def start(
    host="127.0.0.1",
    port=0,
    data_dir=None,
    backend="auto",
    comfyui_url=DEFAULT_COMFYUI_URL,
    weights=None,
):
    """Start the server on a background thread and return its handle."""
    from .engine import Engine
    from .server import serve

    data_dir = Path(data_dir).expanduser() if data_dir else DEFAULT_DATA_DIR.expanduser()
    engine = Engine(
        data_dir,
        backend=backend,
        comfyui_url=comfyui_url if backend != "procedural" else None,
        weights=weights or _weights(data_dir),
    )
    try:
        return serve(engine, host, port)
    except Exception:
        engine.close()
        raise


__all__ = ["DEFAULT_COMFYUI_URL", "DEFAULT_DATA_DIR", "start"]
