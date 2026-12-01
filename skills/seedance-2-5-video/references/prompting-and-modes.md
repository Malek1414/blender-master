# Seedance 2.5 Prompting and Mode Guide

Use this guide only after refreshing the live Scenario model schema. The schema determines what can run. This guide determines how to turn a creative decision into a clear request.

## Pick Exactly One Primary Mode

Ask these questions in order:

1. Must one source video remain the timeline master while a bounded element changes? Choose Edit.
2. Must new action continue immediately after or immediately before a source-video boundary? Choose Extend.
3. Must both the opening and closing compositions be locked? Choose First and last frame.
4. Must only the opening composition be locked? Choose First frame.
5. Must approved media define identity, product, world, motion, voice, or rhythm? Choose Reference.
6. If none apply, choose Text.

| Mode | Use it for | Required inputs | Do not mix in | Duration and geometry |
|---|---|---|---|---|
| Text, `text` | A scene that needs no identity-critical media | `prompt` | Any source-media field | 4 to 30 seconds or Auto. `aspectRatio` controls the canvas. |
| First frame, `first_frame` | A locked opening composition or identity | `image`, usually `prompt` | `lastFrameImage`, `referenceImages`, `referenceVideos` | Inherits source geometry. Requested `aspectRatio` is ignored. |
| First and last frame, `first_last_frame` | A controlled transition between two compatible endpoints | `image`, `lastFrameImage`, usually `prompt` | `referenceImages`, `referenceVideos` | Inherits source geometry. Requested `aspectRatio` is ignored. |
| Reference, `reference` | Approved media supplies identity, product form, motion, world, voice, or rhythm | One or more reference arrays, usually `prompt` | `image`, `lastFrameImage` | 4 to 30 seconds or Auto. `aspectRatio` applies unless Scenario infers a source-bound operation. |
| Edit, `edit` | A bounded change inside one source-master video | `referenceVideos`, precise `prompt`, `duration: -1` | `image`, `lastFrameImage`, extension instructions | Uses the source duration and geometry. Requested `aspectRatio` is ignored. |
| Extend, `extend` | New action immediately before or after a source boundary | `referenceVideos`, explicit boundary `prompt` | `image`, `lastFrameImage`, bounded edit instructions | Inherits source geometry. Requested `aspectRatio` is ignored. |

Mode is inferred by Scenario from the media and prompt. The local `mode` field documents intent for validation, but it is not sent as a model parameter.

### Mutual Exclusions and Shape Rules

- Never combine `image` with `referenceImages` or `referenceVideos`.
- `lastFrameImage` always requires `image`.
- Keep `referenceImages`, `referenceVideos`, and `referenceAudio` as arrays, including when an array has one item.
- Pass Scenario `asset_` IDs, not local paths, public file URLs, or signed URLs.
- Edit requires `duration: -1`.
- Do not mix an instruction to alter the middle of a clip with an instruction to continue beyond its boundary. Make separate requests.
- Do not add unsupported `seed`, region, mask, or 3D-reference fields.
- Omit `aspectRatio` in inherited-geometry requests unless it is deliberately retained to expose a warning during preflight.

## Build a Reference Map Before the Prompt

More references do not automatically improve control. Treat the available capacity as a casting pool and select the smallest high-signal set that proves the idea.

Build the map in this order:

1. **Reference role:** assign one primary production job to each asset, such as identity, product geometry, wardrobe, environment, camera path, body motion, voice, or rhythm.
2. **Subject mapping:** state exactly which person, product, prop, location, or motion the asset controls.
3. **Grouping:** group alternate views of one subject together and remove redundant or contradictory examples.
4. **Subject profile:** write a short invariant profile for each identity-critical subject before describing style.
5. **Per-beat selection:** name only the references needed for each beat. Do not ask every reference to influence every moment.

The array order defines the prompt tag. The first image in `referenceImages` is `@image1`, the first video in `referenceVideos` is `@video1`, and the first audio file in `referenceAudio` is `@audio1`.

Use a map like this in the private run record:

