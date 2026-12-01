# Commits and pull requests

Use a short-lived `type/issue-description` branch. Independent PRs and the bottom
of a stack target `main`; dependent PRs target their immediate parent branch.
Respect the recorded base of an existing stacked PR; do not silently retarget it.
Review the complete incremental diff and dependencies. Preserve unrelated work
in other branches.

`commitlint.config.ts` is authoritative for Conventional Commit types, scopes,
the 120-character header limit and the no-em-dash rule. Choose the type from the
final diff, not the inherited title. Write `type(scope): summary` with an imperative
summary and no trailing period. For example,
`fix(blender): preserve the current frame after a viewport capture`.

| Type                   | Change                                                    |
| ---------------------- | --------------------------------------------------------- |
| feat / fix / perf      | New capability, corrected product behavior or performance |
| refactor               | Product structure with unchanged behavior                 |
| test                   | Tests only                                                |
| docs                   | Documentation, agent instructions and command Markdown    |
| build                  | Package/build configuration                               |
| ci                     | Workflows and automation                                  |
| style / chore / revert | Formatting, maintenance or a revert                       |

Squash merges use the PR title as the commit header. Keep branch commits
conventional too: current CI checks them. Branch commit bodies are optional;
keep them to a sentence or two. A missing scope is a warning; when a
scope fits, choose it from the map below. Every accepted type can appear in the
generated release notes; see [release behavior](../RELEASING.md#included-commit-types).

Mark a breaking change with `!` before the colon, such as
`feat(mcp)!: rename a tool`, or a `BREAKING CHANGE:` footer. Describe the behavior
consumers must adapt to. Split unrelated changes into separate PRs so a squash
commit describes one concern. Preserve contributor trailers in the squash body.

## Scopes

The ordered scope list follows [commitlint.config.ts](../../commitlint.config.ts).
Tests for a product area keep that area's scope; `tests` names harness changes.

| Scope | Responsibility |
| --- | --- |
| `core` | Cross-cutting `blender_master/core` behavior, including configuration and history |
| `api` | `blender_master/core/api`: SDK adapter, service operations and catalog |
| `jobs` | `blender_master/core/jobs`: durable jobs, workers, transfers and records |
| `scene` | `blender_master/core/scene`: captures, materials, placement and scene planning |
| `schema` | `blender_master/core/schema`: forms and model parameter validation |
| `blender` | `blender_master/blender` glue and `blender_master/prefs.py`: operators, application and lifecycle |
| `ui` | Panels, forms, popovers, model picker, prompt tools, icons and `docs/UI_STYLE.md` |
| `composer` | `blender_master/blender/composer` and `blender_master/core/ui/composer_layout.py` |
| `mcp` | `blender_master/mcp` and `blender_master/blender/mcp_service.py` |
| `tests` | Shared test harnesses, fakes and fixture recording |
| `tools` | `tools/` and the Makefile |
| `docs` | README, documentation and the user guide |
| `ci` | Workflows, rulesets and hooks |
| `deps` | Dependency, Blender and action version pins |
| `release` | Release configuration, version fields and changelog automation |
| `agents` | Agent instructions, skills, commands and configuration |
| `repo` | Licenses, community policies, templates and ownership files |

## PR descriptions and review

Complete the [PR template](../../.github/pull_request_template.md). Tick only checks
you performed; explain an unticked one only when the change needed it. A pending
human review is not approval:
agents may submit a reviewable PR, but must not mark that review complete.
Original contributions use the repository's GPL-3.0-or-later license. Adopted
sources retain their original compatible licenses, notices and attribution.

Start PR descriptions with `## What does this PR change?` from the template.
State the problem and the change in one to three sentences; add a before/after
only for a behavior change. Name any action needed after merge and any known gap.
List validation one line per command with its result. Omit file lists, test-case
lists and narrative the diff already shows. Automated summaries describe the final
diff; do not invent passing counts, approvals or authorship. Use `Closes` only for
fully completed issues and `Refs` for partial work, saying what remains.
Before creating or updating a PR, read related issues and check their current
acceptance criteria against the final diff and verified evidence. Add missing
references, explain remaining scope for partial work, and verify GitHub's closing
links. Closing keywords in a PR description only apply when it targets the default
branch; recheck stacked PRs after retargeting. Carry verified references into the
squash message and check issue state after an authorized merge. Generated release
notes and historical keywords are not evidence that an issue is complete.
Preserve actual contributor attribution. Keep issue references in commit footers.
For Codex-assisted commits, follow the accurate model attribution or fallback
trailer in [AGENTS.md](../../AGENTS.md#codex-commit-attribution). Name any other
contributing harness and preserve its contributor trailers too.
Write multiline PR bodies/messages to files and use `--body-file` or `-F`,
with proper shell quoting.

When asked to check or address a PR review comment, always reply in that
comment's GitHub thread after investigating. State the outcome concisely:
link the pushed fix commit and relevant validation, explain why no change is
needed, or describe what remains unresolved. Apply this to human and bot
comments alike. A local fix or a chat response alone does not complete the
review follow-up. Do not claim a fix is pushed before it is available remotely.

For local commit linting, install the Node tooling with the Node version in
`.nvmrc` and `pnpm install --frozen-lockfile`, then run the command from
`.github/workflows/pr-name.yml`:
`pnpm exec commitlint --config commitlint.config.ts --verbose`.
The root `package.json` holds development tooling only, never extension code.

Do not manually bump package versions or edit release notes in an unrelated PR.
Read the actual release workflow/configuration before describing release behavior.
New release tags use `blender-plugin-vX.Y.Z`; package versions stay `X.Y.Z` and
release ZIPs stay `scenario-X.Y.Z.zip`. Preserve historical `v*` tags and releases.

### Screenshots

Show a visible change (panel, composer, viewport result or site page) with
screenshots in a Markdown table, before and after for UI changes.
[Repeatable GUI screenshots](../../CONTRIBUTING.md#repeatable-gui-screenshots)
capture the Blender UI. Attach images by dragging them into the PR description
or a comment; never commit them or push asset branches. The images are public:
show no credentials, account or project names, or private assets.

GitHub has no command-line upload for attachments, so an agent prepares the drop:

1. Save the images in `workdir/pr-screenshots/<branch>/` with numbered names,
   such as `01-sidebar-before.png`.
2. Put a placeholder naming each file in the table cell where it belongs:

   ```markdown
   | Before | After |
   | --- | --- |
   | [drop 01-sidebar-before.png] | [drop 02-sidebar-after.png] |
   ```

3. Give the person the folder's absolute path, opened in their file manager
   when possible. They drop each file on its placeholder and delete the
   placeholder text.

## Review readiness and acceptance follow-ups

Move a scoped, reviewable change out of draft when its implementation is complete
and relevant checks provide enough evidence for review. Distinguish PR review
readiness, merge approval and complete product/release acceptance. An untested
configuration is an evidence gap; it is not by itself a demonstrated defect.

Do not keep a PR in draft solely because broader acceptance or untested edge
cases remain, such as additional DPI settings or IME composition. Record each
gap in the owning issue with a concrete check and expected result, link it from
the PR, and state the verified boundary. Keep acceptance checkboxes unchecked
until there is evidence. Do not silently turn a release or parent-issue criterion
into a draft gate for every incremental PR.

A draft blocker must name unfinished work required for meaningful review, a
concrete defect requiring a fix, or an explicit maintainer instruction to keep
the PR draft. Identify the reason and its source. Required CI, human approval,
merge authorization and release gates still apply at their respective stages;
ready-for-review does not attest to their completion.

## Stacked pull requests

Use a stack when a change needs another unmerged PR. For example,
`main <- first <- second <- third` gives each PR an incremental review diff.
Unrelated changes remain independent PRs targeting `main`.

Record the parent PR, exact parent commit used for validation and merge order in
each description. Describe and validate that PR's own changes against its parent;
keep inherited work out of its summary and squash message. Preserve existing
review discussions, contributor trailers and artifact-specific validation limits.
A knowledge record's
[`reviewed_revision`](../maintenance/knowledge.md#evidence-records) is always a
durable main commit, never a parent branch.

Before retargeting an existing chain, fetch its current heads and inspect their
ancestry. Changing the base alone cannot repair diverged history. Rebase from the
bottom upward, replaying only each child's commits after its recorded old parent
onto the new parent. Reconcile copied fixes against the resulting code and tests
instead of reintroducing obsolete versions. Inspect the incremental diff, run
appropriate validation, and push rewritten branches with an explicit
`--force-with-lease=<ref>:<observed-sha>`. Stop if a remote head changed; inspect
that work before retrying. Retarget only to the verified immediate dependency.

When available, register the chain as a
[native GitHub stack](https://docs.github.com/en/pull-requests/reference/stacked-pull-requests)
using the [stack API](https://docs.github.com/en/rest/pulls/stacks). Confirm its
order, trunk and current heads after registration. GitHub applies trunk protections
and checks to native stacks. Check the actual required statuses after restacking;
local validation and earlier approvals do not establish approval of a new head.

Merge only the scope explicitly authorized by the maintainer. In our usual
one-at-a-time workflow, start with the bottom PR. GitHub can merge a selected
native-stack PR together with its unmerged ancestors, so choosing a higher PR
requires authorization for all of them. After a squash merge, fetch and inspect
GitHub's updated targets and heads before doing any local rebase. Reconcile
remaining descendants in order if automatic restacking did not finish, verify
that merged changes no longer appear in their diffs, and refresh affected checks,
descriptions and requested reviews. Stacking never authorizes release publication.

## Local hook maintenance

[Optional hooks](../../.pre-commit-config.yaml) use local commands from the locked
uv development group: pre-commit, its standard file-hygiene hooks,
conventional-pre-commit and Ruff. Update their exact development pins with
`uv add --dev PACKAGE==VERSION`, review `uv.lock`, and run the hook regression
tests. `pre-commit autoupdate` does not update these local uv-managed tools.
No Ruff hook version can drift from CI because both invoke the same dependency.

The commit-msg hook checks accepted types and allows ordinary merge/fixup
messages. CI remains authoritative for scopes, header length and the complete
commit policy. The branch hook rejects direct commits on `main`; these optional
local checks do not change repository protection settings.

The [secret guard](../../tools/check_secrets.py) checks forbidden paths and added
lines from the Git index, so an unstaged edit cannot hide staged content. Run it
directly with `uv run --locked --no-env-file python tools/check_secrets.py`; filenames
after `--` restrict the scan. It reports file, line and pattern, never the matched
line or value. It recognizes common credential/token/signed-URL shapes and rejects
environment files except `.env.example`, private keys, local state and build
artifacts. It is not a full security scan. Existing unchanged content, binary/media
content, its own source and unit-test module, and deliberately marked `secrets-allow`
lines are outside the content scan; review any exception carefully. Only
`tools/blank.blend` is permitted among Blender scenes, and job-registry fixtures
must remain under `tests/fixtures/`.

Tests run the actual hook framework in disposable Git repositories, covering
staging, redaction, commit-message rejection, changed-file formatting and fixture
preservation. No hooks are installed into a contributor's checkout by CI or
the unit suite. Hooks are a local convenience; the repository's CI remains the
review gate and lints the whole Python tree.

## GitHub Actions updates

[Dependabot](../../.github/dependabot.yml) checks weekly, waits seven days
after a release before proposing it, and opens one PR per ecosystem: GitHub
Actions in workflows and local composite actions (`ci(deps)`, `area:ci`), the
Node tooling in `package.json` (`chore(deps)`, `area:tooling`; `@types/node`
stays on the `.nvmrc` major) and the ClusterFuzzLite builder image (`ci(deps)`).
Do not add `include: scope`, which would append a second dependency scope.

Keep third-party action references pinned to a full 40-character commit SHA with
the release version in a trailing comment, for example
`uses: actions/checkout@<sha> # vX.Y.Z`. Review generated SHA and version-comment
changes together, including upstream release notes, workflow permissions and CI
results. Dependabot update PRs follow the ordinary review and merge process.

[The offline house-rule checker](../../tools/check_rules.py) implements
`actions-pinned` for workflow YAML and local composite-action manifests; see
[house rules](#house-rules) for its other rules. Run `make check-rules`, or use
`uv run --locked --no-env-file python tools/check_rules.py` with explicit file
paths and optional `--rule actions-pinned`. `--list` reports every rule. The
unit suite checks the repository and exercises failure cases, so ordinary unit
CI also enforces the convention.
The default scan includes tracked files and new files that Git does not ignore,
so a proposed workflow is checked before it is staged.

Write `uses` on its own line with a plain, single-quoted or double-quoted value.
Remote actions and reusable workflows need a lowercase 40-character SHA and a
trailing full release-version comment such as `# v1.2.3`; ClusterFuzzLite's
actions, which publish only a `v1` tag, take `# v1`. Local `./` references
use the caller checkout; `docker://` references remain outside this rule.
Multiline values, aliases and flow-style action declarations fail with a request
to use the supported form. Script block contents and comments are not action
declarations. This is a line-oriented convention check, not a general YAML
validator; it does not resolve tags or prove a comment matches its SHA. Review
upstream release identity and use workflow validation for those separate checks.

Python/SDK updates are not automated and require
the [dependency bundle procedure](../SDK_BUNDLE.md); adding automatic updates for
them requires coordinating development pins with the exact packaged wheel bundle.
The repository's Actions settings also require full-SHA pinning, so GitHub
refuses a workflow run that references an unpinned action. Local checks do not
prove that GitHub's administrative gates are enabled.

## House rules

The same checker enforces the remaining house rules. Each violation prints
`path:line: rule: message` and the command exits 1.

| Rule | Checks |
| --- | --- |
| `spdx` | First-party source and configuration files carry the copyright and GPL-3.0-or-later lines within their first 10 lines. Shared skills pinned in `skills-lock.json`, the Blender manifest and `pnpm-lock.yaml`, which `REUSE.toml` covers, are skipped. |
| `em-dash` | No em dash in any text file except the licence texts. |
| `markdown-wrap` | Markdown prose wraps at 100 columns. A longer line fails only if it can break after column 100 outside code spans, links and inline HTML; never start a wrapped line with a list, heading or quote marker. Tables, headings, HTML, frontmatter, fences, generated blocks, `CHANGELOG.md`, `.github/`, `tests/fixtures/`, `docs/knowledge/` and vendored skills are skipped. |
| `bpy-boundary` | `blender_master/core` and the MCP modules other than `sandbox.py`, `tools_blender.py` and `tools_scenario.py` import no Blender-only module, numpy included. |
| `approved-dependencies` | `scenario/` imports only the standard library, Blender's modules, the package and the distributions pinned in `blender_master/sdk-wheel-lock.json`. [Wheel-bundle tests](../../tests/unit/test_wheel_bundle.py) keep the manifest wheels, that lock, its notices and the SDK closure in `uv.lock` identical. |
| `sdk-adapter` | Only `sdk_adapter.py` and `sdk_extensions.py` import `scenario_sdk` or `httpx`. Signed storage and other distinct protocols keep their own clients; review still verifies each documented SDK exception. |
| `public-content` | No line matches [the denylist](../../tools/public_content_denylist.txt). Reports name the pattern's line number, never the matched text; keep its patterns generic. |
| `version-literal` | The manifest version appears only in the release-please files, `CHANGELOG.md`, dependency locks, `docs/maintenance/` records and the sample releases in `tests/`. |
| `no-snapshot-dirs` | No tracked path under `versions/` or an `archive/` directory. |

These are convention checks, not proof: an import scan cannot establish that an
SDK gap is real, and a denylist cannot recognize every private value.
[REUSE.toml](../../REUSE.toml) records the licence of files that cannot carry a
header, including third-party notices. `make lint-licence` runs the locked
`reuse lint`, which Python lint CI also runs.

## Scorecard triage

[Scorecard CI](../../.github/workflows/scorecard.yml) runs on pushes to `main` and
each Monday. It publishes the repository's supply-chain posture to the
[public Scorecard viewer](https://scorecard.dev/viewer/?uri=github.com/scenario-labs/blender-plugin),
uploads SARIF to the Security tab alongside CodeQL, and retains a public
`scorecard-sarif` workflow artifact for five days. A low score is a triage signal,
not a release blocker; never add `scorecard` to the required checks.

After the first default-branch run, verify its success, the numeric `score` at
`https://api.scorecard.dev/projects/github.com/scenario-labs/blender-plugin`,
the README badge, and both CodeQL and Scorecard in code-scanning analyses.
Inspect alerts with:

```sh
gh api 'repos/scenario-labs/blender-plugin/code-scanning/analyses' --paginate --slurp --jq '[.[][] | .tool.name] | unique'
gh api 'repos/scenario-labs/blender-plugin/code-scanning/alerts?tool_name=Scorecard&state=open'
```

Check that the workflow does not report its own permissions as a finding. Local
workflow validation cannot establish publication, badge availability or a score.
The artifact is public; code-scanning access follows GitHub's repository roles.
Schedules on public repositories can be disabled after 60 days without activity;
a maintainer can re-enable the workflow in Actions.

Preserve the [upstream publication restrictions](https://github.com/ossf/scorecard-action/blob/v2.5.0/README.md#workflow-restrictions)
when updating this workflow. Publishing uses the job's OIDC permission and the
default GitHub token; rulesets do not require an additional PAT. Keep write
permissions inside the publishing job and its steps restricted to the approved
actions. If the repository switches to a selected-actions allow-list, include
`ossf/scorecard-action@*` through the separately authorized administration process.

Scorecard's Signed-Releases check looks for attached signature or provenance
files; the repository attestation store alone does not satisfy that check.
Investigate findings against the actual [release procedure](../RELEASING.md)
and repository settings before changing them merely to improve a score.

## Link check

[The read-only link workflow](../../.github/workflows/links.yml) checks Markdown
changes on pull requests. [Its scheduled caller](../../.github/workflows/links-scheduled.yml)
runs each Monday and on manual dispatch; only that caller can file issues.
New PR pushes cancel superseded scans for the same PR; the scheduled caller
retains its separate serialized queue.
Neither workflow belongs in `ci-ok` or the required checks because external
sites can fail independently of a code change.

Lychee 0.24.2 treats redirects as failures. The scanner defaults to two
concurrent requests per host, spaces requests by at least 500 ms and waits at least
five seconds before retries, as set in [the shared configuration](../../lychee.toml).
CI and local scans use the same settings and report per-host statistics. These
limits apply within each scan, not across independent runners; persistent 429s
can still reflect server or shared-IP limits. Rate-limit responses remain failures,
and redirects remain rejected. Write the final destination URL,
for example `https://www.scenario.com/`. The
[input selector](../../tools/link_inventory.py) includes tracked and nonignored
proposed Markdown and deduplicates instruction adapters through their
in-repository Markdown targets. The root `CHANGELOG.md` is excluded:
release-please owns that generated file and
can emit `/issues/` links for pull requests that GitHub redirects to `/pull/`.
This whole-file exception includes its retained authored preamble and hand-written
history; their links are not checked automatically by this workflow. Review the
file through the [release procedure](../RELEASING.md); this exception does not
verify any of its destinations. All other authored Markdown, including nested
changelogs, still rejects redirects. Adapters resolve through the same inventory
safety checks before the generated-file exception applies. Ignored private
notes and generated reports are not scanned. The existing knowledge checker
continues to check local links and fragments offline.

Install the pinned lychee binary from its
[official release](https://github.com/lycheeverse/lychee/releases/tag/lychee-v0.24.2),
then run from the repository root:

```sh
uv run --locked --no-env-file python tools/link_inventory.py --output workdir/link-check/inputs.txt
lychee --no-progress --max-redirects 0 --exclude-loopback \
  --config lychee.toml --host-stats \
  --files-from workdir/link-check/inputs.txt
```

Pages requiring authentication or blocking automated clients belong in
[.lycheeignore](../../.lycheeignore) with a precise pattern and reason. In addition
to Scenario service endpoints, Blender's browser challenge, GNU.org licence pages
that time out from hosted runners and reserved examples, the current exceptions
cover the repository's exact login forms and internal organization pages that
require access. These exclusions do not verify those
destinations.
Do not silence a new redirect by excluding an entire public host.

The scheduled caller creates or comments on the exact open Task
`docs: broken or redirected links`, labeled `documentation` and `area:docs`.
Serialized runs and paginated title matching avoid search-index lag and duplicate
reports. Fix the links or investigate the scan failure, then close the issue.
The `links-report` artifact retains the inventory and report for 14 days; setup
failures without a report still link to the failing run. API or runner outages
can prevent reporting and must be checked in Actions.

When changing scan/report delivery, verify a clean dispatch on `main`, a
deliberately broken-link PR rejection and two authorized failing manual dispatches
updating one tracking issue. Inspect the report and reporter job, not just the
workflow conclusion: a scheduled scan can finish green after reporting bad links.
Hosted acceptance evidence is recorded in [#47](https://github.com/scenario-labs/blender-plugin/issues/47).
Local scans and mocked reporting tests do not establish hosted delivery.
