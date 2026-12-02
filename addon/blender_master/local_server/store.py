# SPDX-FileCopyrightText: 2026 Blender Master contributors
# SPDX-License-Identifier: GPL-3.0-or-later
"""Durable JSON records and media files under one data directory."""

import copy
import datetime as dt
import json
import os
import re
import secrets
import threading
from pathlib import Path

KINDS = ("assets", "jobs", "uploads", "collections")
_ALPHABET = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"
_SAFE_ID = re.compile(r"[A-Za-z0-9_-]{1,128}")
_SAFE_NAME = re.compile(r"[A-Za-z0-9._-]{1,128}")


def now():
    moment = dt.datetime.now(dt.UTC)
    return moment.strftime("%Y-%m-%dT%H:%M:%S.") + f"{moment.microsecond // 1000:03d}Z"


def new_id(prefix):
    return prefix + "_" + "".join(secrets.choice(_ALPHABET) for _ in range(24))


def safe_id(value):
    return isinstance(value, str) and _SAFE_ID.fullmatch(value) is not None


def safe_name(value):
    return (
        isinstance(value, str)
        and _SAFE_NAME.fullmatch(value) is not None
        and value not in {".", ".."}
    )


class Store:
    """In-memory records written through to `<root>/records/<kind>/<id>.json`."""

    def __init__(self, root):
        self.root = Path(root).expanduser()
        self.lock = threading.RLock()
        self._records = {kind: {} for kind in KINDS}
        for kind in KINDS:
            folder = self.root / "records" / kind
            folder.mkdir(parents=True, exist_ok=True)
            for path in folder.glob("*.json"):
                try:
                    record = json.loads(path.read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    continue
                key = record.get("jobId") if kind == "jobs" else record.get("id")
                if safe_id(key):
                    self._records[kind][key] = record
        (self.root / "files").mkdir(parents=True, exist_ok=True)
        (self.root / "parts").mkdir(parents=True, exist_ok=True)

    def get(self, kind, key):
        with self.lock:
            record = self._records[kind].get(key)
            return copy.deepcopy(record) if record is not None else None

    def all(self, kind):
        with self.lock:
            return [copy.deepcopy(r) for r in self._records[kind].values()]

    def put(self, kind, key, record):
        if not safe_id(key):
            raise ValueError("Unsafe record identifier")
        with self.lock:
            self._records[kind][key] = copy.deepcopy(record)
            path = self.root / "records" / kind / f"{key}.json"
            temporary = path.with_suffix(".tmp")
            temporary.write_text(json.dumps(record, ensure_ascii=False), encoding="utf-8")
            os.replace(temporary, path)
        return record

    def delete(self, kind, key):
        with self.lock:
            self._records[kind].pop(key, None)
            (self.root / "records" / kind / f"{key}.json").unlink(missing_ok=True)

    def update(self, kind, key, change):
        """Apply ``change(record)`` under the lock and save; returns the new record."""
        with self.lock:
            record = self.get(kind, key)
            if record is None:
                return None
            change(record)
            return self.put(kind, key, record)

    # ------------------------------------------------------------ files

    def file_path(self, asset_id, name):
        if not safe_id(asset_id) or not safe_name(name):
            raise ValueError("Unsafe file path")
        return self.root / "files" / asset_id / name

    def write_file(self, asset_id, name, data):
        path = self.file_path(asset_id, name)
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_name(path.name + ".part")
        temporary.write_bytes(data)
        os.replace(temporary, path)
        return path

    def part_path(self, upload_id, number):
        if not safe_id(upload_id) or type(number) is not int or not 1 <= number <= 10000:
            raise ValueError("Unsafe upload part")
        return self.root / "parts" / upload_id / f"{number:05d}"
