---
{
  "type": "Evidence",
  "id": "docs-model-payload-audit",
  "title": "docs/MODEL_PAYLOAD_AUDIT.md evidence",
  "evidence": {
    "path": "docs/MODEL_PAYLOAD_AUDIT.md",
    "coverage": "source-reviewed",
    "reviewed_at": "2026-11-04",
    "reviewed_revision": "a316f6a00c2c126d63e349f492fd9340d7ca7e3b",
    "limits": "Source-reviewed against the audit tool, API contract workflow, failure reporters and SDK adapter. No live audit, workflow dispatch or Scenario call; hosted scheduling and issue reporting are not exercised.",
    "sources": [
      ".github/workflows/api-contract.yml",
      "docs/MODEL_PAYLOAD_AUDIT.md",
      "pyproject.toml",
      "blender_master/blender_manifest.toml",
      "blender_master/core/api/catalog.py",
      "blender_master/core/api/sdk_adapter.py",
      "blender_master/core/schema/forms.py",
      "blender_master/core/schema/params.py",
      "blender_master/sdk-wheel-lock.json",
      "tests/blender/test_sdk_bundle.py",
      "tests/fixtures/models/model_hdri-skybox.json",
      "tests/fixtures/models/model_hunyuan-world-image-to-skybox.json",
      "tests/fixtures/models/model_sc-upscale-flux-skybox.json",
      "tests/fixtures/models/model_scenario-skybox-flux.json",
      "tests/fixtures/models/model_scenario-skybox-gpt.json",
      "tests/unit/test_api_contract_workflow.py",
      "tests/unit/test_audit_payloads.py",
      "tests/unit/test_ci_failure.py",
      "tests/unit/test_dev_config.py",
      "tests/unit/test_scenario_sdk_contract.py",
      "tests/unit/test_wheel_bundle.py",
      "tools/audit_payloads.py",
      "tools/dev_config.py",
      "tools/report_api_failure.py",
      "tools/report_ci_failure.py",
      "uv.lock"
    ]
  }
}
---

Evidence for [the canonical document](../MODEL_PAYLOAD_AUDIT.md).
