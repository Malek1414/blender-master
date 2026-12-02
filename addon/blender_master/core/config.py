# SPDX-FileCopyrightText: 2026 Scenario Inc.
# SPDX-License-Identifier: GPL-3.0-or-later
"""Credentials, filesystem layout and output naming. No bpy."""

import datetime as dt
import os
import pathlib
import re
from dataclasses import dataclass

KIND_SUBDIR = {
    "image": "images",
    "video": "videos",
    "3d": "3d",
    "material": "materials",
    "audio": "audio",
}

_MIME_EXT = {
    "image/png": "png",
    "image/jpeg": "jpg",
    "image/jpg": "jpg",
    "image/webp": "webp",
    "image/gif": "gif",
    "image/avif": "avif",
    "image/tiff": "tif",
    # OpenEXR labels, including ACES-labelled EXR originals, and Radiance HDR.
    "image/exr": "exr",
    "image/x-exr": "exr",
    "image/aces": "exr",
    "image/vnd.radiance": "hdr",
    "video/mp4": "mp4",
    "video/webm": "webm",
    "model/gltf-binary": "glb",
    "model/glb": "glb",
    "model/gltf+json": "gltf",
    "model/x-fbx": "fbx",
    "application/vnd.autodesk.fbx": "fbx",
    "application/x.autodesk.fbx": "fbx",
    "model/obj": "obj",
    "model/mtl": "mtl",
    "model/spz": "spz",
    "model/ply": "ply",
    "application/x-ply": "ply",
    "model/splat": "splat",
    "model/stl": "stl",
    "model/usd": "usdz",
    "model/vnd.usdz+zip": "usdz",
    "model/x-3d-vox": "vox",
    "audio/mpeg": "mp3",
    "audio/wav": "wav",
    "audio/x-wav": "wav",
    "audio/ogg": "ogg",
    "application/octet-stream": "bin",
}


@dataclass(frozen=True, repr=False)
class Credentials:
    """The selected credential source: one API-key pair, or one signed-in browser account.

    A browser account carries no token here, only its stable local identity, so
    a refreshed access token does not read as a change of credentials.
    """

    key: str
    secret: str
    account: str = ""

    @property
    def valid(self):
        return bool(self.key and self.secret) or bool(self.account)

    @property
    def browser(self):
        return bool(self.account)


def resolve_credentials(
    pref_key, pref_secret, environ=None, *, source="PREFERENCES", account=None, local_port=None
):
    """Use one explicitly selected source; never mix sources or silently fall back."""
    if source == "LOCAL":
        from .api import endpoints

        # The port is part of the key so that moving the local server selects a new context.
        return Credentials(
            f"{endpoints.LOCAL_KEY}-{int(local_port or endpoints.LOCAL_PORT)}",
            endpoints.LOCAL_SECRET,
        )
    if source == "BROWSER":
        return Credentials("", "", (account or "").strip())
    if source == "PREFERENCES":
        key, secret = pref_key, pref_secret
    elif source == "ENVIRONMENT":
        environ = os.environ if environ is None else environ
        key = environ.get("SCENARIO_API_KEY")
        secret = environ.get("SCENARIO_API_SECRET")
    else:
        raise ValueError("Unknown credential source")
    return Credentials((key or "").strip(), (secret or "").strip())


@dataclass(frozen=True)
class Paths:
    state_dir: pathlib.Path
    cache_dir: pathlib.Path
    output_dir: pathlib.Path

    @property
    def models_cache_dir(self):
        return self.cache_dir / "models"

    @property
    def registry_file(self):
        return self.state_dir / "jobs.json"

    def output_for(self, kind, when=None):
        """`<output>/<kind>/<YYYYMMDD>/`: one folder per kind and per day, so a Downloads folder synced to Dropbox stays browsable."""
        when = when or dt.datetime.now()
        return self.output_dir / KIND_SUBDIR.get(kind, "other") / f"{when:%Y%m%d}"


def ext_for_mime(mime):
    if not mime:
        return "bin"
    return _MIME_EXT.get(mime.split(";")[0].strip().lower(), "bin")


def slug(text, limit=40):
    text = str(text or "")
    if text.startswith("model_"):
        text = text[len("model_") :]
    text = re.sub(r"[^A-Za-z0-9]+", "-", text).strip("-").lower()
    return text[:limit].rstrip("-") or "model"


def output_filename(kind, model_id, job_id, index, ext, when=None, asset_id=None):
    """`20260828_230353_hitem-3d-split_asset_ccpDR7Ga1…_00.glb`: the Scenario asset id sits in the name so a file
    on disk can be matched to its asset in the web app (product decision). Without an asset id, the short job id."""
    when = when or dt.datetime.now()
    tag = asset_id if asset_id else (job_id or "job")[-9:]
    return f"{when:%Y%m%d_%H%M%S}_{slug(model_id)}_{tag}_{index:02d}.{ext}"
