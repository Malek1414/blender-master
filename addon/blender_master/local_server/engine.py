# SPDX-FileCopyrightText: 2026 Blender Master contributors
# SPDX-License-Identifier: GPL-3.0-or-later
"""Jobs, assets, uploads and collections behind the local API."""

import hashlib
import logging
import threading
import traceback
from concurrent.futures import ThreadPoolExecutor

from . import catalog
from .backends import (
    Canceled,
    ComfyBackend,
    Context,
    JobFailed,
    MissingWeights,
    ProceduralBackend,
    Unreachable,
)
from .store import Store, new_id, now, safe_id

log = logging.getLogger("blender_master.local_server")

ACTIVE = ("pending", "queued", "warming-up", "in-progress", "finalizing")
_KIND_OF_MIME = (
    ("image/", "image"),
    ("video/", "video"),
    ("audio/", "audio"),
    ("model/", "3d"),
    ("text/", "text"),
)
_EXTENSIONS = {
    "image/png": "png",
    "image/jpeg": "jpg",
    "image/webp": "webp",
    "video/mp4": "mp4",
    "audio/wav": "wav",
    "audio/x-wav": "wav",
    "audio/mpeg": "mp3",
    "model/gltf-binary": "glb",
    "text/plain": "txt",
}


def kind_of(mime):
    for prefix, kind in _KIND_OF_MIME:
        if mime.startswith(prefix):
            return kind
    return "asset"