| Array position | Tag | One primary role | Subject mapping and attributes to inherit | Explicit exclusions | Beats used | Rights status |
|---|---|---|---|---|---|---|
| `referenceImages[0]` | `@image1` | Product identity | One bottle, silhouette, cap geometry, cobalt color | Background, lighting, printed text, camera angle | Reveal and pack shot | Confirmed for intended use |
| `referenceVideos[0]` | `@video1` | Motion reference | Slow clockwise product rotation only | Subject identity, set, audio, captions, color grade | Demonstration | Confirmed for intended use |
| `referenceAudio[0]` | `@audio1` | Rhythm reference | Beat spacing only | Voice, melody, lyrics, recording identity | Reveal cues | Confirmed for intended use |

Every asset needs exclusions. Without them, a motion reference can unintentionally donate its actor, background, captions, or visual style.

## Write a Compact Production Prompt

Use only the sections the shot needs. Put identity, product geometry, truthful gameplay, and other invariants before style adjectives.

```text
Goal: One sentence naming the production outcome and audience-visible result.

Reference roles: Bind every used tag to one role, inherited attributes, and exclusions.

Identity and invariants: State subject mapping, object count, geometry, wardrobe, prop ownership, screen direction, mechanics, and elements that cannot drift.

Timed beats: Use consecutive time ranges. Give each beat one main visible state change and a visible end state.

Camera: Name shot size and one dominant move per beat. Use a locked camera when movement is unnecessary.

Look: State environment, lighting, palette, texture, and medium in a few discriminating details.

Audio: State the generated-audio decision. When enabled, name speaker, exact dialogue, language, delivery, ambience, effects, and music intent.

Final frame: Describe the stable closing composition, action state, and clean space required for post-production.

Constraints: Add only likely failure prevention that is specific to this request.
```

### Timed Beat Rule

Each beat needs all four parts:

1. A time range or a relative handoff.
2. One main state change.
3. One dominant camera behavior.
4. A visible end state that lets the next beat start cleanly.

Example:

```text
3 to 7 seconds: The sealed bottle rotates from label-side profile to a three-quarter view, revealing the cap mechanism. The camera makes one slow dolly-in. End with the cap centered and fully visible.
```

This describes motion through time. A phrase such as "premium bottle on a dark set" describes only a still image and is not enough.

Use ranges for beat budgets. Reserve exact timestamps for a critical handoff, dialogue cue, collision, reveal, or audio hit. Use relative timing for reactions that should follow an event naturally.

### Camera Discipline

One dominant move per beat makes failures diagnosable.

| Camera term | Intended result | Useful constraint |
|---|---|---|
| Locked | Stable composition | No camera translation or rotation |
| Dolly-in or dolly-out | Physical approach or retreat | Keep subject scale change smooth |
| Pan | Rotation left or right from one position | Maintain horizon and screen direction |
| Tilt | Rotation up or down from one position | Keep subject centered at the end state |
| Truck left or right | Lateral camera translation | Preserve subject orientation |
| Pedestal up or down | Vertical camera translation | Preserve horizon and lens direction |
| Orbit | Camera travels around a subject | Name direction and end angle |
| Handheld texture | Small observational instability | Keep the framing move itself simple |

Do not stack orbit, zoom, rack focus, shake, whip pan, and crane movement into one short beat. Choose the move that communicates the story point.

## Decide Audio Deliberately

`generateAudio` defaults to `false`. Set it to `true` only when native generated sound is part of the approved concept.

| Decision | Prompt content | Release requirement |
|---|---|---|
| Generated audio off | State intended silence or the post-production sound plan. A reference audio file may still define rhythm if the live schema supports it. | Add licensed dialogue, music, ambience, effects, and captions in post. Confirm muted comprehension. |
| Generated audio on | Name the speaker, exact short dialogue, language, delivery, ambience, effects, and music intent. | Inspect the complete track, dialogue accuracy, lip sync, clipping, dropouts, unwanted music, and rights. |

Record rights for every supplied voice, recording, music cue, game capture, and performance. A reference may be technically accepted while still being unusable for publication. Do not imitate a real person's voice without authorization. Keep dialogue short enough for the beat and identify who speaks it.

Build a sound-rich version and a mute-complete version. Mute-complete means the narrative, proof, and action remain understandable without hearing the track. Critical captions, CTA, prices, claims, legal text, logos, and exact UI belong in post-production.

## Control the First and Last Frames

### First Frame

Use First frame when the opening composition must be exact. The input `image` defines source geometry, so build the image at the intended canvas ratio before upload. Prompt only the motion that begins from it.

Describe:

