# Signed result downloads

`blender_master.core.jobs.transfers` provides a synchronous, bpy-free storage primitive
for application-owned workers. It does not contact Scenario API endpoints;
those remain the shared SDK adapter's responsibility. SDK 2.5.0 returns storage
URLs but does not transfer their bytes. This module uses Python's HTTPS transport
and the already bundled certifi certificate authorities, adding no dependency.

## Trust and boundaries

The caller supplies a `StoragePolicy` containing exact, reviewed HTTPS storage
hostnames. There is deliberately no default allowlist: deriving the policy from
an incoming URL defeats the check. Hosts and their DNS infrastructure must be
trusted. The policy rejects alternate ports, user credentials, fragments,
non-ASCII URLs, control characters and backslashes. Wildcards, IP literals and
local hostnames cannot be configured. IDN names must use their explicit ASCII
representation. This is a host policy, not a defense against compromised trusted
DNS or hosts.

The downloader sends only a GET, identity encoding and connection-close header,
plus `Range` and `If-Range` when it [resumes](#transfer-lane-retries-and-resume).
It has no Scenario credentials, cookie jar, netrc, proxy configuration or URL
logging. Each call is one attempt; only result commands retry, with a fresh URL.
At most two HTTP 301/302/303/307/308 redirects may be followed. Each Location
must be an absolute HTTPS URL that passes the original storage policy and keeps
the original hostname; relative URLs, cross-host hops (including another
configured host), loops and malformed destinations are rejected. Each hop uses
a fresh credential-free connection, the same total deadline and a fresh
online-permission check. Redirect bodies are not read and
responses/connections are closed before continuing. Final size/digest checks
and atomic publication are unchanged. This accommodates same-host CDN delivery
redirects without retrying generation or deriving new trusted hosts. TLS
verifies the hostname and bundled certificate authorities; ambient
certificate/key-log environment variables are ignored. Status 200 is required,
or 206 for a resumed request. Content and transfer encodings are rejected;
compressed or chunked responses require a separately reviewed transport
contract. Exceptions exposed to callers and successful receipts omit the URL
and response body. Caller instrumentation must also avoid logging the input URL
or locals.

The caller must provide an online-access predicate reflecting Blender's actual
permission. Permission is checked before connecting, sending and reading, and
before publishing. Revocation cannot undo a socket operation already in progress.
Byte limits cover streams both with and without Content-Length. A socket timeout
bounds inactivity; an overall elapsed budget, which scales with the expected or
declared size, is checked between operations and reads. Body reads wait at most
half a second at a time, so permission and cancellation are rechecked even while
a server sends nothing. OS DNS resolution, the TLS handshake and waiting for
response headers are not interruptible that way; worker shutdown must account
for this limitation.

## Output and recovery

The root must already exist, be an absolute path without symlink components, and
remain privately owned with trusted ancestors for the whole operation. Blender
integration must create it under `bpy.utils.extension_path_user`; the primitive
never chooses an installed-extension or shared temporary directory. Names are
portable basenames, not paths. After validating the original root, Windows storage
operations use its extended-length drive or UNC path so scoped directories and
staging files can exceed legacy Win32 path limits. Verification can return that
extended path; this does not establish compatibility with a later Blender importer.
The directory layout and receipt names are unchanged.
The supplied root must already be accessible in its supplied path notation;
conversion protects descendants and does not repair an inaccessible root.
Win32 device paths are rejected instead of being reinterpreted as UNC roots.
Staging uses a private temporary subdirectory and
0600 file; completed bytes are fsynced before atomic, non-overwriting hard-link
publication in the same filesystem. A filesystem without hard-link support fails
closed. Directory metadata durability after sudden power loss is not guaranteed.

An optional expected byte count and SHA256 are checked before publication. A
call without an expected byte count needs a valid `Content-Length` instead, and
the streamed body must match it. A close-delimited body that ends early reads
exactly like a complete one, and Python's TLS layer also reports a peer close
without `close_notify` as the end of data, so a response with neither bound is
rejected as incomplete: nothing is published and no receipt is returned. With a
known expected size, a body without `Content-Length` must still match that size.
The returned immutable `DownloadedResult(name, size, sha256)` contains no URL. The
[job store](JOB_STORAGE.md) can persist this receipt; `verify_download` rehashes
it before explicit recovery or Blender application. Verification accepts only a
regular nonsymlink file with the saved size/digest, enforces a byte cap and checks
for changes during reading. It does not repair files or make service calls.
On Windows Python 3.12+, descriptor and path queries can give `ctime` different
meanings. Verification compares their creation timestamps while retaining the
descriptor's before/after metadata-change check, identity, size, mode and digest
checks. Other platforms retain their metadata-change timestamp comparison.
The caller must retain exclusive ownership of the private directory through
application; verification does not lock the file against later replacement.
A computed hash without a trusted expected digest proves local consistency, not
remote content authenticity. Existing files and symlinks are never replaced,
including competing publication from another worker.

Cleanup is attempted for ordinary failures and control exceptions. Once the
verified file is published, ordinary staging/response/connection cleanup failures
do not replace its successful receipt with a failed-transfer error. Control
exceptions still propagate. After cleanup failure or process death,
`.scenario-download-*` directories may remain. Once all the application's
transfer workers have stopped, recovery may remove those unreferenced staging
directories and explicitly retry a download using a freshly retrieved URL.
Never infer a finished job from a partial file or resubmit generation to repair
missing downloads. A crash between publication and receipt persistence requires
explicit file verification and reconciliation by the caller.

## Transfer lane, retries and resume

`JobWorkers` runs storage transfers, meaning result downloads and upload parts, on
their own lane: two `ScenarioTransfer` threads with a queue of 16. The job workers
therefore stay free for status polls and submissions while a large result
downloads, and preview work keeps its separate lane. A full transfer
queue refuses the command before it starts, as for the job queue.

Each result download gets a cancel event. **Stop download** (`stop_download` in
the Jobs panel and MCP) calls `JobSession.cancel_download(task)` for one
download; session retirement, which a credential, project or file change
causes, sets it for all of them and cancels queued ones. The
transfer stops at its next chunk or permission check, removes its private
staging and publishes nothing. The job is saved as `download_failed` with no
receipt for that asset, so an explicit download starts it again; receipts of
assets that finished earlier are kept. Upload parts take no cancel event:
interrupting a signed PUT would make the part uncertain.

The downloader reads the body with a 0.5-second socket timeout
(`POLL_INTERVAL`). After each timeout it checks the cancel event, Online Access
and the deadline, then reads again, so a download waiting on a server that sends
nothing stops within about half a second instead of after the 30-second socket
timeout. A separate inactivity clock keeps that limit: 30 seconds without a
byte end the attempt as a retryable stall. The standard `socket.SocketIO`
refuses every read after one timeout, so the response reads its body through a
small stream that calls `recv_into` directly; a timed-out read consumes nothing,
on plain and TLS sockets alike. Nothing touches the socket from another thread,
so this behaves the same on every operating system and cannot reach a reused
descriptor. A cancellation is final and never retryable, whether it is seen
after a timeout or between chunks. DNS resolution and waiting for response
headers still use the full socket timeout. Connecting, the TLS handshake included,
takes at most 5 seconds (`StoragePolicy.connect_timeout`) for each address of the
DNS answer in turn, for downloads and upload parts alike.

A download makes at most three attempts, waiting 1 second before the second and
3 seconds before the third. Before every
attempt it reads the asset again through `SDKAdapter.asset(original_assets=True)`
(SDK `assets.with_raw_response.retrieve`) for a fresh signed URL, and the
response must still match the saved manifest. Only transport failures retry: a
connection or TLS error, a non-success status such as an expired signature, a
body that ended short or a missed deadline. A failed SDK read of the asset
also uses up one attempt, keeping the staged bytes. A changed manifest, host,
size, encoding or digest, revoked Online Access and cancellation stop at once;
a failure that coincides with cancellation is still reported as that failure. The exact-host
policy, redirect rules and SHA-256 receipt apply to every attempt. After the
last failure the job is `download_failed` and **Resume download** restarts it.

Each attempt's elapsed budget is the larger of 300 seconds and the expected size
at 256 KiB/s, at most 30 minutes; 256 MiB, the default byte cap, gets 1024
seconds. Without an expected size, the budget follows the response's declared
`Content-Length` once its headers arrive.

The next attempt resumes the staged bytes only when the earlier reply carried a
strong ETag (a quoted value, not `W/`) and a complete byte count. It then sends
`Range: bytes=<staged size>-` with `If-Range: <that ETag>`. A 206 reply must
carry the same ETag and a `Content-Range` that starts at the staged size and
declares the same total; otherwise the attempt fails and the next one starts
from zero. A 200 reply, which a server sends when the ETag no longer matches or
it ignores ranges, replaces the staged bytes from zero. A missing or weak ETag,
a 416 reply, or a staged file whose size changed, also starts from zero. An
attempt that fails before any body byte, such as a 503 reply or a connection
error, keeps the staged bytes for the next one. The digest covers
the staged and the resumed bytes and is checked against the whole published
file, as for a single attempt. Staged bytes live only in a private
`.scenario-download-*` directory and only during the command; nothing partial is
published, receipted or kept after it ends.

## Active Image delivery

The runtime configures the selected `JobSession` with a private `shared-results`
directory below extension user state and an exact HTTPS host policy:
`cdn.cloud.scenario.com`, documented in Scenario's
[CDN guide](https://docs.scenario.com/get-started/documentation/content-delivery-network-cdn),
and `cdn.scenario.com`, used by the official
[asset retrieval guide](https://docs.scenario.com/get-started/content/retrieve-asset-url-by-asset-id).
The policy never derives hosts from incoming URLs. Download permission uses the
catalog's worker-safe online-access event, including credential retirement.

Shared model and workflow jobs, including Film tasks and recovered cloud jobs, use
SDK `jobs.retrieve` and `assets.retrieve` through the shared adapter, then this
credential-free downloader; generated text uses the
[full prompt text](#full-prompt-text) reader instead. The main-thread pump verifies
receipts before importing supported PNG/OpenEXR snapshots. Transfer and application
failures stop the pipeline and preserve saved results; they cannot repeat the paid
submission. Synthetic native tests exercise the real downloader with mocked HTTPS
bytes, exact saved digests, packed images, stale origins and failed transfers.
They do not establish live CDN or provider format acceptance.

## Untransformed result assets

The default `url` in an asset response is not always the stored file. For large
panoramas, such as upscale-skybox PNGs from 3072x1536 to 12288x6144, it served a
converted JPEG whose byte count differed from `properties.size`. Every download
and explicit retry then failed the exact size check. Result manifests, fresh
download URLs and complete text reads therefore call
`SDKAdapter.asset(identifier, original_assets=True)`. The pinned SDK sends the
documented `originalAssets=true` query, which "returns the original asset without
transformation"; this is SDK usage, not a raw fallback.

Read-only service checks found that the flag changed only `url`: `mimeType`,
`properties`, `metadata` and any `originalFileUrl` were identical. For every
owned asset sampled, including OBJ/MTL files with stale byte counts, both URLs
served identical bytes. A manifest saved from a default response keeps the same
MIME type and size, so a failed download resumes without regeneration. Cloud
history prompt previews and Library pages read metadata only and keep the
default request. Reads for a
[declared OpenEXR original](#declared-hdr-originals-and-360-projection) send the
same flag and still download `originalFileUrl`; the flag changes only the `url`
used by asset-file manifests. This does not establish Blender import of every
large panorama, provider format guarantees or HDRI originals: a live HDRi run
must also confirm that the flag leaves `originalMimeType` and `originalFileUrl`
unchanged.

## Recovery boundaries

Saved-job controls and MCP can resume downloads and reconcile interrupted
receipts; neither grants permission to apply a result in a restarted scene, which
needs a separately approved destination and reverified local receipts. The
[coordinator](JOB_COORDINATOR.md#result-retrieval-and-download-commands)
orchestrates saved manifests/receipts, retrieves fresh URLs for explicit retries
through the SDK and owns the interrupted-download recovery limits. Those commands
must bind the trusted asset response and receipt to the original
account/project/job/target. Live signed-storage acceptance and supported
OS/filesystem behavior remain separate from offline contracts.

SDK identifier-validation failures in result metadata retrieval become sanitized
`ResultError` exceptions without changing the saved manifest or starting downloads.


## Full prompt text

`ResultDownloader.download(max_bytes=...)` can impose a smaller per-request cap;
it cannot expand the configured storage policy. Prompt result recovery uses a
64 KiB cap for full text assets when their preview is incomplete, with exact
expected size and post-download digest verification. The cap applies to headers
and streamed bodies even without Content-Length. Each read owns private temporary
staging beneath the configured result root and removes it on success or failure.
The strings are returned to the caller; no local prompt cache or automatic paid
fallback is created. A process crash can leave private temporary staging for
later cleanup, as with other interrupted transfers.

[Model text recovery](JOB_COORDINATOR.md#model-text-recovery) uses the same
reader for one explicitly selected output. SDK 2.5.0 exposes text classification
as top-level `kind`, separately from `mimeType`; the old nested `type.kind` shape
does not qualify. An explicit `properties.hasFullPreview=true` permits the whole
preview; otherwise a bounded full-body read must succeed. There is no fallback
to a truncated prefix. Integral numeric byte counts are normalized to integers
before transfer. This reader returns text and leaves scene application to its
caller.

## Texture result semantics

The selected SDK 2.5.0's public `assets.with_raw_response.retrieve` response keeps
`mimeType` separate from `metadata.type`. The
[asset retrieval contract](https://docs.scenario.com/api/python/resources/assets/methods/retrieve)
names both fields. The shared adapter already preserves that response; no new
endpoint, raw fallback or service request is needed.

`result_metadata.texture_role` keeps only documented image texture categories:
base texture, albedo, normal, smoothness, roughness (3D map), metallic, height,
ambient occlusion and edge. These are semantic labels, not a complete PBR material
or a guarantee about channel layout, normal convention, seamlessness or color
space. MIME continues to select file handling and Blender validates actual bytes.
Missing, malformed or unknown optional metadata stays unclassified. A nonimage
file, including an archive with a texture label, never gets an image texture role.

The immutable manifest persists only this allowlisted role, not the raw metadata.
Known roles are rechecked when refreshing an unfinished asset's download URL;
a changed role stops before transfer. Old/unclassified manifests keep an unknown
role without blocking otherwise matching downloads or inferring a new role.
Receipt verification after restart does not contact Scenario to enrich metadata.

Explicit material application relies on it. It does not assign materials or
choose between multiple texture sets/variants; texture-set choice is
[#446](https://github.com/scenario-labs/blender-plugin/issues/446). A later
material approval must select unambiguous assets and the intended mesh targets;
role preservation alone does not authorize a scene mutation.

## GLB format copies on demand

Some 3D models also return their GLB as an OBJ with its MTL and one PNG per map, each
naming the GLB as its `metadata.parentId` ([result parents](JOB_STORAGE.md#result-parents)).
The GLB holds the same mesh with its maps embedded, so the manifest marks every OBJ, MTL
and texture-role image whose parent is a GLB result of the same job as `on_demand`
([schema 13](JOB_STORAGE.md#on-demand-copies)). Lineage decides, never a file
name or size. When a result descends from one of those copies, nothing is marked; a job
without that lineage, such as an OBJ package with no GLB, downloads every file.

The job's download skips on-demand copies and the job is `ready` once every other result
is saved. The copies stay in the manifest, so **Import alternate**, **Apply alternate
mesh edit** and **Apply saved material** are offered as before. Preparing one of them
checks the unit's members and resources, or the selected maps. When some are not saved,
`ModelJobs` queues `ResultCommands.fetch` for them on the transfer lane and refuses the
review with a note to choose the result again once the download finishes; MCP gets the
same text as an error. Nothing is queued while Online Access is off.

`fetch` holds the result transfer lock and requires a `ready`, `apply_failed` or
`applied` job at its observed revision. Each copy is downloaded like a job result, with
a fresh signed URL that is never saved, verified, and saved with `JobStore.record_fetch`,
which keeps the job state. **Stop download** stops it like a job download. A stopped or
failed fetch saves nothing partial and keeps the job state and earlier receipts;
choosing the result again starts it again. Until a map is saved, the material byte
limit counts its declared size and result previews leave it out.

## Declared HDR originals and 360 projection

SDK 2.5.0 documents that an HDRi skybox asset exposes a JPEG preview as `url` and
its `.exr` or `.hdr` file as `originalFileUrl`, labelled by `originalMimeType`.
The extension selects only the OpenEXR labels: when an image asset declares
`image/x-exr` or `image/aces` there, the manifest records
`source: original`, that media type, an `.exr` local name and an unknown expected
size: originals publish no size metadata. The download fetches `originalFileUrl`
through the same storage policy, online check, redirect rules and atomic
publication, with a 128 MiB cap matching the World file limit instead of a size
match. Because no size is known, the storage response must declare a valid
`Content-Length` within that cap and the body must match it. A response without
one ends in `download_failed` with nothing published and no receipt, and the same
resume command can retry it. The receipt digest then binds the saved bytes.
Radiance (`.hdr`), mesh, splat, video and non-WAV audio originals keep the
asset's own file and size.

Audio uses the same path. Scenario re-encodes every non-MP3 audio output to a
128 kb/s MP3 asset file (`url`, `mimeType: audio/mpeg`) and keeps the model's
file as the original. The MP3 is lossy and longer than the requested audio
because of encoder padding. When an audio asset declares `audio/wav` or
`audio/x-wav` as its original, the manifest records `source: original`, that
media type and a `.wav` local name
([schema 11](JOB_STORAGE.md#schema-11-wav-originals)). The download uses the same
128 MiB cap, about 11 minutes of 48 kHz 16-bit stereo, and the same
`Content-Length` rule. Sound-strip insertion and waveform previews check the WAV
container before use, as for any saved audio. Scenario API 2.138.0 also made
`POST /assets/{id}/download` return the original audio by default; the extension
does not call that endpoint.

A declared EXR or WAV original without a usable `originalFileUrl` fails before any
manifest is saved, so a retry can still choose the original; the preview or MP3 is
never saved in its place. Refreshing an unfinished download reuses the saved
manifest's choice. A saved original whose declaration or destination later
disappears, changes to another format or loses its projection stops before
transfer with `download_failed`. Manifests saved before
[schema 10](JOB_STORAGE.md#schema-10-declared-originals-and-lane-defaults) keep
downloading the file they recorded, even if Scenario now declares an original.

`result_metadata.panorama_projection` reports `equirectangular` only when an image
asset's `metadata.type` is `skybox-base-360`, `upscale-skybox` or `skybox-hdri`.
Filenames, dimensions, models and `skybox-3d` never set it, and an unclassified
saved result is never relabelled later, as for texture roles. The projection and
EXR container are labels for later review; Blender must still decode the file,
the World preflight still checks its 2:1 shape and no dynamic range is measured.
[World application](WORLD_APPLICATION.md) offers both original labels and applies
them only after its own OpenEXR container and color primaries checks; an original
whose primaries it refuses stays saved, and the JPEG preview is not kept as a
fallback. Image import accepts `image/x-exr` but not yet `image/aces`, so an
ACES-labelled original is offered for World application and inspection only.
The offline and installed-ZIP tests use mocked storage responses; a live HDRi run
must still confirm `metadata.type`, the original's host, size, `Content-Length`
header and color labelling. An `originalFileUrl` host outside the storage policy,
or an original served without `Content-Length`, makes each such job end in
`download_failed`; that needs a reviewed storage policy or transport change,
never a host derived from another URL or an unbounded body.

## Local Film media measurement

`ResultCommands.measure_media` selects exactly one asset from a current verified
saved result, then measures a private copy bound to its saved receipt. It rechecks
the saved record after inspection. This is a worker-side read with no metadata
refresh, download, repair or scene application. A missing or changed saved file
fails before a composition draft can be prepared; source bytes are preserved.
See [Film media limits](FILM_PLAN.md#verified-media-preparation), including the
optional installed ffprobe and metadata-only timing guarantee.

## Worker-side splat preparation

`ResultCommands.prepare_model_import` follows the same pattern for one explicitly
selected saved result of a `ready`, `apply_failed` or `applied` job. It verifies
every saved receipt, opens the selected file without following links and hashes
exactly the bytes its decoder reads, then the unread remainder. The decoded
snapshot is discarded unless size, SHA-256 and file identity still match the
receipt and the job record is unchanged. A changed file is reported as changed
even when its new bytes are also undecodable. This is a local read: no metadata
refresh, download, quote, claim or Blender mutation.

The declared MIME type selects the decoder and the bytes must match it:

- `model/spz`: SPZ versions 2 and 3, one gzip stream. Version 1 stored float16
  positions and is rejected instead of being misread as fixed point. Version 4
  starts with a plaintext `NGSP` header and ZSTD streams; Python 3.11 and 3.13
  have no ZSTD decoder, so it is rejected and the saved file is kept. Only the
  position, alpha, colour and scale blocks are inflated; rotations, spherical
  harmonics and extension records are neither decoded nor validated. The SH
  degree is at most 4, as in the [reference loader](https://github.com/nianticlabs/spz).
  The point count must fit a compressed-size bound borrowed from the reference
  v4 path (at most `size * 1024 / 9`); the reference gzip path checks the
  inflated bytes instead. The limits of 23 fractional bits and 20,000,000 points
  are this release's own. The header's antialiasing and extension flags are kept
  as `antialiased` and `extensions`. Extension records follow the spherical
  harmonics and are not read; one of them, `SPZ_ADOBE_coordinate_system` in the
  [extension guide](https://github.com/nianticlabs/spz/blob/main/extensions/README.md),
  can store positions in axes other than right/up/back.
- `model/ply` and `application/x-ply`: a binary little-endian first `vertex`
  element of scalar properties with float32 `x`, `y`, `z`, `f_dc_0..2`,
  `opacity` and `scale_0..2`, and no faces, is a Gaussian splat. A non-empty
  first `vertex` element with scalar `x`, `y` and `z` and none of the splat
  property names (`f_dc_*`, `f_rest_*`, `opacity`, `scale_*`, `rot_*`) is a
  mesh: it returns no snapshot and sets `ply_mesh` for a reviewed mesh importer.
  Every other layout fails and keeps the saved file, including splat properties
  in another encoding or type, and the compressed PLY read by
  [PlayCanvas splat-transform](https://github.com/playcanvas/splat-transform)
  (a `chunk` element and a `packed_position` vertex property). Headers are
  limited to 64 KiB and later elements are not read.
- `model/splat`: 32-byte records of float32 position and linear scale, RGBA
  bytes and a byte quaternion, as written by the
  [reference converter](https://github.com/antimatter15/splat/blob/main/convert.py).
  The file must hold whole records.

Files may hold at most 20,000,000 points. `SplatOptions(max_points, axes)` keeps
every `ceil(count / max_points)`-th point, at most 2,000,000. Each decoder reads
its stream once, sequentially, in chunks of at most 4 MiB (SPZ inflates 64 KiB of
compressed input at a time), so memory follows the kept points rather than the
file. Non-finite inputs fail; large log scales are clamped so radii stay finite.
Cancellation is checked before each saved receipt is hashed and between decoding
chunks; a single receipt's hash is not interrupted. Parser failures fail closed
with a sanitized message.

`SplatData` holds native float32 bytes in Blender's Z-up axes: positions, RGBA
colours (display-referred SH DC colour, alpha equal to opacity), opacities and
radii (median axis scale times the square root of the stride, compensating for
thinning), plus bounds and the SPZ `antialiased` and `extensions` flags (always
false for other formats). `floats(name)` returns read-only views that
buffer-based `foreach_set` accepts. `OPENGL` (right/up/back, the SPZ storage
convention when the file declares no coordinate-system extension) maps saved
(x, y, z) to Blender (x, -z, y); `OPENCV` (right/down/forward, the 3DGS PLY
convention kept by .splat files) maps it to (x, z, -y). `FORMAT_AXES` records
these format conventions only. Providers can differ, for example World Labs
documents OpenCV coordinates for exported worlds, so a reviewed import chooses
the axes and live visual evidence must set any default. When `extensions` is
set, the import must warn that the file may declare other storage axes.

The decoders use standard-library bytes slicing, `bytes.translate` tables and
`array` instead of numpy, which the development lock does not include and which
Blender 5.0 and 5.1+ bundle in different major versions. In Blender 5.0, an
attribute reference obtained before adding another attribute stops receiving
writes, so a builder must look attributes up by name after adding them.

The prototype `read_spz` now wraps the SPZ decoder. It rejects versions 1 and 4
and files with no points or more than 20,000,000 points, keeps at most 2,000,000
points when no limit is given and does not return the SPZ flags. The prototype
"Add to scene" button reports such a rejection as an error and adds no object,
instead of failing with a Python traceback.

Saved SPZ, `.splat` and PLY import units use this command through
`JobSession.prepare_model_import`; the reviewed import, its point-cloud builder,
which creates fresh Geometry Nodes and material data, and its UI and MCP controls
are described in [saved Gaussian splat import](MESH_APPLICATION.md#saved-gaussian-splat-import).
The prototype SPZ import now delegates to the same builder. Live evidence must
still confirm provider MIME types, SPZ versions, axis conventions and whether the
`url` saved from an [untransformed asset read](#untransformed-result-assets)
serves a 3D asset's original bytes; SDK 2.5.0 documents `original_file_url` for
some replaced 3D assets.

## Saved-result preview transfers

[Result previews](RESULT_PREVIEWS.md) reuse the session's configured downloader
for server stills and clips: the same exact storage hosts, same-host redirect
rules, online-access predicate and receipt verification, with per-request caps of
8 MiB for a still and 64 MiB for a clip. A preview has no expected size, so, as
for an original, its response must declare a valid `Content-Length` within that
cap and the body must match it. Each transfer stages in a private
`work/preview-*` directory of the preview cache, not in `shared-results`, and the
directory is removed after publication or failure. The URL is not persisted.
Downloaded bytes are accepted only when their content is a supported image or
video container, and a still only within its pixel bound. A preview transfer
that does not complete, including one redirected to another host, is fetched
again by the preview scheduler's bounded polling window; each call is still one
attempt with the same-host redirect rule. Local image and audio previews make no
transfer; they copy the saved file while rehashing it against its receipt.
[Workflow review assets](RESULT_PREVIEWS.md#workflow-review-assets), which are
not saved results, use the same still transfer: a PNG, JPEG or WebP asset's own
signed `url` when it is declared within the still bounds, otherwise its server
thumbnail. A declared size above the 8 MiB still cap is refused before any
transfer.

`download` also accepts an optional `cancel` event, checked with online
permission before each connection and chunk. Preview transfers pass their lane
task's event, so retirement stops a clip download at its next chunk without
publishing it. Result downloads pass their transfer-lane task's event; see
[the transfer lane](#transfer-lane-retries-and-resume).

## Legacy OBJ and MTL byte counts

Asset ingestion can rewrite OBJ material-library names and MTL texture names
without updating `properties.size`. For exactly `model/obj` and `model/mtl`,
result recovery treats that size as advisory. It still checks the selected
scope, asset identity, success status, MIME type and any expected SHA-256.
Only a size change may differ from the saved manifest; other metadata checks
are unchanged. No API write, production backfill or generation is required.

The storage call explicitly enables this exception and requires a numeric
`Content-Length` within the configured byte cap. The complete streamed body
must match that header before atomic publication. Missing lengths, truncated
bodies, encoded responses, disallowed destinations, permission revocation,
timeouts and digest mismatches still fail. Other MIME types retain the exact
metadata-size requirement. This is a transport-completeness check, not a remote
cryptographic content attestation: the asset retrieval response supplies no
expected content digest. The computed SHA-256 protects subsequent local reads.

After verification, the store atomically saves the actual size in the local
OBJ/MTL manifest together with its immutable receipt. Existing failed jobs use
the same resume command, retain completed receipts and cannot resubmit. The
remote asset and stored bytes are unchanged. A crash between file publication
and receipt persistence still requires explicit interrupted-transfer recovery.
