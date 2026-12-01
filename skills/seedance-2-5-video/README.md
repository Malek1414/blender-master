# Scenario Seedance 2.5 Video Skill

A research-grounded Agent Skill for planning, validating, generating, editing, extending, and reviewing 15 to 30 second Seedance 2.5 videos through the Scenario MCP.

The product reason is simple: creative prompting and API execution need one shared operating system. This skill combines short-form direction with the real Scenario schema, cost approval, job recovery, rights checks, and audiovisual QA.

## What It Covers

- Organic social, performance marketing, brand and product, and gaming playbooks
- Editable 15, 20, and 30 second beat structures
- Text, first-frame, first-and-last-frame, reference, edit, and extension modes
- Image, video, and audio reference roles with explicit exclusions
- Scenario workspace selection, uploads, live schema refresh, dry runs, paid execution, waiting, display, download, and provenance
- Truthful gameplay, exact-typography post-production, dynamic safe zones, accessibility, rights, and release review
- A dependency-free Python request validator with unit and CLI coverage

## Current Scenario Boundaries

The dated contract targets `model_bytedance-seedance-2-5`. At the 2026-08-07 verification point, Scenario exposed 480p or 720p, 4 to 30 seconds or Auto, and image, video, or audio inputs. It exposed no seed, mask, region, direct 3D mesh, or dedicated camera parameter.

The live `model_schema_get` response always wins. A 4K delivery, longer program, exact typography, or direct 3D workflow must be translated into separately validated stages.

## Use

1. Connect and authenticate the [Scenario MCP](https://mcp.scenario.com/).
2. Load this folder as a local skill, or import the sibling `scenario-seedance-2-5-video.skill` archive in a compatible Agent Skill client.
3. Ask the agent to use `$scenario-seedance-2-5-video` and provide a brief or the included [creative brief](assets/creative-brief-template.md).
4. The skill will confirm the workspace, refresh the model schema, validate a private manifest, dry-run the exact request, and stop for approval before paid work.

The local validator can also run directly:

```bash
python3 scripts/validate_request.py path/to/manifest.json
```

Run the repository checks with:

```bash
python3 -B -m unittest discover -s tests -v
```

## Repository Map

- [SKILL.md](SKILL.md): core routing and mandatory gates
- [Model contract](references/model-contract.md): dated Scenario schema and capability boundaries
- [Prompting and modes](references/prompting-and-modes.md): prompt grammar, reference mapping, editing, and extension
- [Short-form playbooks](references/short-form-playbooks.md): social, marketing, brand/product, and gaming structures
- [Operations and QA](references/operations-and-qa.md): executable MCP workflow and acceptance checks
- [Source ledger](references/source-ledger.md): evidence grades, all supplied sources, and contradiction handling
- [Example manifest](assets/generation-manifest.example.json): sanitized provenance structure
- [Validator](scripts/validate_request.py): deterministic preflight
- [Tests](tests/): static contract, validator, CLI, security, and edge-case coverage

## Evidence Policy

Live Scenario schemas and tool contracts define execution. Official ByteDance, Scenario, platform, standards, and developer guidance inform product and release practice. Established production platforms, measurement vendors, and specialist creators inform testable hypotheses, not API promises or guaranteed performance.

All private team, project, job, asset, and signed URL data stays outside this source and the installable archive.
