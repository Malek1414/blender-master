# SPDX-FileCopyrightText: 2026 Scenario Inc.
# SPDX-License-Identifier: GPL-3.0-or-later
"""Generated reference stays aligned with tool source without importing bpy."""

import importlib.util
import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SPEC = importlib.util.spec_from_file_location("gen_mcp_docs", ROOT / "tools/gen_mcp_docs.py")
generator = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(generator)


def test_committed_reference_matches_all_registered_source_contracts():
    doc = (ROOT / "docs/MCP.md").read_text()
    assert generator.replace_block(doc, generator.generated()) == doc
    mapping = doc.split("## Local server and mcp.scenario.com", 1)[1]
    names = []
    for _, relative in generator.GROUPS:
        for tool in generator.parse_specs(ROOT / relative):
            names.append(tool["name"])
            assert re.search(r"`" + re.escape(tool["name"]) + r"(?:\(|`)", mapping)
    assert len(names) == len(set(names))
    for relative in ("README.md", "docs/USER_GUIDE.md", "docs/MCP.md"):
        assert not re.search(r"\b\d+ tools\b", (ROOT / relative).read_text())


@pytest.mark.parametrize(
    ("start", "end"),
    [(generator.MAP_START, generator.MAP_END), (generator.INTRO_START, generator.INTRO_END)],
)
def test_guide_tool_map_shows_every_registered_tool_once(start, end):
    guide = (ROOT / "docs/USER_GUIDE.md").read_text()
    assert generator.replace_block(guide, generator.generated_map(), start, end) == guide
    block = guide.split(start, 1)[1].split(end, 1)[0]
    shown = re.findall(r'<li tabindex="0"><code>([^<]+)</code></li>', block)
    registered = [
        tool["name"]
        for _, relative in generator.GROUPS
        for tool in generator.parse_specs(ROOT / relative)
    ]
    assert sorted(shown) == sorted(registered)


def test_tool_map_families_route_overlapping_names_to_the_specific_family():
    groups = [
        ("Scene", [{"name": "scene_summary"}, {"name": "render_still"}]),
        (
            "Scenario",
            [
                {"name": name}
                for name in (
                    "bind_film_upload",
                    "recover_reference_upload",
                    "upload_reference",
                    "estimate_workflow",
                    "prepare_blockout_plan",
                    "cancel_prepared_job",
                    "a_future_tool",
                )
            ],
        ),
    ]
    members = generator.families(groups)
    assert members["scene"] == ["scene_summary", "render_still"]
    assert members["film"] == ["bind_film_upload"]
    assert members["jobs"] == ["recover_reference_upload", "cancel_prepared_job"]
    assert members["library"] == ["upload_reference"]
    assert members["workflows"] == ["estimate_workflow"]
    assert members["blockout"] == ["prepare_blockout_plan"]
    assert members["generate"] == ["a_future_tool"]
    rendered = generator.render_map(groups)
    assert '<b>1</b> Film <span class="tool-family-tag">experimental</span>' in rendered
    assert "Generate &amp; place" in rendered


def test_renamed_tool_is_detected_as_documentation_drift(tmp_path):
    source = ROOT / "blender_master/mcp/tools_blender.py"
    changed = tmp_path / "tools_blender.py"
    changed.write_text(source.read_text().replace('"scene_summary",', '"renamed_summary",', 1))
    groups = [
        (generator.GROUPS[0][0], generator.parse_specs(changed)),
        (generator.GROUPS[1][0], generator.parse_specs(ROOT / generator.GROUPS[1][1])),
    ]
    doc = (ROOT / "docs/MCP.md").read_text()
    assert generator.replace_block(doc, generator.render(groups)) != doc


def test_parser_handles_shared_job_properties_and_dynamic_enum_without_execution(tmp_path):
    path = tmp_path / "tool.py"
    path.write_text("""raise RuntimeError("source must never execute")
_JOB_REF = {"job_id": {"type": "string"}, "id": {"type": "string"}}
SPECS = (ToolSpec("example", "First line | summary.\\nArgs: rest", _schema(
    {**_JOB_REF, "lane": {"type": "string", "enum": list(LANES)}}, ["lane"]),
    handler, {"readOnlyHint": True}),)
""")
    tools = generator.parse_specs(path)
    assert set(tools[0]["properties"]) == {"id", "job_id", "lane"}
    assert tools[0]["properties"]["lane"]["enum"] == "list(LANES)"
    rendered = generator.render([("Example", tools)])
    assert "`lane`*: string" in rendered
    assert "read-only annotation" in rendered
    assert "First line \\| summary." in rendered
    assert "Args: rest" not in rendered


@pytest.mark.parametrize(
    "document",
    [
        "no markers",
        "<!-- tools:end --><!-- tools:start -->",
        "<!-- tools:start --><!-- tools:start --><!-- tools:end -->",
    ],
)
def test_malformed_markers_fail_instead_of_rewriting_unrelated_text(document):
    with pytest.raises(ValueError):
        generator.replace_block(document, "replacement\n")


def test_initialize_guidance_identifies_hosted_platform_boundary():
    from blender_master.mcp.protocol import INSTRUCTIONS

    # This is explanatory prose, not a URL validation boundary.
    assert any(word == "mcp.scenario.com" for word in INSTRUCTIONS.split())


def test_initialize_guidance_routes_local_organization_through_review():
    from blender_master.mcp.protocol import INSTRUCTIONS

    review = INSTRUCTIONS.index("prepare_asset_organization")
    assert review < INSTRUCTIONS.index("apply_asset_organization")
    assert "explicit approval" in INSTRUCTIONS
    assert "never repeat an unconfirmed change" in INSTRUCTIONS
    reference = (ROOT / "docs/MCP.md").read_text()
    assert "\n## Asset organization\n" in reference
    assert "(#asset-organization)" in reference
