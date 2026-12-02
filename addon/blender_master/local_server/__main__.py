# SPDX-FileCopyrightText: 2026 Blender Master contributors
# SPDX-License-Identifier: GPL-3.0-or-later
"""Run the local server: python -m blender_master.local_server --port 8790"""

import argparse
import logging
import threading

from . import DEFAULT_COMFYUI_URL, DEFAULT_DATA_DIR, start


def main(argv=None):
    parser = argparse.ArgumentParser(
        prog="python -m blender_master.local_server",
        description="Free local stand-in for the Scenario API, for the Blender Master addon.",
    )
    parser.add_argument("--host", default="127.0.0.1", choices=["127.0.0.1", "localhost"])
    parser.add_argument("--port", type=int, default=8790)
    parser.add_argument("--data-dir", default=str(DEFAULT_DATA_DIR))
    parser.add_argument("--backend", default="auto", choices=["auto", "procedural", "comfyui"])
    parser.add_argument("--comfyui-url", default=DEFAULT_COMFYUI_URL)
    parser.add_argument("--verbose", action="store_true")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO)
    handle = start(args.host, args.port, args.data_dir, args.backend, args.comfyui_url)
    print(f"Blender Master local server: {handle.base_url} (backend {args.backend})", flush=True)
    print("Use any API key and secret in the addon. Press Ctrl+C to stop.", flush=True)
    try:
        threading.Event().wait()
    except KeyboardInterrupt:
        pass
    finally:
        handle.stop()


if __name__ == "__main__":
    main()
