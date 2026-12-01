---
name: scenario-seedance-2-5-video
description: Use when planning, generating, editing, extending, or quality-checking 15 to 30 second Seedance 2.5 videos through Scenario MCP.
---

# Scenario Seedance 2.5 Video

## Overview

Turn a short-form video brief and optional multimodal references into one validated, cost-approved Scenario request. Treat the live model schema and current Scenario tool contracts as authoritative.

## Route Supporting Files

- Always read [references/model-contract.md](references/model-contract.md) before building a request and [references/operations-and-qa.md](references/operations-and-qa.md) before any live or paid action.
- Read [references/prompting-and-modes.md](references/prompting-and-modes.md) whenever selecting a mode, binding references, writing prompts, editing, or extending.
- Read [references/short-form-playbooks.md](references/short-form-playbooks.md) for 15 to 30 second organic social, performance marketing, brand and product, or gaming work.
- Consult [references/source-ledger.md](references/source-ledger.md) before citing capabilities, platform guidance, research, companies, or creators.
- Copy [assets/creative-brief-template.md](assets/creative-brief-template.md) for intake and [assets/generation-manifest.example.json](assets/generation-manifest.example.json) for a private run record.

## Gather One Intake

Ask once for every missing decision:

- Scenario team and project
- objective, channel, audience, message, proof, CTA, duration, aspect ratio, and delivery resolution
- treatment, required beats, final frame, variant count, and spend ceiling
- each local file or existing Scenario asset ID, with its role and exclusions
- dialogue, language, music, ambience, effects, captions, end card, upscale, and download needs
- elements that must remain exact, including brand, product, character, gameplay, UI, and legal material
- rights status for people, voices, brands, music, footage, and every reference

Do not generate when essential rights are unknown or the intended use is not authorized. Do not ask Seedance to render critical captions, prices, legal copy, logos, game HUD, or exact app UI. Reserve clean space and finish those elements in post.

## Choose One Mode

| Mode | Use when | Inputs |
|---|---|---|
| Text | No identity-critical reference is needed | `prompt` |
| First frame | Opening composition is locked | `image`, `prompt` |
| First and last frame | Both endpoints are locked | `image`, `lastFrameImage`, `prompt` |
| Reference | Identity, product, world, motion, voice, or rhythm comes from references | reference arrays, `prompt` |
| Edit | One source video remains the timeline master | `referenceVideos`, `duration: -1`, bounded edit prompt |
| Extend | Action continues from a source boundary | `referenceVideos`, boundary prompt |

Never combine mutually exclusive modes. Keep file inputs as Scenario asset IDs. Keep `referenceImages`, `referenceVideos`, and `referenceAudio` as arrays even when one asset is supplied.

## Stage Paid Variants

For any request with multiple variants, draft several hook or treatment options in text at no cost, then choose one candidate before spending. Validate and dry-run the selected option, then generate and inspect one paid candidate. Display it and require it to pass visual, audio, rights, and representation QA. Do not batch paid variants before that inspection.

Only after inspection may the user approve more variants. Define each as one changed variable, and give every additional paid candidate a separate dry run and approval. A total spend ceiling does not remove this staged quality gate.

## Execute the Gated Workflow

1. Call `teams_list`. Choose or confirm the exact team before any project call. Call `projects_list` with the confirmed team ID. Choose or confirm the exact project before continuing. Never silently select a workspace. Use the confirmed team and project for every later call.
2. Call `search` for the exact public name `Seedance 2.5`. Confirm `model_bytedance-seedance-2-5`, then call `model_schema_get`. If the live schema differs from the dated reference or local validator, follow the live schema, stop before spending, and report the drift. Prompt Spark is optional only when the live schema marks the prompt as eligible and the user's prompt is short or underspecified. Pass a complete production prompt directly, and never rewrite wording the user requested verbatim.
3. Reuse existing asset IDs. For a local file below 100 KB with no shell access, call `upload_asset` with inline base64, persist the returned asset ID, and stop the upload flow. For multipart, call `upload_asset`, upload every returned part exactly as instructed, then call `upload_asset_complete`. Only the multipart branch calls `upload_asset_complete`. Bind each returned asset ID to one reference role and explicit exclusions.
4. Build a sanitized request manifest and run `python3 scripts/validate_request.py <manifest.json>`. Resolve every error. Treat warnings as a prompt to compare the request with the live schema.
5. Call `model_run` with `dry_run: true`. Show the exact estimate and obtain explicit approval unless the user already authorized this bounded run. Any changed cost input requires another dry run.
6. Call the paid `model_run` with `wait: false`. Persist the returned job ID immediately in the manifest before doing anything else.
7. Call `jobs_wait` with that existing job ID. If it returns `pending_job_ids`, call `jobs_wait` again with only those pending IDs. A timeout is not a failure and never authorizes another `model_run`.
8. Call `asset_display` for every output. Use `asset_download` only when the user needs a local file or deeper inspection. Watch the full video, inspect dense frame samples, and perform audio QA or confirm intended silence.
9. Check prompt adherence, identity, continuity, physics, camera, text artifacts, final-frame stability, safe composition, gameplay truth, rights, moderation, and commercial release risks. Human approval is mandatory for faces, brands, dialogue, legal claims, gameplay representation, and release.
10. Accept, reject, or propose one reroll hypothesis. Change one variable per reroll, validate again, and repeat the dry-run cost gate.
11. Deliver the output plus a final provenance manifest covering workspace names, model and live-schema date, prompt and parameters, reference roles and rights, estimate and approval, job and asset IDs, latency, known cost, QA findings, disposition, and any single changed variable.

## Capability Boundaries

External surfaces make different claims:

- Dreamina markets 4K delivery and up to 180 seconds.
- OpenArt and Morphic describe 3D or broader workflow features.

The current Scenario contract exposes 480p or 720p, 4 through 30 seconds or Auto, and image, video, or audio inputs, with no explicit 3D, mask, or seed field. Translate unsupported requests into separately approved stages or connected segments as described in the model contract.

## Stop Conditions

Stop before a paid call when workspace, rights, spend approval, model identity, live schema, request validation, or reference binding is unresolved. Stop after a job timeout and keep waiting on the original job ID. Never create a duplicate paid generation to recover from a wait timeout.
