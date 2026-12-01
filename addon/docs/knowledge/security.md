---
{
  "type": "Evidence",
  "id": "security",
  "title": "SECURITY.md evidence",
  "evidence": {
    "path": "SECURITY.md",
    "coverage": "policy",
    "reviewed_at": "2026-11-04",
    "reviewed_revision": "a316f6a00c2c126d63e349f492fd9340d7ca7e3b",
    "limits": "Policy reviewed against the MCP server, client setup, preferences, credential selection, browser sign-in, Python guard, telemetry relay client and Scorecard workflow. It certifies no implementation; repository security settings, the advisory form and the published Scorecard result were not checked.",
    "sources": [
      ".github/workflows/scorecard.yml",
      "blender_master/blender/mcp_service.py",
      "blender_master/blender_manifest.toml",
      "blender_master/core/api/oauth.py",
      "blender_master/core/config.py",
      "blender_master/core/telemetry/relay.py",
      "blender_master/mcp/client_setup.py",
      "blender_master/mcp/sandbox.py",
      "blender_master/mcp/server.py",
      "blender_master/mcp/stdio_shim.py",
      "blender_master/mcp/tools_blender.py",
      "blender_master/prefs.py"
    ]
  }
}
---

Evidence for [the canonical document](../../SECURITY.md).
