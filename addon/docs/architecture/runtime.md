# Runtime map and integration status

The extension package is [scenario/](../../scenario/). It uses the scoped SDK
runtime for generation and recovery, alongside retained local helpers and
separately tested application components. The supported minimum in the
[manifest](../../blender_master/blender_manifest.toml) is Blender 5.0; dependency and
runtime acceptance have separate gates.

## Active entry points

- **Registration** ([registry.py](../../blender_master/blender/registry.py)): Registers
  properties, panels, operators, composer, pump and local server integration. The
  `scenario_blender` headless command serves local MCP on the main thread.
- **UI lifetime and state** ([runtime.py](../../blender_master/blender/runtime.py)):
  Owns the credential-bound SDK catalog and process-wide UI/MCP state; native form,
  workflow, Library organization and Film controls use the selected `JobSession`.
- **UI generation** ([generation.py](../../blender_master/blender/generation.py)): Every
  native model form consumes a lane-bound session quote before durable submission;
  unfinished file/capture/Spark inputs block final pricing and submission.
- **Main-thread application** ([pump.py](../../blender_master/blender/pump.py)): Drains
  SDK catalog and feedback events, keeps usage data and local MCP in step with
  Online Access, maintains shared job delivery and redraws when events arrive or
  drawn job rows or prices change. GUI timer handling differs from headless execution.
- **Local MCP** ([server.py](../../blender_master/mcp/server.py),
  [tools_scenario.py](../../blender_master/mcp/tools_scenario.py),
  [mcp_service.py](../../blender_master/blender/mcp_service.py)): Queues scene tools for
  main-thread execution; model listing/schema use the same SDK catalog as the UI,
  all model generation lanes use the shared session; prototype records remain
  local snapshots.
- **Credentials** ([config.py](../../blender_master/core/config.py),
  [prefs.py](../../blender_master/prefs.py)): Credentials default to the saved Blender
  pair; environment credentials require explicit selection and cannot mix with
  preferences. A browser sign-in is a third source, isolated the same way.
  Project selection, optional for an API key and required for a browser account,
  scopes both catalog and shared jobs; live permission acceptance remains separate.

Do not infer UI/MCP parity from the shared adapter's test coverage, or promote
prototype transport usage into an approved exception to the mandatory SDK policy
in [AGENTS.md](../../AGENTS.md).

## Component maps

Each area keeps its integration status in its own map, so parallel changes edit
different files:

- [SDK catalog, pricing and history](sdk-runtime.md)
- [Scene inputs and application boundaries](scene-inputs.md)
- [Workflows, Studio and Library](workflows-and-library.md)

## Local prototype records

The catalog worker manager retains read-only local registry access for saved
media tools and status inspection. It has no client factory, paid submission,
raw estimate, polling, upload, download or automatic resume methods. Starting it
or changing online access, credentials or project does not modify old records or
send requests for them. New generation and remote recovery belong to the scoped
SDK JobSession. No second job engine or prototype migration is provided.

For a prototype record, local MCP `job_status` reads the saved snapshot and
`wait_for_job` returns it immediately, even when nonterminal, with guidance to use
`recover_cloud_job` under explicitly selected credentials. It does not imply the
saved remote status is current. Cold lookups need no manager or complete credentials.
Known cloud jobs can be recovered through the SDK; applying their results still
requires a separately approved destination. Local video insertion and audio
preview continue to use their existing explicit file controls.