- which visual facts must remain unchanged
- the first physical action and its direction
- the first camera behavior
- the first beat's observable end state
- what must not be inherited from accidental text, watermarks, or UI

The first frame should already communicate the result, conflict, product, player fantasy, or unusual premise. Do not spend the opening second establishing an empty set.

### First and Last Frame

Use First and last frame when both endpoints are approved and physically compatible. The two assets should share canvas size, aspect ratio, subject scale, camera axis, lighting logic, and object inventory unless the prompt explicitly explains the change.

Describe one plausible transformation between the anchors. If the endpoints imply a teleport, identity swap, impossible object count, or unexplained camera reversal, repair the anchors before generation. The final frame should be stable long enough for a loop, handoff, pack shot, or post-produced CTA.

## Edit With a Source Master

Edit mode is not a free rewrite. `@video1` should remain the source-master timeline. Use `duration: -1` and make one bounded change.

Write the request in this order:

1. Identify the source master.
2. State the one element or interval to change.
3. Describe the desired replacement or transformation.
4. List everything to preserve.
5. State the exact visible condition at the start and end of the edited interval.

A preservation list can include:

- source duration, cut points, action timing, camera path, framing, and lens feel
- actor identity, expression, wardrobe, hands, and body motion
- product geometry, labels, object count, prop ownership, and reflections
- environment, lighting direction, shadows, palette, and depth
- truthful gameplay mechanics, approved capture, screen direction, and real HUD
- approved source audio timing, when the live schema and intended output support it

There is no explicit region or mask parameter in the current Scenario contract. Express the bounded change and preservation list in the prompt. If exact typography, logo pixels, HUD, or UI must survive, preserve or composite the approved source element in post rather than asking the model to redraw it.

## Design Extension Boundaries

Extension quality depends on a boundary sheet, not on the word "continue" alone. Record subject position, pose, gaze, object state, screen direction, velocity, camera position, camera velocity, lighting, background continuity, active sound, and the intended next action.

### Forward Extension

For a forward extension, `@video1` supplies the ending boundary. The generated opening should match the source clip's final visible state, then continue one new action.

State:

- continue immediately after the final frame of `@video1`
- match the final pose, object state, motion vector, camera direction, light, and environment
- name the first new action and its end state
- preserve identity, wardrobe, product geometry, mechanics, and object count
- keep audio continuity or provide a post-production sound handoff

### Backward Extension

For a backward extension, `@video1` supplies the opening boundary of the existing clip. Ask for the earlier action that leads directly into it. The generated segment's final visible state must match the source clip's first frame.

State:

- create action immediately before the first frame of `@video1`
- end on the same pose, object state, screen direction, camera state, light, and environment as that first frame
- describe the earlier action in chronological order
- avoid an unexplained reversal just before the handoff
- preserve identity, wardrobe, product geometry, mechanics, and object count

Inspect the boundary frame by frame. Do not assume a successful job has produced an edit-ready seam. Join the approved segment to the source in post and repair audio continuity there.

## Diagnose Before Rerunning

Reject a candidate with one testable cause. Change one variable, validate the revised request, perform another dry run, and obtain approval for any new paid run.

| Failure | Likely prompt or input cause | Change exactly one variable |
|---|---|---|
| Identity drift | Too many competing identity references | Remove all but the strongest identity reference |
| Product geometry drift | Style appears before geometry invariants | Move the exact geometry and object-count sentence before look |
| Reference background leaks | Asset exclusions are missing | Add a background exclusion to that one reference role |
| Duplicate subject or prop | Ownership or object count is ambiguous | Add one explicit object-count and ownership sentence |
| Camera jitters | Several camera moves compete in one beat | Replace that beat with one locked or dominant move |
| Beat feels static | Prompt describes appearance but no state change | Rewrite one beat around a visible before and after state |
| Endpoint misses | Anchor states are incompatible or underdescribed | Replace one endpoint with a geometrically compatible anchor |
| Edit rewrites too much | Preservation list is weak | Add one precise preserve sentence for the drifting category |
| Extension seam jumps | Boundary state omits motion or camera velocity | Add one boundary sentence naming both vectors |
| Dialogue overruns | Script is too long for the beat | Shorten only the spoken line |
| CTA or caption is malformed | Critical typography was delegated to generation | Remove the generated text and add it in post-production |
| Gameplay overclaims | Generated spectacle is framed as captured mechanics | Replace only the representation with approved capture or label it cinematic |

