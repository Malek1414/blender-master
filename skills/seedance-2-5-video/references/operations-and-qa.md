# Scenario Operations and QA

## Use Sanitized Placeholders

The examples below use placeholders. Replace them only in the live call context. Do not copy private workspace IDs, signed URLs, credentials, or generated media into the portable skill.

## Resolve Workspace and Model

Never choose a team or project silently. Resolve and confirm them in this order.

1. Call `teams_list`.
2. Show available team names and choose or confirm the exact team.
3. Call `projects_list` with that confirmed `team_id`.
4. Show available project names and choose or confirm the exact project.

```json
teams_list({
  "response_format": "json"
})
```

Only after the user confirms a team:

```json
projects_list({
  "team_id": "<team_id>",
  "response_format": "json"
})
```

Only after the user confirms a project:

```json
search({
  "target": "models",
  "query": "Seedance 2.5",
  "public": true,
  "limit": 10,
  "team_id": "<team_id>",
  "project_id": "<project_id>",
  "response_format": "json"
})
```

Confirm the exact result, then refresh its schema:

```json
model_schema_get({
  "model_id": "model_bytedance-seedance-2-5",
  "team_id": "<team_id>",
  "project_id": "<project_id>",
  "response_format": "json"
})
```

## Upload Local References

Reuse existing Scenario asset IDs. Choose exactly one upload branch for each local file.

### Inline base64 branch

Use inline base64 only when no shell exists and the file is below 100 KB.

```json
upload_asset({
  "file_name": "tiny-reference.png",
  "content_type": "image/png",
  "kind": "image",
  "data": "<base64_data>",
  "team_id": "<team_id>",
  "project_id": "<project_id>",
  "response_format": "json"
})
```

A successful inline call returns an `asset_id` immediately. Persist it and do not call `upload_asset_complete`.

### Multipart branch

Use multipart whenever shell access exists and always for files of 100 KB or more.

1. Determine the exact byte size and MIME type locally.
2. Start the upload without a `data` field:

```json
upload_asset({
  "file_name": "product-reference.png",
  "content_type": "image/png",
  "kind": "image",
  "file_size": 123456,
  "team_id": "<team_id>",
  "project_id": "<project_id>",
  "response_format": "json"
})
```

3. PUT every byte range to its returned `upload_url`, in `part_number` order and with the exact `content_length`. Follow the returned instructions exactly. Use the full presigned URL and do not add checksum headers. Do not log or preserve signed URLs.
4. Finalize only after every part succeeds:

```json
upload_asset_complete({
  "upload_id": "<upload_id>",
  "team_id": "<team_id>",
  "project_id": "<project_id>",
  "response_format": "json"
})
```

Persist the returned `asset_id`. If completion reports a processing timeout, do not restart the upload. Recheck the same upload or asset according to the returned guidance.

## Build and Validate the Request

Keep a local, sanitized manifest. Arrays remain arrays even with one item.

```json
{
  "model_id": "model_bytedance-seedance-2-5",
  "mode": "reference",
  "parameters": {
    "prompt": "@image1 defines product identity only. Reveal it on a clean studio turntable.",
    "referenceImages": ["asset_product"],
    "duration": 20,
    "resolution": "720p",
    "aspectRatio": "9:16",
    "generateAudio": false,
    "outputFormat": "mp4"
  }
}
```

Run the deterministic preflight from the skill root:

```bash
python3 scripts/validate_request.py <manifest.json>
```

Fix every error. Review warnings against the just-fetched live schema. The validator is a dated guardrail, not the source of truth.

## Dry Run and Spend Gate

Every paid request first uses the exact intended parameters with `dry_run: true`:

```json
model_run({
  "model_id": "model_bytedance-seedance-2-5",
  "parameters": {
    "prompt": "<full production prompt>",
    "referenceImages": ["asset_product"],
    "duration": 20,
    "resolution": "720p",
    "aspectRatio": "9:16",
    "generateAudio": false,
    "outputFormat": "mp4"
  },
  "dry_run": true,
  "team_id": "<team_id>",
  "project_id": "<project_id>",
  "response_format": "json"
})
```