An unbound `job_done` event may project a local status row but cannot invoke an
image, material, mesh, media or render-lane application callback. It displays
recovery guidance instead. Shared delivery retains its own scope, receipt and
scene guards. The
[service operation inventory](../SDK_ADOPTION.md#service-operation-inventory)
records removal of the unused prototype service helpers.

## Shared runtime components

The table describes implemented connections in this checkout. It does not certify
live provider behavior or physical interaction. See the
[candidate evidence](../maintenance/release-acceptance.md) for tested artifacts
and environments, and [#494](https://github.com/scenario-labs/blender-plugin/issues/494)
for the open checks.

| Component | Current connection | Remaining boundary |
| --- | --- | --- |
| Scoped SDK commands | [SDKAdapter](../../blender_master/core/api/sdk_adapter.py) serves the selected catalog and job pools. Adopted service operations and tracked exceptions are listed in the [SDK guide](../SDK_ADOPTION.md#service-operation-inventory). | Live authentication/provider acceptance; unsupported operations are not implied by SDK availability. |
| Catalog and quotes | [SDKCatalog](../../blender_master/core/api/sdk_catalog.py) owns model browsing; [ModelJobs](../../blender_master/blender/model_jobs.py) routes UI/MCP exact quotes through the selected JobSession coordinator and workers. | Catalog browsing alone creates no quote or spending approval. Full retained-lane live acceptance remains. |
| Durable intent and coordination | [JobSession](../../blender_master/blender/job_session.py) uses the scoped [store](../../blender_master/core/jobs/store.py) and [coordinator](../../blender_master/core/jobs/coordinator.py). Model forms, workflows, Film generation and recovery share this application owner. | Uncertain submissions require reconciliation; they cannot be retried as new paid requests. |
| Worker ownership | [RuntimeState](../../blender_master/blender/runtime.py) selects one active session; its [workers](../../blender_master/core/jobs/workers.py) outlive panel closure. Retirement stops admission while old owners retain in-flight persistence and cleanup. | Retired owners cannot deliver into a replacement connection or scene; cleanup failures may retain ownership for retry. |
| Origin and stale-result protection | [JobSession](../../blender_master/blender/job_session.py) binds entry points to the selected credentials/project and captured scene/target. Restart recovery uses fresh context and destination approval. | Saved names or IDs cannot restore live scene authority; see the [context contract](../BLENDER_JOB_CONTEXT.md). |
| Result downloads | [ModelJobs](../../blender_master/blender/model_jobs.py) drives saved manifests, bounded transfers and explicit interrupted-download recovery for model lanes. [Transfers](../RESULT_TRANSFERS.md) retain verified receipts and configured storage hosts. | Only admitted Image jobs automatically apply supported images to their original scene; other model results need explicit destination approval. Unsupported formats and uncertain states remain saved for inspection. |
| Result previews | [Result previews](../RESULT_PREVIEWS.md) give the selected [JobSession](../../blender_master/blender/job_session.py) a main-thread scheduler and the [workers](../../blender_master/core/jobs/workers.py)' dedicated preview lane. Native preview tiles, workflow review previews, waveforms, private player copies and local MCP [`inspect_result_previews`](../MCP.md#saved-result-previews) use that scheduler; the guide owns each source, cache and offline process. | Clip display is #445, and live thumbnail coverage is not established. Desktop checks of preview tiles, playback, waveforms and review previews continue in #494. |
| Application claims | Native [saved-job controls](../../blender_master/blender/job_recovery.py) and [MCP result commands](../MCP.md) prepare and apply image, media, camera background, image plane, saved model package, material, World and supported mesh-edit destinations through ModelJobs/JobSession. Claims precede scene mutation; known receipt retries do not repeat it. The native and MCP Render Video first-frame handoff is a form binding: it verifies the saved image but takes no claim and leaves the job state unchanged. | Restarted uncertain claims require inspection. Format, target, rollback and undo limits differ by application; no atomic blend-file save is promised. Remaining first-frame handoff checks continue in #494. |
| Prompt Spark | [Prompt commands](../SDK_ADOPTION.md#prompt-spark-command-boundary) use exact quotes, durable submission and complete text recovery on the shared workers. Native/MCP New, Rewrite and Translate require unchanged-field approval; render preparation has a separate Spark approval. | Live provider acceptance remains; Spark approval does not authorize the subsequent render generation. |
| Uploads | [Reference uploads](../SDK_UPLOADS.md) use private staging, signed storage transfers and durable SDK commands on the shared workers. Generation and workflow forms attach through guarded bindings; native/MCP recovery and saved-reference attachment require the selected scope and fresh destination approval. | Live upload/result journeys remain open. |
| Model forms | [Schema forms](../../blender_master/core/schema/forms.py) validate adopted model inputs before shared pricing and submission. | Trained LoRAs and compositions use routes checked before quoting; a private composition is unverified, and the desktop recheck of project defaults continues in #494. |
| Mesh and World | [Mesh](../MESH_APPLICATION.md) and [World](../WORLD_APPLICATION.md) application have explicit UI/MCP destination flows for supported saved results. The native and MCP [Environment lane](../MCP.md#environment-lane-360-panoramas) generates panoramas through verified [model contracts](../../blender_master/core/scene/panorama_contract.py) and leaves results saved for World approval. | HY World output, seam/pole review and the remaining desktop evidence for the Environment tab (the rebased composer tab row and a local panorama file upload) continue in #494; local application does not close them. |

The job lifecycle records intent before submission, binds an exact estimate to
scope and origin, and treats transport uncertainty as recoverable uncertainty.
A timeout does not authorize another paid request. Follow each component guide
for its actual state machine and tested boundaries.

## Local MCP queue lifetime

The main-thread executor in [server.py](../../blender_master/mcp/server.py) admits each
queued request once before its monotonic deadline. Expiry and shutdown cancel
requests that have not started; a later GUI/headless pump or server restart cannot
execute them. Queue admission, start and shutdown are synchronized, while handlers
run without holding the admission lock. Shutdown therefore releases queued callers
without waiting for an unrelated tool to finish.

A timeout after the handler starts reports an unknown outcome. The executor neither
interrupts nor replays the handler, and a completed result wins a concurrent timeout
observation. This local boundary does not replace durable request identity or remote
job recovery. The [MCP security model](../MCP.md#security-model) states what
clients see.

## Where to make a change

- Pure request, schema, persistence and scene-planning logic belongs under
  `blender_master/core/`, without importing `bpy`.
- Blender state, operators and main-thread application belong under
  `blender_master/blender/`; see [Blender boundaries](blender.md).
- Protocol/transport code belongs under `blender_master/mcp/`; scene tools still obey
  the Blender main-thread rule.
- [Unit tests](../../tests/unit/) exercise pure logic; [native tests](../../tests/blender/)
  exercise the installed package. [Smoke scripts](../../tests/smoke/) are opt-in
  paid work, never part of documentation maintenance.
- Build, installation and isolation are owned by [tools/](../../tools/) and
  [Makefile](../../Makefile), not a second packaging path.

## Acceptance boundaries

0.10.0 delivered consolidated adoption, the shared runtime and the views. The
open checks, fixes and decisions are in
[#494](https://github.com/scenario-labs/blender-plugin/issues/494), and the
rest of browser sign-in (secure storage) is open under
[#67](https://github.com/scenario-labs/blender-plugin/issues/67). Offline
serialization tests and source inspection do not satisfy live or native
acceptance criteria.

The current release follows the [API-key release plan](../maintenance/release-plan.md).
A browser sign-in does not relax credential precedence, project scope or paid-job safety.