## Sanitized Request Skeletons

These skeletons contain no workspace, account, or signed-URL data. Refresh the live schema, replace dummy asset IDs in the private run record, validate locally, then dry-run through Scenario.

### Text Skeleton

```json
{
  "model_id": "model_bytedance-seedance-2-5",
  "mode": "text",
  "parameters": {
    "prompt": "Goal: Create a 15-second vertical visual metaphor for rapid organization. Invariants: exactly twelve unbranded cobalt tiles and no text. 0 to 1 second: the scattered tiles snap into a clear spiral; the camera is locked; end with the spiral legible. 1 to 5 seconds: the spiral becomes four ordered rows; one slow dolly-in; end with all twelve tiles visible. 5 to 11 seconds: each row lights in sequence; the camera remains locked; end with the final row illuminated. 11 to 15 seconds: the rows settle into a centered hero composition with clean space below for a post-produced CTA; one gentle dolly-out; end on a stable frame. Matte studio lighting, no logo, people, captions, or generated audio.",
    "duration": 15,
    "resolution": "720p",
    "aspectRatio": "9:16",
    "generateAudio": false,
    "outputFormat": "mp4"
  }
}
```

### Reference Skeleton

```json
{
  "model_id": "model_bytedance-seedance-2-5",
  "mode": "reference",
  "parameters": {
    "prompt": "Goal: Create a 20-second vertical product demonstration. @image1 defines the single product's geometry and cobalt color only; exclude its background, lighting, and text. @video1 defines one slow clockwise rotation only; exclude its subject identity, set, audio, and captions. Invariants: exactly one product, unchanged cap, silhouette, and proportions, no logo or text. 0 to 1 second: reveal the product already centered; camera locked; end with the full silhouette clear. 1 to 5 seconds: a cyan edge light traces the cap; one slow dolly-in; end with the cap centered. 5 to 13 seconds: the product performs the clockwise rotation from @video1; camera locked; end at a three-quarter view. 13 to 17 seconds: a condensation highlight travels down the surface; one slow truck right; end with the highlight at the base. 17 to 20 seconds: settle into a stable hero frame with clean lower space for post-produced copy; one gentle dolly-out. Premium controlled studio reflections. Generate no native audio.",
    "referenceImages": ["asset_product_identity"],
    "referenceVideos": ["asset_rotation_motion"],
    "duration": 20,
    "resolution": "720p",
    "aspectRatio": "9:16",
    "generateAudio": false,
    "outputFormat": "mp4"
  }
}
```

### Edit Skeleton

```json
{
  "model_id": "model_bytedance-seedance-2-5",
  "mode": "edit",
  "parameters": {
    "prompt": "Use @video1 as the source-master timeline. Change only the matte wall behind the moving subject from neutral gray to deep cobalt. Preserve the source duration, cuts, action timing, camera path, framing, actor identity, expression, wardrobe, hands, foreground objects, shadows, and object count. The wall must be neutral gray at the opening boundary, complete a smooth color transition during the original midpoint pause, and be uniformly deep cobalt at the closing boundary. Add no text, logo, object, camera move, or generated audio.",
    "referenceVideos": ["asset_source_master"],
    "duration": -1,
    "resolution": "720p",
    "generateAudio": false,
    "outputFormat": "mp4"
  }
}
```

### Extension Skeleton

```json
{
  "model_id": "model_bytedance-seedance-2-5",
  "mode": "extend",
  "parameters": {
    "prompt": "Create a forward extension immediately after the final frame of @video1. Match the single rider's identity, helmet, clothing, centered lane position, forward velocity, camera height, camera velocity, overcast lighting, wet road, and empty object count at the boundary. Continue with one action: the rider leans gently left through one curve while the following camera keeps the same distance and direction. End with the rider upright, centered, and moving at the original speed. Preserve truthful vehicle motion. Add no traffic, text, HUD, logo, cut, dialogue, music, or new camera move.",
    "referenceVideos": ["asset_extension_boundary"],
    "duration": 8,
    "resolution": "720p",
    "generateAudio": false,
    "outputFormat": "mp4"
  }
}
```

For a backward version of the extension skeleton, change only the direction sentence and boundary instruction: create the earlier action and end by matching the first frame of the source clip. Keep every other approved variable fixed.