Confirm that the response is a dry run and contains no job ID. Show `creativeUnitsCost` and any discount. Obtain explicit approval unless the user already authorized this exact bounded run. A change to duration, resolution, references, audio, output, model, or variant count requires another dry run.

## Run Once and Persist the Job

After approval, send the same parameters asynchronously:

```json
model_run({
  "model_id": "model_bytedance-seedance-2-5",
  "parameters": {
    "prompt": "<full production prompt>",
    "referenceImages": ["asset_product"],
    "duration": 20,
    "resolution": "720p",
    "aspectRatio": "9:16",
    "generateAudio": false,
    "outputFormat": "mp4"
  },
  "wait": false,
  "team_id": "<team_id>",
  "project_id": "<project_id>",
  "response_format": "json"
})
```

Write the returned job ID to the manifest immediately. Call `model_run` only once for that approved candidate.

```json
jobs_wait({
  "job_ids": ["<job_id>"],
  "team_id": "<team_id>",
  "project_id": "<project_id>",
  "response_format": "json"
})
```

If the response is still in progress, pass only its `pending_job_ids` into the next `jobs_wait`. A server wait timeout is expected for long jobs, is not a generation failure, and never permits a replacement `model_run`. Preserve and reuse the original job ID.

## Display, Download, and Inspect

Display every returned output asset:

```json
asset_display({
  "asset_id": "<output_asset_id>",
  "format": "display",
  "team_id": "<team_id>",
  "project_id": "<project_id>"
})
```

Use `format: "viewer"` after the host has already rendered the interactive viewer and another lightweight display is needed. Do not paste raw asset URLs.

Download only when the user needs a local file or deeper QA:

```json
asset_download({
  "asset_id": "<output_asset_id>",
  "team_id": "<team_id>",
  "project_id": "<project_id>",
  "response_format": "json"
})
```

Omit `format` for a native video download. Set `format` only when a supported conversion is required and confirmed by the current tool contract. Passing the video's existing extension as a conversion target can return `Invalid target format`.

When saving a returned download URL, follow redirects. Treat the URL as temporary private data.

## Mandatory QA

Watch every candidate from start to finish. A thumbnail, metadata row, or successful job status is not acceptance.

Visual review:

- Watch full playback and muted playback.
- Inspect first, middle, and final frames.
- Sample densely around cuts, transitions, hands, faces, collisions, labels, and reference handoffs.
- Check prompt and beat adherence, identity, product geometry, wardrobe, props, object count, continuity, geography, physics, reflections, camera direction, text artifacts, watermarks, final-frame stability, platform-safe composition, and truthful gameplay or UI representation.

Audio review:

- If audio was generated or supplied, check the full track, intended language, speaker identity, dialogue accuracy, lip sync, ambience, effects, music, clipping, dropouts, and unwanted sound.
- If silence was intended, confirm that no audio was introduced and that the edit remains understandable muted.
- For publication, test on ordinary phone speakers when practical.

Rights and release review:

- Confirm recorded rights for people, voices, brands, music, footage, game captures, and source media.
- Escalate moderation, legal claim, brand, gameplay truth, and commercial-release concerns to a human.
- Require human approval for faces, brands, dialogue, legal copy, gameplay representation, and final release.

Record acceptance, rejection, or a single-variable reroll hypothesis. For a reroll, change one variable only, validate the revised manifest, and repeat the dry run before any paid call.

## Final Provenance Manifest

Report and preserve:

- date and skill version
- team and project names plus live IDs, kept only in the private run record
- model name and ID, schema retrieval date, and detected schema drift
- objective, platform, audience, CTA, prompt version, and full prompt
- reference asset IDs, array order, declared roles, exclusions, and rights status
- exact model parameters, dry-run estimate, discount, approval, and spend ceiling
- job ID, output asset IDs, latency, and actual known cost
- visual QA, audio QA, rights review, disposition, and human approvals
- reroll hypothesis and the one changed variable, if applicable

Never place private workspace IDs, signed URLs, credentials, or generated media in the portable skill or a public repository.
