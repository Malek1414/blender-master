# Seedance 2.5 Model Contract

## Authority

This snapshot was verified with Scenario `search` and `model_schema_get` on 2026-08-07. Refresh the schema before every real generation. The live Scenario schema wins over this file, the local validator, and third-party product claims. If it changes, stop before spending and update the request to the live contract.

## Dated Scenario Schema

Model: `model_bytedance-seedance-2-5`

Capabilities: `txt2video`, `img2video`, `video2video`

| Parameter | Current contract |
|---|---|
| `prompt` | Optional string, maximum 6,000 characters. Optional only when supported media supplies the content. Supports `@image1`, `@video1`, and `@audio1` bindings. |
| `image` | First-frame image asset. Mutually exclusive with `referenceImages` and `referenceVideos`. |
| `lastFrameImage` | Last-frame image asset. Requires `image`. |
| `referenceImages` | Image asset ID array, maximum 30. |
| `referenceVideos` | Video asset ID array, maximum 10. |
| `referenceAudio` | Audio asset ID array, maximum 10. |
| `duration` | `-1` for Auto, or an integer from 4 through 30. Default `-1`. |
| `resolution` | `480p` or `720p`. Default `720p`. |
| `aspectRatio` | `21:9`, `16:9`, `4:3`, `1:1`, `3:4`, `9:16`, or `adaptive`. Default `adaptive`. |
| `generateAudio` | Boolean. Default `false`. |
| `outputFormat` | `mp4` or `mov`. Default `mp4`. |

No `seed`, mask, region, or 3D-reference parameter is exposed. Camera control is expressed in the prompt, not a dedicated field.

## Mode Constraints

| Mode | Required shape | Geometry behavior |
|---|---|---|
| Text | `prompt` | Uses requested `aspectRatio`. |
| First frame | `image`, optional `prompt` | Inherits the first frame and ignores `aspectRatio`. |
| First and last frame | `image`, `lastFrameImage`, optional `prompt` | Inherits source geometry and ignores `aspectRatio`. |
| Reference | One or more reference arrays, optional `prompt` | Uses requested `aspectRatio` unless editing or extension is inferred. |
| Edit | `referenceVideos`, precise prompt, `duration: -1` | Follows the input video and ignores `aspectRatio`. |
| Extend | `referenceVideos`, explicit boundary prompt | Adapts to the input and ignores `aspectRatio`. |

Mode is inferred from inputs and prompt. Do not simulate a mode by mixing mutually exclusive parameters. Editing must use Auto duration, represented by `-1`. With reference videos outside editing, Auto matches the longest reference clip while remaining within 4 through 30 seconds.

## Asset and Array Rules

- Pass Scenario asset IDs such as `asset_product`, never local paths, file URLs, or signed URLs.
- Keep `referenceImages`, `referenceVideos`, and `referenceAudio` as arrays. A scalar value is ignored by the strict model contract even when only one file is used.
- Bind prompt tags by array order. `@image1` means the first item in `referenceImages`; equivalent ordering applies to video and audio.
- Assign one primary role and explicit exclusions to every reference. Use the smallest high-signal set that proves the idea.

## Platform Boundaries

| External claim or request | Scenario Seedance 2.5 boundary | Executable translation |
|---|---|---|
| Dreamina 4K delivery | Scenario exposes only `480p` and `720p`, not native 1080p or 4K. | Generate at `720p`, inspect, then propose a separate video upscale with its own schema check, dry run, and approval. |
| Dreamina duration up to 180 seconds | Scenario accepts 4 through 30 seconds or Auto. | Design connected clips or extensions. Validate and dry-run each paid segment. |
| 3D mesh reference | The model accepts image, video, and audio inputs only. | Render the 3D asset to image turnarounds or a motion-reference video first. |
| Region or mask editing | No explicit mask or region field is exposed. | Supply the source in `referenceVideos` and describe the bounded change plus preservation constraints. |
| Deterministic seed | No seed field is exposed. | Preserve the full prompt, parameters, references, model ID, and job provenance. Do not promise exact repeatability. |

Dreamina interfaces and third-party guides can inform creative technique, but they do not expand the Scenario execution contract.