class Engine:
    def __init__(self, data_dir, *, backend="auto", comfyui_url=None, weights=None, workers=1):
        if backend not in {"auto", "procedural", "comfyui"}:
            raise ValueError("Choose the auto, procedural or comfyui backend")
        self.store = Store(data_dir)
        self.mode = backend
        self.procedural = ProceduralBackend()
        self.comfy = ComfyBackend(comfyui_url, weights) if comfyui_url else None
        self.origin = None  # set by the server once it is bound
        self._cancel = set()
        self._lock = threading.Lock()
        self._pool = ThreadPoolExecutor(max_workers=workers, thread_name_prefix="bm-job")
        for job in self.store.all("jobs"):
            if job.get("status") in ACTIVE:
                self._pool.submit(self._run, job["jobId"])

    def close(self):
        self._pool.shutdown(wait=False, cancel_futures=True)

    # ------------------------------------------------------------ records

    def asset_view(self, record):
        """Attach the current download URL; stored records keep only the file name."""
        if record is None:
            return None
        record = dict(record)
        name = record.pop("fileName", None)
        if name and self.origin:
            record["url"] = f"{self.origin}/files/{record['id']}/{name}"
        return record

    def create_asset(self, data, mime, *, name, asset_type, job=None, extra=None,
                     width=None, height=None, parent=None, collections=(), source="inference"):  # fmt: skip
        identifier = new_id("asset")
        extension = _EXTENSIONS.get(mime, "bin")
        stem = "".join(c for c in name.rsplit(".", 1)[0] if c.isalnum() or c in "-_")[:60]
        file_name = f"{stem or 'file'}.{extension}"
        self.store.write_file(identifier, file_name, data)
        stamp = now()
        properties = {"size": len(data)}
        if width and height:
            properties.update(width=width, height=height)
        metadata = {"type": asset_type, "kind": kind_of(mime), "name": name}
        if job is not None:
            metadata.update(
                parentJobId=job["jobId"],
                modelId=job["metadata"]["input"].get("modelId"),
                prompt=job["metadata"]["input"].get("prompt"),
            )
        if parent:
            metadata["parentId"] = parent
        metadata.update(extra or {})
        record = {
            "id": identifier,
            "ownerId": catalog.OWNER,
            "authorId": catalog.AUTHOR,
            "createdAt": stamp,
            "updatedAt": stamp,
            "status": "success",
            "kind": kind_of(mime),
            "mimeType": mime,
            "privacy": "private",
            "source": source,
            "tags": [],
            "collectionIds": list(collections),
            "properties": properties,
            "metadata": metadata,
            "fileName": file_name,
            "sha256": hashlib.sha256(data).hexdigest(),
        }
        self.store.put("assets", identifier, record)
        return record

    # ------------------------------------------------------------ jobs

    def _new_job(self, job_type, inputs):
        stamp = now()
        job = {
            "jobId": new_id("job"),
            "jobType": job_type,
            "billing": {"cuCost": 0, "cuDiscount": 0, "cuCostDetails": {}},
            "metadata": {"input": inputs, "assetIds": []},
            "ownerId": catalog.OWNER,
            "authorId": catalog.AUTHOR,
            "createdAt": stamp,
            "updatedAt": stamp,
            "status": "pending",
            "statusHistory": [{"status": "pending", "date": stamp}],
            "progress": 0,
        }
        self.store.put("jobs", job["jobId"], job)
        return job

    def _set_status(self, job_id, status, **changes):
        def change(job):
            stamp = now()
            if job["status"] != status:
                job["statusHistory"].append({"status": status, "date": stamp})
            job["status"] = status
            job["updatedAt"] = stamp
            metadata = changes.pop("metadata", None)
            if metadata:
                job["metadata"].update(metadata)
            job.update(changes)

        return self.store.update("jobs", job_id, change)

    def submit_model(self, model_id, payload):
        inputs = {"modelId": model_id, **payload}
        job = self._new_job("custom", inputs)
        self._set_status(job["jobId"], "queued")
        self._pool.submit(self._run, job["jobId"])
        return self.store.get("jobs", job["jobId"])

    def text_job(self, job_type, inputs, output):
        """Prompt Spark and translation: finished at once, text in metadata.output."""
        job = self._new_job(job_type, inputs)
        self._set_status(job["jobId"], "in-progress")
        return self._set_status(job["jobId"], "success", progress=1, metadata={"output": output})

    def cancel(self, job_id):
        job = self.store.get("jobs", job_id)
        if job is None:
            return None
        with self._lock:
            self._cancel.add(job_id)
        if job["status"] in ("pending", "queued"):
            return self._set_status(job_id, "canceled")
        return job

    def _backend(self):
        if self.mode == "procedural" or self.comfy is None:
            return self.procedural
        if self.mode == "comfyui":
            return self.comfy
        return self.comfy if self.comfy.available() else self.procedural

    def _inputs(self, params):
        """Resolve asset IDs (and lists of them) in the payload to stored file bytes."""
        files = {}
        for name, value in params.items():
            values = value if isinstance(value, list) else [value]
            found = []
            for item in values:
                if isinstance(item, str) and item.startswith("asset_") and safe_id(item):
                    record = self.store.get("assets", item)
                    if record is None:
                        raise JobFailed(f"Input asset {item} was not found on the local server")
                    path = self.store.file_path(item, record["fileName"])
                    found.append((path.read_bytes(), record["mimeType"]))
            if found:
                files[name] = found
        return files

    def _run(self, job_id):
        job = self.store.get("jobs", job_id)
        if job is None or job["status"] not in ACTIVE:
            return
        with self._lock:
            if job_id in self._cancel:
                self._set_status(job_id, "canceled")
                return
        params = dict(job["metadata"]["input"])
        model_id = params.pop("modelId", None)
        self._set_status(job_id, "in-progress", progress=0.01)

        def progress(fraction):
            fraction = round(max(0.0, min(0.99, float(fraction))), 3)
            self.store.update("jobs", job_id, lambda j: j.update(progress=fraction))

        def canceled():
            with self._lock:
                return job_id in self._cancel

        backend = self._backend()
        notes = {"backend": backend.name}
        try:
            context = Context(self._inputs(params), progress, canceled)
            try:
                outputs = backend.run(model_id, params, context)
            except (MissingWeights, Unreachable, OSError) as error:
                if self.mode != "auto" or backend is self.procedural:
                    raise
                notes = {
                    "backend": "procedural",
                    "fallbackReason": getattr(error, "detail", None) or str(error),
                }
                outputs = self.procedural.run(model_id, params, context)
            if canceled():
                raise Canceled()
            self._set_status(job_id, "finalizing", progress=0.99)
            job = self.store.get("jobs", job_id)
            ids = []
            for output in outputs:
                parent = ids[output.parent] if output.parent is not None else None
                record = self.create_asset(
                    output.data,
                    output.mime,
                    name=output.name,
                    asset_type=output.asset_type,
                    job=job,
                    width=output.width,
                    height=output.height,
                    parent=parent,
                    extra=output.extra,
                )
                ids.append(record["id"])
            self._set_status(
                job_id, "success", progress=1, metadata={"assetIds": ids, "local": notes}
            )
        except Canceled:
            self._set_status(job_id, "canceled")
        except JobFailed as error:
            metadata = {"error": error.error, "local": notes}
            if error.hint:
                metadata["hint"] = error.hint
            if error.detail:
                metadata["errorDetails"] = error.detail
            self._set_status(job_id, "failure", metadata=metadata)
        except Exception:
            log.error("Local job %s failed:\n%s", job_id, traceback.format_exc())
            self._set_status(
                job_id,
                "failure",
                metadata={
                    "error": "The local generation failed",
                    "hint": "See the local server log for details",
                    "local": notes,
                },
            )
        finally:
            with self._lock:
                self._cancel.discard(job_id)

    # ------------------------------------------------------------ uploads

    def create_upload(self, body):
        identifier = new_id("upload")
        parts = body.get("parts") or 1
        try:
            parts = max(1, min(10000, int(parts)))
        except (TypeError, ValueError):
            parts = 1
        stamp = now()
        record = {
            "id": identifier,
            "authorId": catalog.AUTHOR,
            "ownerId": catalog.OWNER,
            "createdAt": stamp,
            "updatedAt": stamp,
            "fileName": str(body.get("fileName") or "upload"),
            "originalFileName": str(body.get("fileName") or "upload"),
            "kind": body.get("kind") or "asset",
            "source": "multipart",
            "status": "pending",
            "contentType": body.get("contentType") or "application/octet-stream",
            "fileSize": body.get("fileSize"),
            "partsCount": parts,
            "assetOptions": body.get("assetOptions") or {},
        }
        self.store.put("uploads", identifier, record)
        return self.upload_view(record)

    def upload_view(self, record):
        record = dict(record)
        if record.get("status") == "pending" and self.origin:
            record["parts"] = [
                {
                    "number": n,
                    "url": f"{self.origin}/upload-parts/{record['id']}/{n}",
                    "expires": "2099-01-01T00:00:00.000Z",
                }
                for n in range(1, record["partsCount"] + 1)
            ]
        return record

    def complete_upload(self, upload_id):
        record = self.store.get("uploads", upload_id)
        if record is None:
            return None
        if record["status"] != "pending":
            return self.upload_view(record)
        chunks = []
        for n in range(1, record["partsCount"] + 1):
            path = self.store.part_path(upload_id, n)
            if not path.exists():
                return self._upload_failed(upload_id, f"Upload part {n} was not received")
            chunks.append(path.read_bytes())
        data = b"".join(chunks)
        size = record.get("fileSize")
        if isinstance(size, (int, float)) and int(size) != len(data):
            return self._upload_failed(upload_id, "The uploaded size does not match")
        options = record.get("assetOptions") or {}
        from .media import image_size

        dims = image_size(data) or (None, None)
        asset = self.create_asset(
            data,
            record["contentType"],
            name=record["fileName"],
            asset_type="uploaded",
            width=dims[0],
            height=dims[1],
            parent=options.get("parentId"),
            collections=options.get("collectionIds") or (),
            source="upload",
        )
        for n in range(1, record["partsCount"] + 1):
            self.store.part_path(upload_id, n).unlink(missing_ok=True)

        def change(r):
            r.update(status="imported", entityId=asset["id"], updatedAt=now())

        return self.upload_view(self.store.update("uploads", upload_id, change))

    def _upload_failed(self, upload_id, message):
        def change(r):
            r.update(status="failed", errorMessage=message, updatedAt=now())

        return self.upload_view(self.store.update("uploads", upload_id, change))
