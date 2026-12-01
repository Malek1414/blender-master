---
{
  "type": "Evidence",
  "id": "tests-smoke-readme",
  "title": "tests/smoke/README.md evidence",
  "evidence": {
    "path": "tests/smoke/README.md",
    "coverage": "source-reviewed",
    "reviewed_at": "2026-11-04",
    "reviewed_revision": "a316f6a00c2c126d63e349f492fd9340d7ca7e3b",
    "limits": "Source-reviewed against the smoke tools, the shared panorama contract and the workflow. No live quote, upload, paid generation, hosted or scheduled run, or Blender report run; provider acceptance of the committed monthly plan and reference image is not established.",
    "sources": [
      ".github/workflows/smoke.yml",
      "blender_master/core/jobs/result_metadata.py",
      "blender_master/core/jobs/results.py",
      "blender_master/core/jobs/upload_sources.py",
      "blender_master/core/jobs/upload_store.py",
      "blender_master/core/jobs/upload_transfers.py",
      "blender_master/core/jobs/uploads.py",
      "blender_master/core/scene/panorama.py",
      "blender_master/core/scene/panorama_contract.py",
      "tests/blender/test_panorama_report.py",
      "tests/fixtures/models/model_google-gemini-3-1-flash.json",
      "tests/fixtures/models/model_patina-material.json",
      "tests/fixtures/synthetic/reference-toadstool-512.png",
      "tests/smoke/monthly-plan.json",
      "tests/smoke/smoke_image.py",
      "tests/smoke/smoke_image_to_3d.py",
      "tests/smoke/smoke_material.py",
      "tests/smoke/smoke_video.py",
      "tests/unit/test_panorama.py",
      "tests/unit/test_panorama_report.py",
      "tests/unit/test_reference_fixture.py",
      "tests/unit/test_smoke_ci.py",
      "tests/unit/test_smoke_image.py",
      "tests/unit/test_smoke_inputs.py",
      "tests/unit/test_smoke_monthly.py",
      "tests/unit/test_smoke_panorama.py",
      "tests/unit/test_smoke_suite.py",
      "tools/blender_env.py",
      "tools/panorama_report.py",
      "tools/smoke_ci.py",
      "tools/smoke_image.py",
      "tools/smoke_inputs.py",
      "tools/smoke_model.py",
      "tools/smoke_suite.py"
    ]
  }
}
---

Evidence for [the canonical document](../../tests/smoke/README.md).
