# SPDX-FileCopyrightText: 2026 Blender Master contributors
# SPDX-License-Identifier: GPL-3.0-or-later
"""HTTP routes that mirror the Scenario v1 API paths the addon's SDK client calls."""

import json
import logging
import re
import threading
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from . import catalog
from .store import new_id, now, safe_id

log = logging.getLogger("blender_master.local_server")

MAX_BODY = 512 * 1024**2
_ZERO_COST = {"creativeUnitsCost": 0, "creativeUnitsDiscount": 0, "costDetails": {}}
TEAM = {"id": "team_local000000000000000000", "name": "Local"}
PROJECT = {"id": catalog.OWNER, "name": "Local", "teamId": TEAM["id"]}
_MIME_OF_SUFFIX = {
    "png": "image/png",
    "jpg": "image/jpeg",
    "webp": "image/webp",
    "mp4": "video/mp4",
    "wav": "audio/wav",
    "mp3": "audio/mpeg",
    "glb": "model/gltf-binary",
    "txt": "text/plain",
}
_SPARK_STYLES = (
    "cinematic lighting, highly detailed",
    "soft natural light, clean composition",
    "dramatic contrast, rich colour",
    "stylized, painterly, vibrant",
    "photorealistic, sharp focus, 35mm",
)


class ApiError(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status
        self.message = message


def _param(values, *names, default=None):
    for name in names:
        if name in values:
            return values[name]
    return default


def _page(rows, params, wrapper, default_size=50):
    try:
        size = max(1, min(500, int(_param(params, "pageSize", "page_size", default=default_size))))
    except (TypeError, ValueError):
        size = default_size
    token = _param(params, "paginationToken", "pagination_token")
    try:
        start = int(token) if token else 0
    except ValueError:
        start = 0
    chunk = rows[start : start + size]
    following = start + size
    return {
        wrapper: chunk,
        "nextPaginationToken": str(following) if following < len(rows) else None,
    }


class Handler(BaseHTTPRequestHandler):
    server_version = "BlenderMasterLocal/1.0"
    protocol_version = "HTTP/1.1"

    @property
    def engine(self):
        return self.server.engine

    def log_message(self, fmt, *args):
        log.debug("%s %s", self.address_string(), fmt % args)

    # ------------------------------------------------------------ plumbing

    def _send(self, status, body=b"", content_type="application/json", headers=None):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        for key, value in (headers or {}).items():
            self.send_header(key, value)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _json(self, status, value):
        self._send(status, json.dumps(value, ensure_ascii=False).encode())

    def _body(self):
        length = int(self.headers.get("Content-Length") or 0)
        if length > MAX_BODY:
            raise ApiError(413, "Request body is too large")
        return self.rfile.read(length) if length else b""

    def _json_body(self):
        raw = self._body()
        if not raw:
            return {}
        try:
            value = json.loads(raw)
        except ValueError:
            raise ApiError(400, "Request body is not valid JSON") from None
        if not isinstance(value, dict):
            raise ApiError(400, "Request body must be a JSON object")
        return value

    def _dispatch(self):
        parts = urllib.parse.urlsplit(self.path)
        path = parts.path
        query = {
            key: values if len(values) > 1 else values[0]
            for key, values in urllib.parse.parse_qs(parts.query, keep_blank_values=True).items()
        }
        try:
            if path.startswith("/files/"):
                return self._file(path)
            if path.startswith("/upload-parts/"):
                return self._upload_part(path)
            if path in ("/", "/health"):
                return self._json(200, {"status": "ok", "service": "blender-master-local"})
            if not path.startswith("/v1/"):
                raise ApiError(404, "Not found")
            if not self._authorized():
                raise ApiError(401, "Unauthorized: send the API key and secret")
            self._api(self.command, path[3:], query)
        except ApiError as error:
            self._json(error.status, {"message": error.message, "status": error.status})
        except BrokenPipeError:
            pass
        except Exception:
            log.exception("Local API request failed")
            self._json(500, {"message": "Internal server error", "status": 500})

    do_GET = do_POST = do_PUT = do_DELETE = do_PATCH = do_HEAD = lambda self: self._dispatch()

    def _authorized(self):
        header = self.headers.get("Authorization") or ""
        scheme, _, value = header.partition(" ")
        return scheme.lower() in {"basic", "bearer"} and bool(value.strip())

    # ------------------------------------------------------------ files and parts

    def _file(self, path):
        match = re.fullmatch(r"/files/([A-Za-z0-9_-]+)/([A-Za-z0-9._-]+)", path)
        if not match or self.command not in ("GET", "HEAD"):
            raise ApiError(404, "Not found")
        asset_id, name = match.groups()
        record = self.engine.store.get("assets", asset_id)
        if record is None or record.get("fileName") != name:
            raise ApiError(404, "Not found")
        data = self.engine.store.file_path(asset_id, name).read_bytes()
        etag = '"' + record.get("sha256", "")[:32] + '"'
        mime = record.get("mimeType") or _MIME_OF_SUFFIX.get(name.rsplit(".", 1)[-1], "")
        headers = {"ETag": etag, "Accept-Ranges": "bytes", "Cache-Control": "private"}
        span = self.headers.get("Range")
        if_range = self.headers.get("If-Range")
        if span and (if_range is None or if_range == etag):
            match = re.fullmatch(r"bytes=(\d+)-(\d*)", span.strip())
            if match:
                start = int(match.group(1))
                end = int(match.group(2)) if match.group(2) else len(data) - 1
                if start >= len(data) or end < start:
                    headers["Content-Range"] = f"bytes */{len(data)}"
                    return self._send(416, b"", mime, headers)
                end = min(end, len(data) - 1)
                headers["Content-Range"] = f"bytes {start}-{end}/{len(data)}"
                return self._send(206, data[start : end + 1], mime, headers)
        return self._send(200, data, mime or "application/octet-stream", headers)

    def _upload_part(self, path):
        match = re.fullmatch(r"/upload-parts/([A-Za-z0-9_-]+)/(\d{1,5})", path)
        if not match or self.command != "PUT":
            raise ApiError(404, "Not found")
        upload_id, number = match.group(1), int(match.group(2))
        record = self.engine.store.get("uploads", upload_id)
        if record is None or record["status"] != "pending" or number > record["partsCount"]:
            raise ApiError(404, "Not found")
        data = self._body()
        target = self.engine.store.part_path(upload_id, number)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
        self._send(200, b"", "text/plain", {"ETag": f'"{number:05d}-{len(data)}"'})

    # ------------------------------------------------------------ API

    def _api(self, method, path, query):
        segments = [urllib.parse.unquote(s) for s in path.strip("/").split("/")]
        head = segments[0] if segments else ""
        body = self._json_body() if method in ("POST", "PUT", "PATCH", "DELETE") else {}
        params = {**body, **query}

        if head == "teams" and method == "GET":
            if len(segments) == 1:
                return self._json(200, {"teams": [TEAM], "nextPaginationToken": None})
            return self._json(200, {"team": TEAM})
        if head == "projects" and method == "GET":
            if len(segments) == 1:
                return self._json(200, {"projects": [PROJECT], "nextPaginationToken": None})
            return self._json(200, {"project": PROJECT})

        if head == "models":
            return self._models(method, segments, params)
        if head == "assets":
            return self._assets(method, segments, params, body)
        if head == "search" and segments[1:] == ["assets"]:
            return self._search(params)
        if head == "collections":
            return self._collections(method, segments, params, body)
        if head == "jobs":
            return self._jobs(method, segments, params, body)
        if head == "uploads":
            return self._uploads(method, segments, body)
        if head == "generate":
            return self._generate(method, segments, params, body, query)
        if head == "workflows":
            if method == "GET" and len(segments) == 1:
                return self._json(200, {"workflows": [], "nextPaginationToken": None})
            raise ApiError(404, "Workflows are not available on the local server")
        raise ApiError(404, f"The local server does not provide /{path.strip('/')}")

    def _models(self, method, segments, params):
        if method == "GET" and len(segments) == 1:
            privacy = _param(params, "privacy", default="public")
            rows = catalog.models() if privacy == "public" else []
            return self._json(200, _page(rows, params, "models", 100))
        if method == "POST" and segments[1:] == ["get-bulk"]:
            ids = _param(params, "modelIds", "model_ids", default=[]) or []
            rows = [m for m in (catalog.model(i) for i in ids) if m is not None]
            return self._json(200, {"models": rows})
        if method == "GET" and len(segments) >= 2:
            record = catalog.model(segments[1])
            if record is None:
                raise ApiError(404, "Model not found")
            if len(segments) == 2:
                return self._json(200, {"model": record})
            if segments[2] == "description":
                return self._json(200, {"description": record["shortDescription"]})
            if segments[2] == "examples":
                return self._json(200, {"examples": [], "assets": []})
        raise ApiError(404, "Not found")

    def _assets(self, method, segments, params, body):
        engine = self.engine
        if method == "GET" and len(segments) == 1:
            if _param(params, "privacy") == "public":
                rows = []
            else:
                rows = sorted(
                    engine.store.all("assets"), key=lambda r: r["createdAt"], reverse=True
                )
                collection = _param(params, "collectionId", "collection_id")
                if collection:
                    rows = [r for r in rows if collection in r.get("collectionIds", [])]
                kind = _param(params, "type", "types")
                if isinstance(kind, str):
                    rows = [r for r in rows if r["metadata"].get("type") == kind]
            page = _page([engine.asset_view(r) for r in rows], params, "assets", 50)
            return self._json(200, page)
        if method == "POST" and segments[1:] == ["get-bulk"]:
            ids = _param(params, "assetIds", "asset_ids", default=[]) or []
            seen, rows = set(), []
            for identifier in ids:
                if identifier in seen or not safe_id(identifier):
                    continue
                seen.add(identifier)
                record = engine.store.get("assets", identifier)
                if record is not None:
                    rows.append(engine.asset_view(record))
            return self._json(200, {"assets": rows})
        if len(segments) == 2 and method == "GET":
            record = engine.store.get("assets", segments[1]) if safe_id(segments[1]) else None
            if record is None:
                raise ApiError(404, "Asset not found")
            return self._json(200, {"asset": engine.asset_view(record)})
        if len(segments) == 3 and segments[2] == "tags" and method in ("PUT", "POST"):
            added = [t for t in body.get("add") or [] if isinstance(t, str)]
            deleted = [t for t in body.get("delete") or [] if isinstance(t, str)]
            result = {}

            def change(record):
                tags = list(record.get("tags") or [])
                result["added"] = [t for t in added if t not in tags]
                result["deleted"] = [t for t in deleted if t in tags]
                tags = [t for t in tags if t not in deleted] + result["added"]
                record.update(tags=tags, updatedAt=now())

            if engine.store.update("assets", segments[1], change) is None:
                raise ApiError(404, "Asset not found")
            return self._json(200, result)
        raise ApiError(404, "Not found")

    def _search(self, params):
        query = str(_param(params, "query", default="") or "").lower()
        limit = int(_param(params, "limit", default=40) or 40)
        offset = int(_param(params, "offset", default=0) or 0)
        if _param(params, "public") in (True, "true"):
            hits = []
        else:
            rows = sorted(
                self.engine.store.all("assets"), key=lambda r: r["createdAt"], reverse=True
            )
            words = query.split()

            def text(r):
                m = r.get("metadata", {})
                return " ".join(
                    str(v) for v in (m.get("prompt"), m.get("name"), m.get("modelId"), *r["tags"])
                ).lower()

            hits = [r for r in rows if all(w in text(r) for w in words)]
        page = [self.engine.asset_view(r) for r in hits[offset : offset + limit]]
        return self._json(200, {"hits": page, "estimatedTotalHits": len(hits), "offset": offset})

    def _collections(self, method, segments, params, body):
        store = self.engine.store
        if len(segments) == 1:
            if method == "GET":
                rows = sorted(store.all("collections"), key=lambda r: r["createdAt"])
                return self._json(200, _page(rows, params, "collections", 50))
            if method == "POST":
                name = body.get("name")
                if not isinstance(name, str) or not name.strip():
                    raise ApiError(400, "A collection name is required")
                stamp = now()
                record = {
                    "id": new_id("collection"),
                    "name": name,
                    "ownerId": catalog.OWNER,
                    "createdAt": stamp,
                    "updatedAt": stamp,
                    "assetCount": 0,
                    "modelCount": 0,
                    "itemCount": 0,
                }
                store.put("collections", record["id"], record)
                return self._json(200, {"collection": record})
        identifier = segments[1] if safe_id(segments[1]) else None
        record = store.get("collections", identifier) if identifier else None
        if record is None:
            raise ApiError(404, "Collection not found")
        if len(segments) == 2:
            if method == "GET":
                return self._json(200, {"collection": record})
            if method == "PUT" and isinstance(body.get("name"), str):
                record = store.update(
                    "collections", identifier, lambda r: r.update(name=body["name"])
                )
                return self._json(200, {"collection": record})
            if method == "DELETE":
                for asset in store.all("assets"):
                    if identifier in asset.get("collectionIds", []):
                        store.update(
                            "assets",
                            asset["id"],
                            lambda r: r["collectionIds"].remove(identifier),
                        )
                store.delete("collections", identifier)
                return self._json(200, {"collection": record})
        if len(segments) == 3 and segments[2] == "assets" and method in ("PUT", "DELETE"):
            ids = body.get("assetIds") or []
            if not isinstance(ids, list) or not all(isinstance(i, str) for i in ids):
                raise ApiError(400, "assetIds must be a list")
            assets = [store.get("assets", i) if safe_id(i) else None for i in ids]
            if any(a is None for a in assets):
                raise ApiError(404, "Asset not found")
            adding = method == "PUT"
            if adding and any(identifier in a["collectionIds"] for a in assets):
                raise ApiError(400, "Some assets are already in the collection")

            def change(asset):
                if adding and identifier not in asset["collectionIds"]:
                    asset["collectionIds"].append(identifier)
                elif not adding and identifier in asset["collectionIds"]:
                    asset["collectionIds"].remove(identifier)

            for i in ids:
                store.update("assets", i, change)
            count = sum(identifier in a.get("collectionIds", []) for a in store.all("assets"))
            record = store.update(
                "collections",
                identifier,
                lambda r: r.update(assetCount=count, itemCount=count, updatedAt=now()),
            )
            return self._json(200, {"collection": record})
        raise ApiError(404, "Not found")

    def _jobs(self, method, segments, params, body):
        engine = self.engine
        if method == "GET" and len(segments) == 1:
            rows = sorted(engine.store.all("jobs"), key=lambda r: r["createdAt"], reverse=True)
            types = _param(params, "types", "type")
            if types:
                wanted = set(types if isinstance(types, list) else str(types).split(","))
                rows = [r for r in rows if r["jobType"] in wanted]
            status = _param(params, "status")
            if status:
                rows = [r for r in rows if r["status"] == status]
            return self._json(200, _page(rows, params, "jobs", 50))
        if len(segments) >= 2:
            job = engine.store.get("jobs", segments[1]) if safe_id(segments[1]) else None
            if job is None:
                raise ApiError(404, "Job not found")
            if method == "GET" and len(segments) == 2:
                return self._json(200, {"job": job})
            if method == "POST" and segments[2:] == ["action"]:
                if body.get("action") != "cancel":
                    raise ApiError(400, "Only the cancel action is supported")
                return self._json(200, {"job": engine.cancel(job["jobId"])})
        raise ApiError(404, "Not found")

    def _uploads(self, method, segments, body):
        engine = self.engine
        if method == "POST" and len(segments) == 1:
            return self._json(200, {"upload": engine.create_upload(body)})
        if len(segments) >= 2:
            record = engine.store.get("uploads", segments[1]) if safe_id(segments[1]) else None
            if record is None:
                raise ApiError(404, "Upload not found")
            if method == "GET" and len(segments) == 2:
                return self._json(200, {"upload": engine.upload_view(record)})
            if method == "POST" and segments[2:] == ["action"]:
                if body.get("action") != "complete":
                    raise ApiError(400, "Only the complete action is supported")
                return self._json(200, {"upload": engine.complete_upload(record["id"])})
        raise ApiError(404, "Not found")

    def _generate(self, method, segments, params, body, query):
        if method != "POST" or len(segments) < 2:
            raise ApiError(404, "Not found")
        dry_run = str(_param(query, "dryRun", "dry_run", default="")).lower() in ("true", "api")
        action = segments[1]
        if action == "custom" and len(segments) == 3:
            model_id = segments[2]
            if catalog.model(model_id) is None:
                raise ApiError(404, "Model not found")
            if dry_run:
                return self._json(269, dict(_ZERO_COST))
            job = self.engine.submit_model(model_id, body)
            return self._json(200, {"job": job})
        if action in ("prompt", "translate"):
            prompt = str(body.get("prompt") or "").strip()
            if dry_run:
                return self._json(269, dict(_ZERO_COST))
            if action == "translate":
                job = self.engine.text_job(
                    "translate", {"prompt": prompt}, {"translation": prompt or " "}
                )
            else:
                count = max(1, min(5, int(body.get("numResults") or 1)))
                base = prompt or "a detailed scene"
                prompts = [f"{base}, {_SPARK_STYLES[i % len(_SPARK_STYLES)]}" for i in range(count)]
                job = self.engine.text_job(
                    "generate-prompt",
                    {k: v for k, v in body.items() if k in ("mode", "prompt", "numResults")},
                    {"prompts": prompts},
                )
            return self._json(200, {"job": job})
        raise ApiError(404, f"The local server does not provide /generate/{action}")


class LocalServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, address, engine):
        super().__init__(address, Handler)
        self.engine = engine


class Handle:
    """A running local server: ``base_url``, ``origin``, ``port`` and ``stop()``."""

    def __init__(self, server, thread):
        self._server = server
        self._thread = thread
        host, port = server.server_address[:2]
        self.port = port
        self.origin = f"http://{host}:{port}"
        self.base_url = f"{self.origin}/v1"
        self.engine = server.engine

    def stop(self):
        self._server.shutdown()
        self._server.server_close()
        self.engine.close()
        self._thread.join(timeout=5)

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.stop()


def serve(engine, host="127.0.0.1", port=0):
    if host not in ("127.0.0.1", "localhost"):
        raise ValueError("The local server binds to loopback only")
    server = LocalServer((host, port), engine)
    bound_host, bound_port = server.server_address[:2]
    engine.origin = f"http://{bound_host}:{bound_port}"
    thread = threading.Thread(target=server.serve_forever, name="bm-local-server", daemon=True)
    thread.start()
    return Handle(server, thread)
