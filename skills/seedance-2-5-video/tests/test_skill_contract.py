from pathlib import Path
import json
import re
import unittest


ROOT = Path(__file__).resolve().parents[1]


class SkillContractTests(unittest.TestCase):
    def setUp(self):
        self.skill = (ROOT / "SKILL.md").read_text()
        self.operations = (ROOT / "references" / "operations-and-qa.md").read_text()
        self.all_markdown = "\n".join(
            path.read_text()
            for path in [ROOT / "SKILL.md", *(ROOT / "references").glob("*.md")]
        )

    def test_core_safety_sequence_is_present(self):
        for token in [
            "teams_list",
            "projects_list",
            "model_schema_get",
            "dry_run",
            "jobs_wait",
            "asset_display",
        ]:
            self.assertIn(token, self.skill)

    def test_core_routes_every_runtime_guide_and_template(self):
        for path in [
            "references/model-contract.md",
            "references/prompting-and-modes.md",
            "references/short-form-playbooks.md",
            "references/operations-and-qa.md",
            "references/source-ledger.md",
            "assets/creative-brief-template.md",
            "assets/generation-manifest.example.json",
        ]:
            self.assertIn(path, self.skill)

    def test_prompt_spark_policy_preserves_complete_or_verbatim_prompts(self):
        for token in [
            "Prompt Spark is optional",
            "short or underspecified",
            "Pass a complete production prompt directly",
            "requested verbatim",
        ]:
            self.assertIn(token, self.skill)

    def test_frontmatter_and_interface_metadata_are_structurally_valid(self):
        match = re.match(r"^---\n(.*?)\n---", self.skill, re.DOTALL)
        self.assertIsNotNone(match)
        frontmatter = {}
        for line in match.group(1).splitlines():
            key, value = line.split(":", 1)
            frontmatter[key.strip()] = value.strip()
        self.assertEqual(set(frontmatter), {"name", "description"})
        self.assertRegex(frontmatter["name"], r"^[a-z0-9-]{1,64}$")
        self.assertNotIn("--", frontmatter["name"])
        self.assertNotRegex(frontmatter["description"], r"[<>]")
        self.assertLessEqual(len(frontmatter["description"]), 1024)

        interface = (ROOT / "agents" / "openai.yaml").read_text()
        for token in [
            "interface:",
            "display_name:",
            "short_description:",
            "default_prompt:",
            "$scenario-seedance-2-5-video",
        ]:
            self.assertIn(token, interface)

    def test_exact_model_and_limits_are_documented(self):
        for token in [
            "model_bytedance-seedance-2-5",
            "480p",
            "720p",
            "30",
            "generateAudio",
        ]:
            self.assertIn(token, self.all_markdown)

    def test_dreamina_only_claims_are_bounded(self):
        self.assertIn("180", self.all_markdown)
        self.assertIn("upscale", self.all_markdown.lower())
        self.assertIn("not", self.all_markdown.lower())
        self.assertNotIn("Dreamina claims native 4K", self.all_markdown)

    def test_timeout_never_triggers_duplicate_generation(self):
        self.assertIn("timeout", self.skill.lower())
        self.assertIn("job ID", self.skill)

    def test_workspace_selection_confirms_team_before_listing_projects(self):
        ordered_steps = [
            "Call `teams_list`.",
            "Choose or confirm the exact team",
            "Call `projects_list` with the confirmed team ID.",
            "Choose or confirm the exact project",
        ]
        for step in ordered_steps:
            self.assertIn(step, self.skill)
        positions = [self.skill.index(step) for step in ordered_steps]
        self.assertEqual(positions, sorted(positions))

    def test_upload_paths_have_distinct_completion_rules(self):
        self.assertIn("### Inline base64 branch", self.operations)
        self.assertIn("### Multipart branch", self.operations)
        self.assertIn("do not call `upload_asset_complete`", self.operations)
        self.assertIn("Only the multipart branch calls `upload_asset_complete`", self.skill)

    def test_native_video_download_omits_conversion_format(self):
        self.assertIn("Omit `format` for a native video download", self.operations)
        self.assertIn("only when a supported conversion is required", self.operations)
        self.assertNotIn('"format": "mp4"', self.operations)

    def test_external_3d_claim_is_not_attributed_to_dreamina(self):
        boundaries = self.skill.split("## Capability Boundaries", 1)[1]
        boundaries = boundaries.split("## Stop Conditions", 1)[0]
        self.assertIn("Dreamina markets 4K delivery and up to 180 seconds", boundaries)
        self.assertIn("OpenArt and Morphic", boundaries)
        self.assertNotRegex(boundaries, r"Dreamina[^\n]*3D")

    def test_no_dash_characters(self):
        self.assertNotIn("\N{EM DASH}", self.all_markdown)
        self.assertNotIn("\N{EN DASH}", self.all_markdown)

    def test_every_user_supplied_source_is_preserved(self):
        for url in [
            "https://dreamina.capcut.com/seedance/how-to-use-seedance-2-5",
            "https://dreamina.capcut.com/seedance/seedance-2-5",
            "https://dreamina.capcut.com/seedance/seedance-2-5-prompt",
            "https://www.magnific.com/seedance-2-5",
            "https://seedance2.so/blog/seedance-2-prompts-guide",
            "https://morphic.com/resources/how-to/seedance-2-5-guide",
            "https://www.elser.ai/news/seedance-2-5-prompt-guide",
            "https://openart.ai/blog/seedance-2-5-prompt-guide/",
        ]:
            self.assertIn(url, self.all_markdown)

    def test_primary_and_practitioner_source_groups_are_covered(self):
        for token in [
            "https://mcp.scenario.com/docs",
            "ByteDance",
            "BytePlus",
            "TikTok",
            "Meta",
            "YouTube",
            "Steam",
            "Unity",
            "W3C",
            "AppsFlyer",
            "Ipsos",
            "CreativeX",
            "VidMob",
            "Derek Lieu",
            "Curious Refuge",
        ]:
            self.assertIn(token, self.all_markdown)

    def test_all_short_form_durations_and_objectives_are_present(self):
        lower = self.all_markdown.lower()
        for token in [
            "15-second",
            "20-second",
            "30-second",
            "organic social",
            "performance marketing",
            "brand and product",
            "gaming",
        ]:
            self.assertIn(token, lower)

    def test_prompting_modes_and_reference_discipline_are_present(self):
        lower = self.all_markdown.lower()
        for token in [
            "first frame",
            "first and last frame",
            "reference role",
            "exclusions",
            "edit",
            "extend",
            "end state",
            "one dominant move",
        ]:
            self.assertIn(token, lower)

    def test_short_form_release_safeguards_are_present(self):
        lower = self.all_markdown.lower()
        for token in [
            "truthful gameplay",
            "sound-rich",
            "mute-complete",
            "post-production",
            "safe zone",
            "one primary cta",
        ]:
            self.assertIn(token, lower)

    def test_paid_variants_are_staged_after_one_inspected_candidate(self):
        lower = self.skill.lower()
        for token in [
            "choose one candidate before spending",
            "generate and inspect one paid candidate",
            "do not batch paid variants",
            "separate dry run and approval",
        ]:
            self.assertIn(token, lower)

    def test_copyable_assets_are_sanitized_and_valid(self):
        brief = (ROOT / "assets" / "creative-brief-template.md").read_text()
        manifest_path = ROOT / "assets" / "generation-manifest.example.json"
        manifest_text = manifest_path.read_text()
        manifest = json.loads(manifest_text)
        self.assertIn("spend", brief.lower())
        self.assertEqual(manifest["model_id"], "model_bytedance-seedance-2-5")
        values = []

        def collect_strings(value):
            if isinstance(value, str):
                values.append(value)
            elif isinstance(value, list):
                for item in value:
                    collect_strings(item)
            elif isinstance(value, dict):
                for item in value.values():
                    collect_strings(item)

        collect_strings(manifest)
        self.assertEqual(manifest["skill_version"], "1.0.0")
        self.assertEqual(manifest["creative"]["prompt_version"], "v1")
        for value in values:
            self.assertFalse(value.startswith(("team_", "project_", "job_")))
        self.assertNotIn("X-Amz-Signature", manifest_text)

    def test_portable_runtime_tree_has_no_private_ids_or_secret_markers(self):
        runtime_paths = [ROOT / "SKILL.md"]
        for directory in ["agents", "assets", "references", "scripts"]:
            runtime_paths.extend(
                path for path in (ROOT / directory).rglob("*") if path.is_file()
            )

        private_id = re.compile(r"\b(?:team|project|job)_[A-Za-z0-9]{8,}\b")
        forbidden_markers = [
            "X-Amz-Signature",
            "X-Amz-Credential",
            "-----BEGIN PRIVATE KEY-----",
            "Authorization: Bearer ",
        ]
        for path in runtime_paths:
            if path.suffix == ".pyc":
                continue
            text = path.read_text(errors="strict")
            with self.subTest(path=path.relative_to(ROOT)):
                self.assertIsNone(private_id.search(text))
                for marker in forbidden_markers:
                    self.assertNotIn(marker, text)


if __name__ == "__main__":
    unittest.main()
