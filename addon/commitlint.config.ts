// SPDX-FileCopyrightText: 2026 Scenario Inc.
// SPDX-License-Identifier: GPL-3.0-or-later
// Single source of truth for commit headers and PR titles.
// Types come from @commitlint/config-conventional; the scope list below is the
// one the contributor guide mirrors. CI installs commitlint from pnpm-lock.yaml
// (see .github/workflows/pr-name.yml and .github/workflows/commitlint.yml).
// To run the same check locally with the Node version in .nvmrc:
//
//   pnpm install --frozen-lockfile
//   printf '%s\n' "feat(ui): my title" | pnpm exec commitlint --config commitlint.config.ts --verbose

import type { Plugin, UserConfig } from "@commitlint/types";

// U+2014 written as a code point so that this file contains no em dash itself.
const EM_DASH = String.fromCharCode(0x2014);

const houseRules: Plugin = {
  rules: {
    // House style: no em dashes anywhere, commit messages and PR titles included.
    "no-em-dash": ({ raw }) => [
      !(raw ?? "").includes(EM_DASH),
      "no em dashes in commit messages or PR titles (house style, see CONTRIBUTING.md)",
    ],
  },
};

const config: UserConfig = {
  extends: ["@commitlint/config-conventional"],
  plugins: [houseRules],
  rules: {
    // Allow longer headers than the 100-character default (same as the sibling repos).
    "header-max-length": [2, "always", 120],
    // Off: long URLs and Co-Authored-By trailers exceed the 100-character default.
    "body-max-line-length": [0, "always", 200],
    "footer-max-line-length": [0, "always", 200],
    // Off: Blender, Rodin, Patina, MCP and GLB start many subjects.
    "subject-case": [0],
    // Warn, never fail: the release-please PR is "chore: release X.Y.Z" with no scope.
    "scope-empty": [1, "never"],
    "scope-enum": [
      2,
      "always",
      [
        "core", // blender_master/core cross-cutting: config.py, history.py
        "api", // blender_master/core/api: REST client, catalog, generate, jobs endpoints, llm, spark
        "jobs", // blender_master/core/jobs: manager, records
        "scene", // blender_master/core/scene: blockout, capture plan, material plan, placement, render prompt, shot plan, spz
        "schema", // blender_master/core/schema
        "blender", // blender_master/blender bpy glue: operators, props, apply_*, handlers, pump, registry, runtime, prefs
        "ui", // panels, params_ui, popover, model picker, prompt tools, icons, docs/UI_STYLE.md
        "composer", // blender_master/blender/composer and blender_master/core/ui/composer_layout.py
        "mcp", // blender_master/mcp and blender_master/blender/mcp_service.py
        "tests", // test harness only; a test for a product area keeps the product scope
        "tools", // tools/ and the Makefile
        "docs", // README.md, docs/, the user guide source
        "ci", // .github/workflows, rulesets, hooks
        "deps", // pins: Blender versions in CI, action versions
        "release", // release-please config and manifest, version fields, CHANGELOG plumbing
        "agents", // AGENTS.md, CLAUDE.md, .claude/
        "repo", // LICENSE, CODE_OF_CONDUCT, SECURITY, templates, CODEOWNERS
      ],
    ],
    "no-em-dash": [2, "always"],
  },
};

export default config;
