# SPDX-FileCopyrightText: 2026 Scenario Inc.
# SPDX-License-Identifier: GPL-3.0-or-later
"""Receipt-bound static mesh replacement and durable session outcomes."""

import hashlib
import json
import math
import struct
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

import bmesh
import bpy
from helpers import FIXTURES, animated_glb, parts_glb, submodule
from mathutils import Matrix, Quaternion, Vector

FREE_BONES = (
    "Constraints or drivers move the animated bones: remove or mute them, then apply the "
    "animation again"
)


class MeshResultTests(unittest.TestCase):
    def setUp(self):
        self.module = submodule("blender.mesh_result_application")
        self.mesh = submodule("blender.mesh_application")
        self.model = submodule("blender.model_application")
        self.storage = submodule("core.jobs.store")
        self.transfers = submodule("core.jobs.transfers")
        self.before = self.model._snapshot()
        self.previous = bpy.context.scene
        self.scene = bpy.data.scenes.new("Saved mesh edit fixture")
        bpy.context.window.scene = self.scene
        data = bpy.data.meshes.new("Original source mesh")
        data.from_pydata([(0, 0, 0), (3, 0, 0), (0, 3, 0)], [], [(0, 1, 2)])
        data.update()
        self.source = bpy.data.objects.new("Original source", data)
        self.scene.collection.objects.link(self.source)
        self.source.select_set(True)
        bpy.context.view_layer.objects.active = self.source
        bpy.context.view_layer.update()
        self.temp = self.enterContext(tempfile.TemporaryDirectory())
        self.root = Path(self.temp)
        self.enterContext(patch.object(bpy.utils, "extension_path_user", return_value=self.temp))
        self.body = (FIXTURES / "synthetic/static-triangle.glb").read_bytes()
        self.path = self.root / "saved.glb"
        self.path.write_bytes(self.body)
        receipt = self.transfers.DownloadedResult(
            self.path.name, len(self.body), hashlib.sha256(self.body).hexdigest()
        )
        asset = self.storage.ResultAsset(
            "mesh", self.path.name, "model/gltf-binary", len(self.body)
        )
        self.item = self.storage.StoredResult(asset, receipt)
        self.target = self.mesh.capture_target(self.scene, self.source)
        self.session = None

    def tearDown(self):
        if self.session is not None:
            self.session.shutdown()
        bpy.context.window.scene = self.previous
        self.model._remove_new_data(self.before)

    def unit(self):
        """The saved results as the session sees them: the first import unit, and every file."""
        formats = submodule("core.scene.model_formats")
        items = getattr(self, "items", None) or ((self.item, self.path),)
        plan = formats.classify_packages(formats.members_from_results(i for i, _ in items))
        files = {item.asset.asset_id: (item, path) for item, path in items}
        return plan.units[0], files

    def apply(self, **kwargs):
        """Prepare the snapshot as the session does before its claim, then apply it."""
        options = dict(policy="REMESH", result_to_source=Matrix.Identity(4), keep_original=True)
        options.update(kwargs)
        snapshot = self.module.prepare_saved_mesh(self.target, *self.unit(), **options)
        try:
            return self.module.apply_saved_mesh(self.target, snapshot, **options)
        finally:
            snapshot.cleanup()

    def morph_result(self):
        def change(mesh):
            primitive = mesh["primitives"][0]
            primitive["targets"] = [{"POSITION": primitive["attributes"]["POSITION"]}]
            mesh["weights"] = [0.0]
            mesh["extras"] = {"targetNames": ["Fixture morph"]}

        self.rewrite_mesh(change)

    def rewrite_mesh(self, change):
        """Save the result again with `change` applied to its first glTF mesh."""
        length = struct.unpack_from("<I", self.body, 12)[0]
        document = json.loads(self.body[20 : 20 + length])
        change(document["meshes"][0])
        value = json.dumps(document).encode()
        value += b" " * (-len(value) % 4)
        tail = self.body[20 + length :]
        self.body = (
            struct.pack("<4sIII4s", b"glTF", 2, 20 + len(value) + len(tail), len(value), b"JSON")
            + value
            + tail
        )
        self.path.write_bytes(self.body)
        self.item = self.storage.StoredResult(
            self.storage.ResultAsset("mesh", self.path.name, "model/gltf-binary", len(self.body)),
            self.transfers.DownloadedResult(
                self.path.name, len(self.body), hashlib.sha256(self.body).hexdigest()
            ),
        )

    def test_morph_rejection_restores_datablocks_and_allows_confirmed_local_retry(self):
        self.morph_result()
        record = self.ready_session()
        before = self.model._snapshot()
        importer = self.model._import
        imported_keys = []

        def observe(path):
            importer(path)
            imported_keys.append(len(set(bpy.data.shape_keys) - before["shape_keys"]))

        with patch.object(self.model, "_import", side_effect=observe):
            for _ in range(2):
                self.target = self.mesh.capture_target(self.scene, self.source)
                self.origin = self.session.capture(self.scene, self.source)
                with self.assertRaises(self.module.MeshResultApplicationError):
                    self.deliver(self.verify(record))
                record = self.store.get("edit")
                self.assertEqual(record.state, self.storage.JobState.APPLY_FAILED)
                self.assertEqual(self.model._snapshot(), before)
                self.mesh.validate_target(self.target)
        self.assertEqual(imported_keys, [1, 1])

    def test_successful_replacement_cleans_imported_helper_action_only(self):
        existing = bpy.data.actions.new("Keep existing action")
        existing.use_fake_user = True
        importer = self.model._import

        def add_action(path):
            importer(path)
            helper = next(obj for obj in bpy.context.scene.objects if obj.type == "EMPTY")
            helper.animation_data_create().action = bpy.data.actions.new("Imported helper action")
            group = bpy.data.node_groups.new("Unused imported group", "ShaderNodeTree")
            image = bpy.data.images.new("Unused imported image", width=1, height=1)
            image.pixels[:] = (1, 1, 1, 1)
            image.update()
            # Like an embedded texture: only packed or snapshot images are kept.
            image.pack()
            group.nodes.new("ShaderNodeTexImage").image = image

        with patch.object(self.model, "_import", side_effect=add_action):
            self.apply()
        self.assertEqual(set(bpy.data.actions) - self.before["actions"], {existing})
        self.assertNotIn("Unused imported group", bpy.data.node_groups)
        self.assertNotIn("Unused imported image", bpy.data.images)
        self.assertTrue(self.source.data.polygons)
        self.assertTrue(self.source.data.materials)

    def test_saved_glb_replaces_data_preserving_parent_transform_selection_and_original(self):
        parent = bpy.data.objects.new("Parent", None)
        self.scene.collection.objects.link(parent)
        parent.location = (7, 8, 9)
        self.source.parent = parent
        self.source.location = (3, 4, 5)
        self.source.scale = (2, 3, 4)
        bpy.context.view_layer.update()
        self.target = self.mesh.capture_target(self.scene, self.source)
        old_mesh, matrix = self.source.data, self.source.matrix_world.copy()
        result = self.apply(result_to_source=Matrix.Translation((0, 0, 4)))
        self.assertEqual(result.source, self.source)
        self.assertEqual(self.source.name, "Original source")
        self.assertEqual(self.source.parent, parent)
        self.assertEqual(self.source.matrix_world, matrix)
        self.assertEqual(result.original.data, old_mesh)
        self.assertEqual(result.original.matrix_world, matrix)
        self.assertNotEqual(self.source.data, old_mesh)
        self.assertEqual(min(v.co.x for v in self.source.data.vertices), 2)
        self.assertEqual(min(v.co.z for v in self.source.data.vertices), 4)
        self.assertEqual(self.source.data.materials[0].name, "Fixture material")
        images = set(bpy.data.images) - self.before["images"]
        self.assertTrue(images)
        self.assertTrue(all(image.packed_file and image.filepath == "" for image in images))
        self.assertEqual(set(self.scene.objects), {self.source, parent, result.original})
        self.assertEqual(bpy.context.view_layer.objects.active, self.source)
        self.assertEqual(set(bpy.context.selected_objects), {self.source})
        self.assertEqual(tuple(self.root.iterdir()), (self.path,))

    def test_without_keep_original_retains_shared_source_mesh(self):
        old_mesh = self.source.data
        alias = bpy.data.objects.new("Shared original", old_mesh)
        self.scene.collection.objects.link(alias)
        result = self.apply(keep_original=False)
        self.assertIsNone(result.original)
        self.assertEqual(alias.data, old_mesh)
        self.assertEqual(set(self.scene.objects), {self.source, alias})

    def test_saved_static_remesh_accepts_a_windowless_destination(self):
        old_mesh = self.source.data
        with bpy.context.temp_override(
            window=None, scene=self.scene, view_layer=self.scene.view_layers[0]
        ):
            result = self.apply()
            self.assertIsNone(bpy.context.window)
            self.assertEqual(result.source, self.source)
            self.assertNotEqual(self.source.data, old_mesh)
            self.assertEqual(result.original.data, old_mesh)
            self.assertEqual(bpy.context.view_layer.objects.active, self.source)
        self.assertEqual(set(self.scene.objects), {self.source, result.original})
        self.assertEqual(tuple(self.root.iterdir()), (self.path,))

    def test_changed_source_is_rejected_before_import(self):
        self.source.data.vertices[0].co.x = 1
        with patch.object(self.model, "_import") as importer:
            with self.assertRaises(self.mesh.MeshApplicationError):
                self.apply()
        importer.assert_not_called()

    def test_rename_transform_parent_and_membership_changes_invalidate_target(self):
        other = bpy.data.collections.new("Changed membership")
        self.scene.collection.children.link(other)
        parent = bpy.data.objects.new("Changed parent", None)
        self.scene.collection.objects.link(parent)
        changes = (
            lambda: setattr(self.source, "name", "Renamed source"),
            lambda: setattr(self.source, "location", (1, 0, 0)),
            lambda: setattr(self.source, "parent", parent),
            lambda: other.objects.link(self.source),
        )
        for change in changes:
            self.target = self.mesh.capture_target(self.scene, self.source)
            change()
            bpy.context.view_layer.update()
            with self.assertRaises(self.mesh.MeshApplicationError):
                self.mesh.validate_target(self.target)

    def test_deleted_target_does_not_bind_replacement_by_name(self):
        name, data = self.source.name, self.source.data
        bpy.data.objects.remove(self.source, do_unlink=True)
        replacement = bpy.data.objects.new(name, data)
        self.scene.collection.objects.link(replacement)
        with self.assertRaises(self.mesh.MeshApplicationError):
            self.apply()
        self.assertEqual(replacement.data, data)

    def test_invalid_mapping_is_rejected_before_import(self):
        with patch.object(self.model, "_import") as importer:
            with self.assertRaises(self.mesh.MeshApplicationError):
                self.apply(result_to_source=Matrix.Diagonal((-1, 1, 1, 1)))
        importer.assert_not_called()

    def test_worker_cannot_capture_or_apply(self):
        with ThreadPoolExecutor(max_workers=1) as pool:
            with self.assertRaises(self.mesh.MeshApplicationError):
                pool.submit(self.apply).result(5)
            with self.assertRaises(self.mesh.MeshApplicationError):
                pool.submit(self.mesh.capture_target, self.scene, self.source).result(5)

    def test_corrupt_saved_bytes_preserve_exact_scene(self):
        before = self.model._snapshot()
        self.path.write_bytes(self.body + b"changed")
        # The rehash runs in the preflight, before any claim or import.
        with self.assertRaises(self.model.ModelPreflightError):
            self.apply()
        self.assertEqual(self.model._snapshot(), before)
        self.mesh.validate_target(self.target)

    def test_multi_mesh_remesh_result_is_joined_only_under_a_fit(self):
        original = self.model._import
        before = self.model._snapshot()

        def add_mesh(path):
            original(path)
            obj = next(obj for obj in bpy.context.scene.objects if obj.type == "MESH")
            other = obj.copy()
            bpy.context.scene.collection.objects.link(other)
            other.location.z += 5

        # Scene coordinates verify nothing, so variants could be joined unnoticed.
        with patch.object(self.model, "_import", side_effect=add_mesh):
            with self.assertRaises(self.module.MeshResultApplicationError) as raised:
                self.apply()
        self.assertIn("only under Fit and verify", raised.exception.reason)
        self.assertEqual(self.model._snapshot(), before)
        self.mesh.validate_target(self.target)

    def test_multi_mesh_uv_and_retexture_results_are_rejected_without_mutation(self):
        self.matching_source()
        original = self.model._import

        def add_variant(path):
            original(path)
            obj = next(obj for obj in bpy.context.scene.objects if obj.type == "MESH")
            bpy.context.scene.collection.objects.link(obj.copy())

        mapping = Matrix.Translation((-2, 0, 0))
        for policy in ("UV", "RETEXTURE"):
            with self.subTest(policy=policy):
                before = self.model._snapshot()
                with patch.object(self.model, "_import", side_effect=add_variant):
                    with self.assertRaises(self.module.MeshResultApplicationError):
                        self.apply(policy=policy, result_to_source=mapping)
                self.assertEqual(self.model._snapshot(), before)
                self.mesh.validate_target(self.target)
        # The source matches the single-mesh result: only the variant was refused.
        self.assertEqual(self.apply(policy="UV", result_to_source=mapping).policy, "UV")

    def test_failed_cleanup_rolls_back_source_and_removes_created_data(self):
        before = self.model._snapshot()
        original = self.module._release_import

        def fail(*args):
            original(*args)
            raise RuntimeError("synthetic post-publication cleanup failure")

        with patch.object(self.module, "_release_import", side_effect=fail):
            with self.assertRaises(self.module.MeshResultApplicationError):
                self.apply()
        self.assertEqual(self.model._snapshot(), before)
        self.mesh.validate_target(self.target)

    def test_incomplete_rollback_preserves_uncertain_source_data(self):
        original = self.source.data
        with (
            patch.object(self.module, "_release_import", side_effect=RuntimeError("fixture")),
            patch.object(
                self.mesh.MeshApplication, "rollback", side_effect=RuntimeError("fixture")
            ),
        ):
            with self.assertRaisesRegex(RuntimeError, "uncertain") as raised:
                self.apply()
        self.assertNotIsInstance(raised.exception, self.module.MeshResultApplicationError)
        self.assertNotEqual(self.source.data, original)
        self.assertTrue(self.source.data.polygons)

    def test_uv_requires_exact_topology_and_preserves_original_on_mismatch(self):
        before = self.model._snapshot()
        with self.assertRaises(self.module.MeshResultApplicationError):
            self.apply(policy="UV")
        self.assertEqual(self.model._snapshot(), before)
        self.mesh.validate_target(self.target)

    def test_uv_copies_only_uvs_with_explicit_node_transform_correction(self):
        imported = self.model.apply_model(self.scene, self.item, self.path, cursor=(0, 0, 0))
        primary = next(obj for obj in imported.objects if obj.type == "MESH")
        self.source.data = primary.data.copy()
        material = bpy.data.materials.new("Keep source material")
        self.source.data.materials.clear()
        self.source.data.materials.append(material)
        expected = [tuple(loop.uv) for loop in primary.data.uv_layers.active.data]
        for loop in self.source.data.uv_layers.active.data:
            loop.uv = (0.25, 0.25)
        # The fixture node translates +2 on X; the explicit scene mapping undoes it.
        self.target = self.mesh.capture_target(self.scene, self.source)
        self.apply(policy="UV", result_to_source=Matrix.Translation((-2, 0, 0)))
        self.assertEqual(list(self.source.data.materials), [material])
        self.assertEqual(
            [tuple(loop.uv) for loop in self.source.data.uv_layers.active.data], expected
        )

    def test_saved_retexture_adopts_packed_materials_without_geometry_replacement(self):
        imported = self.model.apply_model(self.scene, self.item, self.path, cursor=(0, 0, 0))
        primary = next(obj for obj in imported.objects if obj.type == "MESH")
        self.source.data = primary.data.copy()
        material = bpy.data.materials.new("Keep original material")
        self.source.data.materials.clear()
        self.source.data.materials.append(material)
        attribute = self.source.data.attributes.new("User value", "FLOAT", "POINT")
        attribute.data[0].value = 0.25
        before = self.source.data
        geometry = [tuple(vertex.co) for vertex in before.vertices]
        self.target = self.mesh.capture_target(self.scene, self.source)
        result = self.apply(policy="RETEXTURE", result_to_source=Matrix.Translation((-2, 0, 0)))
        self.assertEqual(result.policy, "RETEXTURE")
        self.assertEqual([tuple(vertex.co) for vertex in self.source.data.vertices], geometry)
        self.assertEqual(self.source.data.attributes["User value"].data[0].value, 0.25)
        self.assertEqual(result.original.data, before)
        self.assertEqual(list(before.materials), [material])
        images = [
            node.image
            for node in self.source.data.materials[0].node_tree.nodes
            if node.type == "TEX_IMAGE"
        ]
        self.assertTrue(images)
        self.assertTrue(all(image.packed_file and image.filepath == "" for image in images))

    def test_plugin_import_with_glb_mesh_extras_takes_in_place_edits(self):
        # Providers name meshes in glTF extras, which Blender imports as custom properties.
        self.rewrite_mesh(lambda mesh: mesh.update(extras={"name": "provider mesh"}))
        imported = self.model.apply_model(self.scene, self.item, self.path, cursor=(0, 0, 0))
        source = next(obj for obj in imported.objects if obj.type == "MESH")
        self.assertEqual(source.data["name"], "provider mesh")
        self.source = source
        # The fixture node translates +2 on X; the explicit scene mapping undoes it.
        mapping = Matrix.Translation((-2, 0, 0))
        for policy in ("RETEXTURE", "REMESH"):
            with self.subTest(policy=policy):
                before = source.data
                self.target = self.mesh.capture_target(self.scene, source)
                result = self.apply(policy=policy, result_to_source=mapping)
                self.assertEqual(result.policy, policy)
                self.assertIsNot(source.data, before)
                self.assertEqual(result.original.data, before)
                self.assertEqual(dict(source.data.items()), {"name": "provider mesh"})
                self.assertEqual(source["scenario_asset"], "mesh")

    def test_retexture_topology_failure_preserves_source_and_saved_file(self):
        before = self.model._snapshot()
        with self.assertRaises(self.module.MeshResultApplicationError):
            self.apply(policy="RETEXTURE")
        self.assertEqual(self.model._snapshot(), before)
        self.mesh.validate_target(self.target)
        self.assertEqual(self.path.read_bytes(), self.body)

    def matching_source(self):
        """Give the source the saved result's exact indexed topology, then capture it."""
        imported = self.model.apply_model(self.scene, self.item, self.path, cursor=(0, 0, 0))
        primary = next(obj for obj in imported.objects if obj.type == "MESH")
        self.source.data = primary.data.copy()
        self.source.data.materials.clear()
        self.source.data.materials.append(bpy.data.materials.new("Matching source material"))
        self.target = self.mesh.capture_target(self.scene, self.source)

    def assert_topology_edit_preserves_transformed_source(self, policy):
        self.matching_source()
        parent = bpy.data.objects.new("Transformed parent", None)
        other = bpy.data.objects.new("Selected other", None)
        self.scene.collection.objects.link(parent)
        self.scene.collection.objects.link(other)
        extra = bpy.data.collections.new("Second membership")
        self.scene.collection.children.link(extra)
        extra.objects.link(self.source)
        parent.location = (7, 8, 9)
        parent.rotation_euler = (0.1, 0.2, 0.3)
        self.source.parent = parent
        self.source.location = (3, 4, 5)
        self.source.rotation_euler = (0.4, 0.5, 0.6)
        self.source.scale = (2, 3, 4)
        for obj in self.scene.objects:
            obj.select_set(obj == other)
        bpy.context.view_layer.objects.active = other
        bpy.context.view_layer.update()
        self.target = self.mesh.capture_target(self.scene, self.source)
        before = self.source.data
        geometry = [tuple(vertex.co) for vertex in before.vertices]
        world, local = self.source.matrix_world.copy(), self.source.matrix_local.copy()
        collections = set(self.source.users_collection)
        self.assertEqual(len(collections), 2)
        # The fixture node translates +2 on X; the explicit mapping undoes it.
        result = self.apply(policy=policy, result_to_source=Matrix.Translation((-2, 0, 0)))
        self.assertEqual(result.policy, policy)
        self.assertEqual(result.source, self.source)
        self.assertNotEqual(self.source.data, before)
        self.assertEqual([tuple(vertex.co) for vertex in self.source.data.vertices], geometry)
        for obj in (self.source, result.original):
            self.assertEqual(obj.parent, parent)
            self.assertEqual(obj.matrix_world, world)
            self.assertEqual(obj.matrix_local, local)
            self.assertEqual(set(obj.users_collection), collections)
        self.assertEqual(self.source.name, "Original source")
        self.assertEqual(result.original.data, before)
        self.assertEqual(bpy.context.view_layer.objects.active, other)
        self.assertEqual(set(bpy.context.selected_objects), {other})
        self.assertEqual(tuple(self.root.iterdir()), (self.path,))

    def test_saved_uv_preserves_transformed_parented_source_and_original(self):
        self.assert_topology_edit_preserves_transformed_source("UV")

    def test_saved_retexture_preserves_transformed_parented_source_and_original(self):
        self.assert_topology_edit_preserves_transformed_source("RETEXTURE")

    def use_parts(self, count=2):
        self.body = parts_glb(count)
        self.path.write_bytes(self.body)
        self.item = self.storage.StoredResult(
            self.storage.ResultAsset("mesh", self.path.name, "model/gltf-binary", len(self.body)),
            self.transfers.DownloadedResult(
                self.path.name, len(self.body), hashlib.sha256(self.body).hexdigest()
            ),
        )

    def test_parts_keep_source_as_parent_preserving_context_and_nested_placement(self):
        self.use_parts()
        parent = bpy.data.objects.new("Existing parent", None)
        child = bpy.data.objects.new("Existing child", None)
        self.scene.collection.objects.link(parent)
        self.scene.collection.objects.link(child)
        parent.location = (7, 8, 9)
        self.source.parent = parent
        self.source.location = (3, 4, 5)
        self.source.scale = (2, 3, 4)
        child.parent = self.source
        child.location = (2, 1, 0)
        bpy.context.view_layer.update()
        self.target = self.mesh.capture_target(self.scene, self.source)
        before = self.source.data
        matrix, child_matrix = self.source.matrix_world.copy(), child.matrix_world.copy()
        collections = tuple(self.source.users_collection)
        result = self.apply(policy="PARTS", result_to_source=Matrix.Translation((0, 0, 4)))
        self.assertEqual(result.source, self.source)
        self.assertEqual(self.source.parent, parent)
        self.assertEqual(self.source.name, self.target.name)
        self.assertEqual(self.source.matrix_world, matrix)
        self.assertEqual(child.matrix_world, child_matrix)
        self.assertEqual(tuple(self.source.users_collection), collections)
        self.assertEqual(len(self.source.data.vertices), 0)
        self.assertEqual(result.original.data, before)
        self.assertEqual(result.original.matrix_world, matrix)
        self.assertEqual(len(result.parts), 2)
        self.assertEqual(set(self.source.children), {*result.parts, child})
        for index, part in enumerate(result.parts):
            self.assertIn(f"Panel {index + 1}", part.name)
            self.assertEqual(tuple(part.users_collection), collections)
            self.assertEqual(part.matrix_world, matrix)
            self.assertEqual(min(v.co.x for v in part.data.vertices), 2 + 3 * index)
            self.assertEqual(min(v.co.z for v in part.data.vertices), 4)
            self.assertTrue(part.data.uv_layers)
            self.assertTrue(part.data.materials)
        self.assertEqual(set(bpy.context.selected_objects), {self.source})
        self.assertEqual(bpy.context.view_layer.objects.active, self.source)
        images = set(bpy.data.images) - self.before["images"]
        self.assertTrue(images)
        self.assertTrue(all(image.packed_file and image.filepath == "" for image in images))
        self.assertEqual(tuple(self.root.iterdir()), (self.path,))

    def test_parts_anchor_cannot_accumulate_another_group_as_a_source(self):
        self.use_parts()
        result = self.apply(policy="PARTS")
        self.target = self.mesh.capture_target(self.scene, self.source)
        before = self.model._snapshot()
        with self.assertRaisesRegex(self.module.MeshResultApplicationError, "surface geometry"):
            self.apply(policy="PARTS")
        self.assertEqual(self.model._snapshot(), before)
        self.assertEqual(set(self.source.children), set(result.parts))

    def test_parts_without_original_do_not_change_a_shared_source_mesh(self):
        self.use_parts()
        before = self.source.data
        alias = bpy.data.objects.new("Shared source", before)
        self.scene.collection.objects.link(alias)
        result = self.apply(policy="PARTS", keep_original=False)
        self.assertIsNone(result.original)
        self.assertEqual(alias.data, before)
        self.assertEqual(len(before.vertices), 3)
        self.assertEqual(len(self.source.data.vertices), 0)

    def test_parts_reject_single_mesh_and_excessive_part_count_without_mutation(self):
        for count in (1, 129):
            with self.subTest(count=count):
                self.use_parts(count)
                before = self.model._snapshot()
                with self.assertRaises(self.module.MeshResultApplicationError):
                    self.apply(policy="PARTS")
                self.assertEqual(self.model._snapshot(), before)
                self.mesh.validate_target(self.target)

    def test_parts_enforce_aggregate_geometry_bound_before_replacement(self):
        self.use_parts()
        before = self.model._snapshot()
        # Source is below the limit, but two independently safe parts exceed it.
        source_size = 3 + 3 + 3 + 1 + sum(len(a.data) for a in self.source.data.attributes)
        with patch.object(self.mesh, "MAX_COMPONENTS", source_size + 1):
            with self.assertRaises(self.module.MeshResultApplicationError):
                self.apply(policy="PARTS")
        self.assertEqual(self.model._snapshot(), before)
        self.mesh.validate_target(self.target)

    def test_parts_publication_failure_restores_source_and_removes_new_parts(self):
        self.use_parts()
        before = self.model._snapshot()
        publish = self.module._publish_parts

        def fail(*args):
            publish(*args)
            raise RuntimeError("fixture parts publication failure")

        with patch.object(self.module, "_publish_parts", side_effect=fail):
            with self.assertRaises(self.module.MeshResultApplicationError):
                self.apply(policy="PARTS")
        self.assertEqual(self.model._snapshot(), before)
        self.mesh.validate_target(self.target)
        self.assertEqual(self.path.read_bytes(), self.body)

    def test_parts_cleanup_failure_restores_source_after_imported_objects_are_removed(self):
        self.use_parts()
        before = self.model._snapshot()
        release = self.module._release_import

        def fail(*args):
            release(*args)
            raise RuntimeError("fixture parts cleanup failure")

        with patch.object(self.module, "_release_import", side_effect=fail):
            with self.assertRaises(self.module.MeshResultApplicationError):
                self.apply(policy="PARTS")
        self.assertEqual(self.model._snapshot(), before)
        self.mesh.validate_target(self.target)

    def test_parts_uncertain_rollback_retains_possible_applied_group(self):
        self.use_parts()
        with (
            patch.object(self.module, "_release_import", side_effect=RuntimeError("fixture")),
            patch.object(
                self.mesh.MeshApplication, "rollback", side_effect=RuntimeError("fixture")
            ),
        ):
            with self.assertRaisesRegex(RuntimeError, "uncertain") as raised:
                self.apply(policy="PARTS")
        self.assertNotIsInstance(raised.exception, self.module.MeshResultApplicationError)
        self.assertEqual(len(self.source.data.vertices), 0)
        self.assertEqual(len(self.source.children), 2)
        self.assertTrue(all(child.data.polygons for child in self.source.children))

    def ready_session(self):
        import httpx

        api = submodule("core.api.sdk_adapter")
        self.session_module = submodule("blender.job_session")
        scope = self.storage.JobScope("https://fixture.invalid/v1", "saved-mesh")
        self.store = self.storage.JobStore(self.root / "jobs.sqlite3", scope)

        def reject_network(_):
            raise AssertionError("Local mesh application must never call Scenario")

        adapter = api.SDKAdapter(
            api.Credentials("fixture-key", "fixture-secret"),
            account_id=scope.account_id,
            base_url=scope.service,
            online=lambda: True,
            transport=httpx.MockTransport(reject_network),
        )
        self.addCleanup(adapter.close)
        downloader = self.transfers.ResultDownloader(
            self.transfers.StoragePolicy(frozenset({"fixture.invalid"})),
            online_access=lambda: False,
        )
        self.session = self.session_module.JobSession(
            adapter, self.store, result_root=self.root, result_downloader=downloader
        )
        self.origin = self.session.capture(self.scene, self.source)
        record = self.store.create(
            self.storage.JobIntent(
                "edit", scope, self.origin, "model", "fixture-model", "a" * 64, "b" * 64, "1.0"
            )
        )
        for state in ("submitting", "remote", "succeeded"):
            record = self.store.transition(
                "edit",
                expected_revision=record.revision,
                state=self.storage.JobState(state),
                remote_job_id="fixture-remote" if state == "remote" else None,
            )
        # A package's saved files, else the single fixture GLB.
        items = getattr(self, "items", None) or ((self.item, None),)
        record = self.store.set_results(
            "edit", tuple(item.asset for item, _ in items), expected_revision=record.revision
        )
        record = self.store.transition(
            "edit", expected_revision=record.revision, state=self.storage.JobState.DOWNLOADING
        )
        directory = self.session._coordinator._results._directory(record)
        for item, path in items:
            body = self.body if path is None else path.read_bytes()
            (directory / item.receipt.name).write_bytes(body)
            record = self.store.record_download(
                "edit", item.asset.asset_id, item.receipt, expected_revision=record.revision
            )
        return self.store.transition(
            "edit", expected_revision=record.revision, state=self.storage.JobState.READY
        )

    def verify(self, record):
        self.session.verify_results("edit", expected_revision=record.revision).result(5)
        completion = self.session.drain()[0]
        self.assertIsNone(completion.error)
        return completion

    def deliver(self, completion, **kwargs):
        options = dict(
            destination=self.origin,
            asset_id="mesh",
            target=self.target,
            policy="REMESH",
            result_to_source=Matrix.Identity(4),
            keep_original=True,
        )
        options.update(kwargs)
        return self.session.apply_recovered_mesh(completion, **options)

    def test_session_records_success_and_consumes_owned_verification(self):
        record = self.ready_session()
        completion = self.verify(record)
        result = self.deliver(completion)
        self.assertEqual(result.record.state, self.storage.JobState.APPLIED)
        self.assertEqual(result.record.application_origin, self.origin)
        self.assertEqual(result.application.source, self.source)
        with self.assertRaises(self.session_module.OriginUnavailable):
            self.deliver(completion)

    def test_session_rejects_changed_target_before_claim(self):
        record = self.ready_session()
        completion = self.verify(record)
        self.source.data.vertices[0].co.x = 5
        with self.assertRaises(self.mesh.MeshApplicationError):
            self.deliver(completion)
        self.assertEqual(self.store.get("edit"), record)

    def test_session_known_failure_allows_only_local_retry(self):
        record = self.ready_session()
        with self.assertRaises(self.module.MeshResultApplicationError):
            self.deliver(self.verify(record), policy="UV")
        self.assertEqual(self.store.get("edit").state, self.storage.JobState.APPLY_FAILED)
        self.mesh.validate_target(self.target)

    def test_session_uncertainty_blocks_another_claim(self):
        record = self.ready_session()
        with patch.object(
            self.session_module, "apply_saved_mesh", side_effect=RuntimeError("fixture")
        ):
            with self.assertRaises(self.session_module.ModelResultUncertain):
                self.deliver(self.verify(record))
        self.assertEqual(self.store.get("edit").state, self.storage.JobState.APPLYING)

    def test_session_receipt_retry_never_replaces_mesh_again(self):
        record = self.ready_session()
        original = self.store.transition

        def fail_receipt(*args, **kwargs):
            if kwargs.get("state") == self.storage.JobState.APPLIED:
                raise OSError("fixture receipt error")
            return original(*args, **kwargs)

        with patch.object(self.store, "transition", side_effect=fail_receipt):
            with self.assertRaises(self.session_module.ModelResultUncertain) as caught:
                self.deliver(self.verify(record))
        mesh = self.source.data
        with patch.object(
            self.session_module, "apply_saved_mesh", side_effect=AssertionError("replayed")
        ):
            result = self.session.retry_model_receipt(caught.exception)
        self.assertEqual(result.record.state, self.storage.JobState.APPLIED)
        self.assertEqual(self.source.data, mesh)

    def test_completed_mesh_reuse_records_new_target_without_reopening_generation(self):
        record = self.ready_session()
        first = self.deliver(self.verify(record))
        first_mesh = self.source.data
        second = bpy.data.objects.new("Another explicit source", first_mesh.copy())
        self.scene.collection.objects.link(second)
        self.target = self.mesh.capture_target(self.scene, second)
        self.origin = self.session.capture(self.scene, second)
        result = self.deliver(self.verify(first.record))
        self.assertEqual(result.record.state, self.storage.JobState.APPLIED)
        self.assertEqual(result.record.intent, first.record.intent)
        self.assertEqual(result.record.application_origin, first.record.application_origin)
        self.assertEqual(self.source.data, first_mesh)
        local = result.record.local_applications[0]
        self.assertEqual(local.destination, self.origin)
        self.assertEqual(local.asset_ids, ("mesh",))
        self.assertEqual(local.state.value, "applied")

    def test_mesh_target_in_multiple_scenes_is_rejected(self):
        other = bpy.data.scenes.new("Other scene")
        other.collection.objects.link(self.source)
        with self.assertRaises(self.mesh.MeshApplicationError):
            self.mesh.capture_target(self.scene, self.source)

    def test_session_target_cannot_override_captured_job_destination(self):
        record = self.ready_session()
        other = bpy.data.objects.new("Wrong target", self.source.data.copy())
        self.scene.collection.objects.link(other)
        wrong = self.mesh.capture_target(self.scene, other)
        with self.assertRaises(self.session_module.OriginUnavailable):
            self.deliver(self.verify(record), target=wrong)
        self.assertEqual(self.store.get("edit"), record)

    def test_parent_transform_change_is_rejected_without_caller_depsgraph_update(self):
        parent = bpy.data.objects.new("Moving parent", None)
        self.scene.collection.objects.link(parent)
        self.source.parent = parent
        self.target = self.mesh.capture_target(self.scene, self.source)
        parent.location.x = 8
        with patch.object(self.model, "_import") as importer:
            with self.assertRaises(self.mesh.MeshApplicationError):
                self.apply()
        importer.assert_not_called()

    def test_animated_glb_still_cannot_replace_static_source(self):
        from helpers import animated_glb

        data = animated_glb()
        self.path.write_bytes(data)
        self.item = self.storage.StoredResult(
            self.storage.ResultAsset("model", self.path.name, "model/gltf-binary", len(data)),
            self.transfers.DownloadedResult(
                self.path.name, len(data), hashlib.sha256(data).hexdigest()
            ),
        )
        before = self.module.model_application._snapshot()
        # Static policies refuse skins and animations in the preflight.
        with self.assertRaises(self.model.ModelPreflightError):
            self.apply()
        self.assertEqual(self.module.model_application._snapshot(), before)
        self.assertEqual(tuple(self.root.iterdir()), (self.path,))


class RigResultTests(unittest.TestCase):
    tearDown = MeshResultTests.tearDown
    apply = MeshResultTests.apply
    unit = MeshResultTests.unit

    def setUp(self):
        MeshResultTests.setUp(self)
        self.body = animated_glb(morph=False)
        self.path.write_bytes(self.body)
        self.item = self.storage.StoredResult(
            self.storage.ResultAsset("rig", self.path.name, "model/gltf-binary", len(self.body)),
            self.transfers.DownloadedResult(
                self.path.name, len(self.body), hashlib.sha256(self.body).hexdigest()
            ),
        )
        # The native importer converts glTF Y-up to Blender Z-up.
        for vertex, position in zip(
            self.source.data.vertices, [(0, 0, 0), (1, 0, 0), (0, 0, 1)], strict=True
        ):
            vertex.co = position
        self.source.data.update()
        self.target = self.mesh.capture_target(self.scene, self.source)

    def test_rig_attachment_preserves_source_and_deforms_at_destination_fps(self):
        before = self.source.data
        result = self.apply(policy="RIG")
        self.assertEqual(result.source, self.source)
        self.assertEqual(result.original.data, before)
        self.assertEqual(len(result.rig.data.bones), 2)
        self.assertEqual(self.source.modifiers[0].object, result.rig)
        self.assertEqual(self.source.vertex_groups[0].name, "RootJoint")
        self.assertEqual(self.source.data.vertices[0].groups[0].weight, 1)
        self.assertEqual(bpy.context.view_layer.objects.active, self.source)
        self.scene.frame_set(0)
        start = (
            self.source.evaluated_get(bpy.context.evaluated_depsgraph_get())
            .data.vertices[0]
            .co.copy()
        )
        self.scene.frame_set(self.scene.render.fps)
        end = (
            self.source.evaluated_get(bpy.context.evaluated_depsgraph_get())
            .data.vertices[0]
            .co.copy()
        )
        self.assertAlmostEqual(end.x - start.x, 2, places=4)

    def test_importer_creates_no_bone_shape_helpers(self):
        before = self.model._snapshot(self.model._PACKAGE_TRACKED)
        snapshot = self.model.prepare_snapshot(*self.unit())
        self.addCleanup(snapshot.cleanup)
        self.model.use_snapshot(snapshot)
        with self.model.staged_snapshot(snapshot, before) as (staging, objects):
            rigs = [obj for obj in objects if obj.type == "ARMATURE"]
            self.assertEqual(len(rigs), 1)
            self.assertEqual(len(rigs[0].pose.bones), 2)
            self.assertTrue(all(bone.custom_shape is None for bone in rigs[0].pose.bones))
            self.assertEqual([obj.type for obj in objects].count("MESH"), 1)
            self.assertEqual(set(bpy.data.collections), before["collections"])
            self.assertIn(staging, tuple(bpy.data.scenes))

    def test_bone_shape_helper_is_not_a_result_and_is_removed(self):
        # Blender's importer draws bones with a shared helper mesh unless told not to.
        importer = bpy.ops.import_scene.gltf
        shapes = []

        def with_bone_shapes(path):
            self.assertEqual(
                importer(
                    filepath=str(path),
                    import_pack_images=True,
                    import_select_created_objects=False,
                    import_scene_extras=False,
                    import_scene_as_collection=False,
                    bone_heuristic="BLENDER",
                    disable_bone_shape=False,
                ),
                {"FINISHED"},
            )
            rig = next(obj for obj in bpy.context.scene.objects if obj.type == "ARMATURE")
            shapes.extend({bone.custom_shape for bone in rig.pose.bones} - {None})

        objects, meshes = set(bpy.data.objects), set(bpy.data.meshes)
        collections = set(bpy.data.collections)
        with patch.object(self.model, "_import", side_effect=with_bone_shapes):
            result = self.apply(policy="RIG")
        self.assertEqual(len(shapes), 1)
        self.assertEqual(self.source.modifiers[0].object, result.rig)
        self.assertTrue(all(bone.custom_shape is None for bone in result.rig.pose.bones))
        new = set(bpy.data.objects) - objects
        self.assertEqual({obj for obj in new if obj.type == "MESH"}, {result.original})
        self.assertEqual(set(bpy.data.meshes) - meshes, {self.source.data})
        self.assertEqual(set(bpy.data.collections), collections)
        self.assertEqual(bpy.context.window.scene, self.scene)

    def test_unskinned_mesh_beside_a_skin_is_refused_not_discarded(self):
        # It may be an accessory the user wants: never drop it silently.
        importer = self.model._import

        def with_unskinned_mesh(path):
            importer(path)
            data = bpy.data.meshes.new("Accessory")
            data.from_pydata([(0, 0, 0), (1, 0, 0), (0, 1, 0)], [], [(0, 1, 2)])
            bpy.context.scene.collection.objects.link(bpy.data.objects.new("Accessory", data))

        before = self.model._snapshot()
        with (
            patch.object(self.model, "_import", side_effect=with_unskinned_mesh),
            self.assertRaises(self.module.MeshResultApplicationError),
        ):
            self.apply(policy="RIG")
        self.assertEqual(self.model._snapshot(), before)
        self.assertFalse(self.source.modifiers)
        self.mesh.validate_target(self.target)

    def test_rig_that_drives_no_mesh_fails_without_choosing_a_helper(self):
        # A clips-only result: its mesh is not skinned, so nothing is guessed.
        importer = self.model._import

        def without_skin(path):
            importer(path)
            body = next(obj for obj in bpy.context.scene.objects if obj.type == "MESH")
            body.modifiers.clear()

        before = self.model._snapshot()
        with (
            patch.object(self.model, "_import", side_effect=without_skin),
            self.assertRaises(self.module.MeshResultApplicationError),
        ):
            self.apply(policy="RIG")
        self.assertEqual(self.model._snapshot(), before)
        self.assertFalse(self.source.modifiers)
        self.mesh.validate_target(self.target)

    def test_transformed_parent_and_selection_are_preserved(self):
        parent = bpy.data.objects.new("Original parent", None)
        self.scene.collection.objects.link(parent)
        parent.location = (4, 5, 6)
        self.source.parent = parent
        self.source.location = (2, 3, 4)
        self.source.rotation_euler = (0.2, 0.3, 0.4)
        self.source.scale = (2, 3, 4)
        other = bpy.data.objects.new("Selected other", None)
        self.scene.collection.objects.link(other)
        self.source.select_set(False)
        other.select_set(True)
        bpy.context.view_layer.objects.active = other
        bpy.context.view_layer.update()
        self.target = self.mesh.capture_target(self.scene, self.source)
        world, local = self.source.matrix_world.copy(), self.source.matrix_local.copy()
        collections = tuple(self.source.users_collection)
        result = self.apply(policy="RIG")
        self.assertEqual(self.source.parent, parent)
        self.assertEqual(self.source.matrix_world, world)
        self.assertEqual(self.source.matrix_local, local)
        self.assertEqual(tuple(self.source.users_collection), collections)
        self.assertEqual(bpy.context.view_layer.objects.active, other)
        self.assertEqual(set(bpy.context.selected_objects), {other})
        self.assertEqual(result.rig.parent.parent, parent)
        self.scene.frame_set(0)
        start = (
            self.source.evaluated_get(bpy.context.evaluated_depsgraph_get())
            .data.vertices[0]
            .co.copy()
        )
        self.scene.frame_set(self.scene.render.fps)
        end = (
            self.source.evaluated_get(bpy.context.evaluated_depsgraph_get())
            .data.vertices[0]
            .co.copy()
        )
        self.assertAlmostEqual(end.x - start.x, 2, places=4)

    def test_source_material_uv_and_attributes_survive(self):
        material = bpy.data.materials.new("Source material")
        self.source.data.materials.append(material)
        uv = self.source.data.uv_layers.new(name="Keep UV")
        uv.data[0].uv = (0.25, 0.75)
        attr = self.source.data.attributes.new(name="Keep attribute", type="FLOAT", domain="POINT")
        attr.data[0].value = 42
        self.target = self.mesh.capture_target(self.scene, self.source)
        self.apply(policy="RIG", keep_original=False)
        self.assertEqual(tuple(self.source.data.materials), (material,))
        self.assertEqual(tuple(self.source.data.uv_layers["Keep UV"].data[0].uv), (0.25, 0.75))
        self.assertEqual(self.source.data.attributes["Keep attribute"].data[0].value, 42)

    def test_mismatched_geometry_or_stale_source_fails_without_mutation(self):
        for stale in (False, True):
            with self.subTest(stale=stale):
                if stale:
                    self.source.location.x += 1
                before = self.model._snapshot()
                with self.assertRaises(
                    (self.module.MeshResultApplicationError, self.mesh.MeshApplicationError)
                ):
                    self.apply(policy="RIG", result_to_source=Matrix.Translation((1, 0, 0)))
                self.assertEqual(self.model._snapshot(), before)
                self.assertFalse(self.source.modifiers)
                self.assertFalse(self.source.vertex_groups)
                self.assertTrue(self.path.exists())

    def test_morph_result_is_explicitly_rejected(self):
        body = animated_glb()
        self.path.write_bytes(body)
        self.item = self.storage.StoredResult(
            self.storage.ResultAsset("rig", self.path.name, "model/gltf-binary", len(body)),
            self.transfers.DownloadedResult(
                self.path.name, len(body), hashlib.sha256(body).hexdigest()
            ),
        )
        before = self.model._snapshot()
        with self.assertRaises(self.module.MeshResultApplicationError):
            self.apply(policy="RIG")
        self.assertEqual(self.model._snapshot(), before)
        self.mesh.validate_target(self.target)

    def test_cleanup_failure_rolls_back_source_and_all_new_rig_data(self):
        before = self.model._snapshot()
        with (
            patch.object(
                self.module,
                "_release_import",
                side_effect=RuntimeError("synthetic cleanup failure"),
            ),
            self.assertRaises(self.module.MeshResultApplicationError),
        ):
            self.apply(policy="RIG")
        self.assertEqual(self.model._snapshot(), before)
        self.mesh.validate_target(self.target)
        self.assertTrue(self.path.exists())

    def test_invalid_weights_constraints_and_extra_modifiers_are_rejected(self):
        for kind in ("weights", "constraint", "modifier"):
            with self.subTest(kind=kind):
                before = self.model._snapshot()
                original = self.model._import

                def alter(path, original=original, kind=kind):
                    original(path)
                    primary = next(obj for obj in bpy.context.scene.objects if obj.type == "MESH")
                    rig = next(obj for obj in bpy.context.scene.objects if obj.type == "ARMATURE")
                    if kind == "weights":
                        primary.vertex_groups[0].add([0], 0.5, "REPLACE")
                    elif kind == "constraint":
                        rig.pose.bones[0].constraints.new("LIMIT_LOCATION")
                    else:
                        primary.modifiers.new("Unsupported modifier", "DECIMATE")

                with (
                    patch.object(self.model, "_import", side_effect=alter),
                    self.assertRaises(self.module.MeshResultApplicationError),
                ):
                    self.apply(policy="RIG")
                self.assertEqual(self.model._snapshot(), before)
                self.mesh.validate_target(self.target)


def _skin(obj, mesh):
    """Exact source skin: modifier settings, group names and per-vertex weights."""
    return (
        tuple(mesh.modifier_settings(modifier) for modifier in obj.modifiers),
        tuple((group.name, group.lock_weight) for group in obj.vertex_groups),
        tuple(tuple((g.group, g.weight) for g in vertex.groups) for vertex in obj.data.vertices),
    )


def _rig_state(rig):
    return (
        rig.name,
        rig.data,
        tuple(tuple(row) for row in rig.matrix_world),
        tuple((bone.name, tuple(map(tuple, bone.matrix_local))) for bone in rig.data.bones),
        tuple(tuple(map(tuple, bone.matrix_basis)) for bone in rig.pose.bones),
        rig.parent,
        tuple(rig.modifiers),
        tuple(rig.constraints),
    )


class RiggedSourceTests(unittest.TestCase):
    tearDown = MeshResultTests.tearDown
    apply = MeshResultTests.apply
    unit = MeshResultTests.unit
    ready_session = MeshResultTests.ready_session
    verify = MeshResultTests.verify
    deliver = MeshResultTests.deliver

    def setUp(self):
        from helpers import skin_to_new_rig

        RigResultTests.setUp(self)
        self.item = self.storage.StoredResult(
            self.storage.ResultAsset("mesh", self.path.name, "model/gltf-binary", len(self.body)),
            self.item.receipt,
        )
        self.rig_module = submodule("blender.rig_application")
        self.old_rig = skin_to_new_rig(self.scene, self.source)
        self.old_rig.location = (1, 2, 3)
        self.old_rig.rotation_euler = (0, 0, 0.5)
        self.source.location = (0.5, 0, 0)
        material = bpy.data.materials.new("Rigged source material")
        self.source.data.materials.append(material)
        bpy.context.view_layer.update()
        self.old_mesh = self.source.data
        self.old_skin = _skin(self.source, self.mesh)
        self.old_rig_state = _rig_state(self.old_rig)
        self.target = self.mesh.capture_target(self.scene, self.source)

    def evaluated(self, obj):
        depsgraph = bpy.context.evaluated_depsgraph_get()
        return [vertex.co.copy() for vertex in obj.evaluated_get(depsgraph).data.vertices]

    def assert_old_skin(self):
        self.assertIs(self.source.data, self.old_mesh)
        self.assertEqual(_skin(self.source, self.mesh), self.old_skin)
        self.assertEqual(_rig_state(self.old_rig), self.old_rig_state)
        self.mesh.validate_target(self.target)

    def test_capture_records_the_source_skin_for_rig(self):
        skin = self.target.skin
        self.assertIsNotNone(skin)
        self.assertIs(skin.rig, self.old_rig)
        self.assertEqual(skin.groups, (("Old bone", False),))
        self.assertEqual(self.target.context[1], self.old_rig)

    def test_rig_replaces_skin_preserving_context_and_old_rig(self):
        world, local = self.source.matrix_world.copy(), self.source.matrix_local.copy()
        collections = tuple(self.source.users_collection)
        materials = tuple(self.source.data.materials)
        name = self.source.name
        result = self.apply(policy="RIG")
        self.assertIs(result.source, self.source)
        self.assertEqual(self.source.name, name)
        self.assertEqual(self.source.matrix_world, world)
        self.assertEqual(self.source.matrix_local, local)
        self.assertEqual((self.source.parent, self.source.parent_type), (self.old_rig, "OBJECT"))
        self.assertEqual(tuple(self.source.users_collection), collections)
        self.assertEqual(tuple(self.source.data.materials), materials)
        self.assertEqual(len(self.source.modifiers), 1)
        modifier = self.source.modifiers[0]
        self.assertEqual((modifier.name, modifier.object), ("Blender Master Rig", result.rig))
        self.assertNotIn("Old bone", self.source.vertex_groups)
        self.assertTrue(
            all(group.name in result.rig.data.bones for group in self.source.vertex_groups)
        )
        self.assertEqual(result.rig.parent.parent, self.old_rig)
        self.assertEqual(_rig_state(self.old_rig), self.old_rig_state)
        # The returned rig deforms the source, as for an unrigged source.
        self.scene.frame_set(0)
        start = self.evaluated(self.source)[0]
        self.scene.frame_set(self.scene.render.fps)
        self.assertAlmostEqual((self.evaluated(self.source)[0] - start).length, 2, places=4)
        # Keep original still deforms with the old rig; the source no longer does.
        original = result.original
        self.assertIs(original.data, self.old_mesh)
        self.assertEqual(_skin(original, self.mesh), self.old_skin)
        self.assertEqual((original.parent, original.matrix_local), (self.old_rig, local))
        source_before, original_before = self.evaluated(self.source), self.evaluated(original)
        self.old_rig.pose.bones["Old bone"].location = (0, 0, 1)
        bpy.context.view_layer.update()
        self.assertEqual(self.evaluated(self.source), source_before)
        self.assertNotEqual(self.evaluated(original), original_before)

    def test_skin_can_be_replaced_again(self):
        old_name = self.old_mesh.name
        first = self.apply(policy="RIG", keep_original=False)
        self.assertIsNone(first.original)
        self.assertNotIn("Scenario rollback", bpy.data.objects)
        self.assertNotIn(old_name, bpy.data.meshes)
        self.target = self.mesh.capture_target(self.scene, self.source)
        self.assertIs(self.target.skin.rig, first.rig)
        second = self.apply(policy="RIG")
        self.assertEqual(
            (self.source.modifiers[0].name, self.source.modifiers[0].object),
            ("Blender Master Rig", second.rig),
        )
        self.assertEqual(second.original.modifiers[0].object, first.rig)

    def late_failures(self):
        """Failures after the skin swap: in apply_skin, or in rollback after it."""
        return {
            "cleanup": (self.module, "_release_import"),
            "receipt": (self.rig_module, "RigApplication"),
        }

    def test_failures_after_replacement_restore_the_old_skin_exactly(self):
        for keep_original in (False, True):
            for kind, (owner, name) in self.late_failures().items():
                with self.subTest(keep_original=keep_original, failure=kind):
                    before = self.model._snapshot()
                    with (
                        patch.object(owner, name, side_effect=RuntimeError("synthetic")),
                        self.assertRaises(self.module.MeshResultApplicationError),
                    ):
                        self.apply(policy="RIG", keep_original=keep_original)
                    self.assertEqual(self.model._snapshot(), before)
                    self.assert_old_skin()
                    self.assertTrue(self.path.exists())

    def test_inactive_old_skin_is_restored_after_a_late_failure(self):
        # Blender activates a recreated modifier; capture ignores interface state.
        for kind, (owner, name) in self.late_failures().items():
            with self.subTest(failure=kind):
                self.source.modifiers.active = None
                self.assertFalse(self.source.modifiers[0].is_active)
                self.target = self.mesh.capture_target(self.scene, self.source)
                before = self.model._snapshot()
                with (
                    patch.object(owner, name, side_effect=RuntimeError("synthetic")),
                    self.assertRaises(self.module.MeshResultApplicationError),
                ):
                    self.apply(policy="RIG")
                self.assertEqual(self.model._snapshot(), before)
                self.assertIs(self.source.data, self.old_mesh)
                self.assertEqual(_skin(self.source, self.mesh)[1:], self.old_skin[1:])
                self.mesh.validate_target(self.target)

    def test_skin_restore_error_still_restores_the_source_mesh(self):
        restore = self.rig_module._restore_skin

        def fail_after_restore(*args):
            restore(*args)
            raise self.mesh.MeshApplicationError("synthetic restore")

        for kind, (owner, name) in self.late_failures().items():
            with self.subTest(failure=kind):
                try:
                    with (
                        patch.object(owner, name, side_effect=RuntimeError("synthetic")),
                        patch.object(
                            self.rig_module, "_restore_skin", side_effect=fail_after_restore
                        ),
                        # Uncertain after a cleanup failure; a clean failure otherwise.
                        self.assertRaises(RuntimeError),
                    ):
                        self.apply(policy="RIG")
                    self.assert_old_skin()
                finally:
                    self.tearDown()
                    self.setUp()

    def test_uncertain_rollback_retains_possible_applied_skin(self):
        with (
            patch.object(self.module, "_release_import", side_effect=RuntimeError("cleanup")),
            patch.object(
                self.rig_module.RigApplication, "rollback", side_effect=RuntimeError("rollback")
            ),
            self.assertRaises(RuntimeError) as raised,
        ):
            self.apply(policy="RIG")
        self.assertNotIsInstance(raised.exception, self.module.MeshResultApplicationError)
        self.assertEqual(self.source.modifiers[0].name, "Blender Master Rig")
        self.assertEqual(_rig_state(self.old_rig), self.old_rig_state)

    def test_changed_skin_or_rig_makes_the_target_stale_before_import(self):
        def edit_rest():
            view_layer = bpy.context.view_layer
            view_layer.objects.active = self.old_rig
            bpy.ops.object.mode_set(mode="EDIT")
            try:
                self.old_rig.data.edit_bones["Old bone"].tail.z += 1
            finally:
                bpy.ops.object.mode_set(mode="OBJECT")
            view_layer.objects.active = self.source

        changes = {
            "weights": lambda: self.source.vertex_groups[0].add([0], 0.5, "REPLACE"),
            "group": lambda: setattr(self.source.vertex_groups[0], "name", "Renamed"),
            "modifier": lambda: setattr(
                self.source.modifiers[0], "use_deform_preserve_volume", False
            ),
            "rest": edit_rest,
            "rig transform": lambda: setattr(self.old_rig, "location", (4, 5, 6)),
            "rig name": lambda: setattr(self.old_rig, "name", "Renamed rig"),
        }
        for kind, change in changes.items():
            with self.subTest(kind=kind):
                try:
                    change()
                    bpy.context.view_layer.update()
                    with self.assertRaises(self.mesh.MeshApplicationError):
                        self.mesh.validate_target(self.target)
                    before = self.model._snapshot()
                    with (
                        patch.object(self.model, "_import") as importer,
                        self.assertRaises(self.mesh.MeshApplicationError),
                    ):
                        self.apply(policy="RIG")
                    importer.assert_not_called()
                    self.assertEqual(self.model._snapshot(), before)
                finally:
                    self.tearDown()
                    self.setUp()

    def test_posing_the_old_rig_keeps_the_target_valid(self):
        self.old_rig.pose.bones["Old bone"].rotation_quaternion = (0.9, 0.1, 0, 0)
        bpy.context.view_layer.update()
        self.mesh.validate_target(self.target)
        self.apply(policy="RIG")
        self.assertEqual(self.source.modifiers[0].name, "Blender Master Rig")

    def test_static_policies_reject_rigged_source_before_import(self):
        for policy in ("REMESH", "UV", "RETEXTURE", "PARTS"):
            with self.subTest(policy=policy):
                before = self.model._snapshot()
                with (
                    patch.object(self.model, "_import") as importer,
                    self.assertRaisesRegex(self.module.MeshResultApplicationError, "RIG"),
                ):
                    self.apply(policy=policy)
                importer.assert_not_called()
                self.assertEqual(self.model._snapshot(), before)
                self.assert_old_skin()
        # The synchronous primitive keeps its static-only structure check.
        with self.assertRaises(self.mesh.MeshApplicationError):
            self.mesh.apply_mesh(
                self.scene,
                self.source,
                self.source,
                policy="REMESH",
                result_to_source=Matrix.Identity(4),
            )

    def test_unsupported_source_skins_fail_capture(self):
        modifier = None
        changes = {
            "second modifier": lambda: self.source.modifiers.new("Extra", "SUBSURF"),
            "envelopes": lambda: setattr(modifier, "use_bone_envelopes", True),
            "mask": lambda: setattr(modifier, "vertex_group", "Old bone"),
            "multi": lambda: setattr(modifier, "use_multi_modifier", True),
            "unbound": lambda: setattr(modifier, "object", None),
            "deform parent": lambda: setattr(self.source, "parent_type", "ARMATURE"),
            "groups only": lambda: self.source.modifiers.remove(modifier),
            "shape keys": lambda: self.source.shape_key_add(name="Basis"),
            "constraint": lambda: self.source.constraints.new("COPY_LOCATION"),
        }
        for kind, change in changes.items():
            with self.subTest(kind=kind):
                modifier = self.source.modifiers[0]
                try:
                    change()
                    with self.assertRaises(self.mesh.MeshApplicationError):
                        self.mesh.capture_target(self.scene, self.source)
                finally:
                    self.tearDown()
                    self.setUp()

    def test_session_receipt_retry_never_replaces_the_skin_again(self):
        record = self.ready_session()
        original = self.store.transition

        def fail_receipt(*args, **kwargs):
            if kwargs.get("state") == self.storage.JobState.APPLIED:
                raise OSError("fixture receipt error")
            return original(*args, **kwargs)

        with patch.object(self.store, "transition", side_effect=fail_receipt):
            with self.assertRaises(self.session_module.ModelResultUncertain) as caught:
                self.deliver(self.verify(record), policy="RIG")
        rig = self.source.modifiers[0].object
        before = set(bpy.data.armatures), self.source.data
        with patch.object(
            self.session_module, "apply_saved_mesh", side_effect=AssertionError("replayed")
        ):
            result = self.session.retry_model_receipt(caught.exception)
        self.assertEqual(result.record.state, self.storage.JobState.APPLIED)
        self.assertEqual((set(bpy.data.armatures), self.source.data), before)
        self.assertIs(self.source.modifiers[0].object, rig)
        self.assertEqual(_rig_state(self.old_rig), self.old_rig_state)

    def test_session_static_policy_on_rigged_source_is_rejected_before_claim(self):
        record = self.ready_session()
        completion = self.verify(record)
        with self.assertRaises(self.module.MeshResultApplicationError):
            self.deliver(completion, policy="REMESH")
        self.assertEqual(self.store.get("edit"), record)
        self.assert_old_skin()

    def test_export_sends_the_unposed_mesh_and_retains_the_rigged_target(self):
        self.ready_session()
        provenance = submodule("blender.mesh_provenance")
        self.old_rig.pose.bones["Old bone"].location = (0, 0.5, 0)
        bpy.context.view_layer.update()
        path = self.root / "source.glb"
        origin, source = provenance.export_with_source(
            bpy.context, (self.source,), path, self.session
        )
        target = self.session._mesh_sources[(origin, source)]
        self.assertIs(target.obj, self.source)
        self.assertIsNotNone(target.skin)
        data = path.read_bytes()
        length = struct.unpack_from("<I", data, 12)[0]
        document = json.loads(data[20 : 20 + length])
        binary = data[28 + length :]
        primitive = document["meshes"][0]["primitives"][0]
        self.assertNotIn("JOINTS_0", primitive["attributes"])
        accessor = document["accessors"][primitive["attributes"]["POSITION"]]
        view = document["bufferViews"][accessor["bufferView"]]
        offset = view.get("byteOffset", 0) + accessor.get("byteOffset", 0)
        values = struct.unpack_from("<" + "f" * 3 * accessor["count"], binary, offset)
        # glTF is Y-up: Blender (x, y, z) exports as (x, z, -y).
        exported = [tuple(values[index : index + 3]) for index in range(0, len(values), 3)]
        expected = [(v.co.x, v.co.z, -v.co.y) for v in self.source.data.vertices]
        for got, want in zip(exported, expected, strict=True):
            for a, b in zip(got, want, strict=True):
                self.assertAlmostEqual(a, b, places=6)


def _animation(rig):
    """The rig's assigned action and slot, and its NLA tracks with their strips."""
    data = rig.animation_data
    if data is None:
        return None
    return (
        data.action,
        data.action_slot,
        tuple(
            (track, track.name, track.mute, tuple((s.action, s.action_slot) for s in track.strips))
            for track in data.nla_tracks
        ),
    )


def _rest(rig):
    return (
        rig.name,
        rig.data,
        tuple(tuple(row) for row in rig.matrix_world),
        tuple((bone.name, tuple(map(tuple, bone.matrix_local))) for bone in rig.data.bones),
        tuple(bone.rotation_mode for bone in rig.pose.bones),
    )


def _degrees(rotation):
    """A unit quaternion's rotation angle, whichever of its two signs it has."""
    import math

    return math.degrees(2 * math.acos(min(1.0, abs(rotation.w))))


class AnimateResultTests(unittest.TestCase):
    tearDown = MeshResultTests.tearDown
    apply = MeshResultTests.apply
    unit = MeshResultTests.unit
    ready_session = MeshResultTests.ready_session
    verify = MeshResultTests.verify
    deliver = MeshResultTests.deliver

    def setUp(self):
        from helpers import skin_to_chain_rig

        MeshResultTests.setUp(self)
        self.animation = submodule("blender.animation_application")
        self.rig = skin_to_chain_rig(self.scene, self.source)
        self.use_clips()
        self.target = self.mesh.capture_target(self.scene, self.source)
        self.skin = _skin(self.source, self.mesh)
        self.timeline = self.timing()

    def use_clips(self, **options):
        from helpers import clip_glb

        self.body = clip_glb(**options)
        self.path.write_bytes(self.body)
        self.item = self.storage.StoredResult(
            self.storage.ResultAsset("mesh", self.path.name, "model/gltf-binary", len(self.body)),
            self.transfers.DownloadedResult(
                self.path.name, len(self.body), hashlib.sha256(self.body).hexdigest()
            ),
        )

    def timing(self):
        scene = self.scene
        render = scene.render
        return (
            scene.frame_start,
            scene.frame_end,
            scene.frame_current,
            render.fps,
            render.fps_base,
        )

    def assert_unchanged_source(self, objects, timeline=None):
        self.assertEqual(set(bpy.data.objects), objects)
        self.assertEqual(_skin(self.source, self.mesh), self.skin)
        self.assertIs(self.source.modifiers[0].object, self.rig)
        self.assertEqual(self.timing(), timeline or self.timeline)
        self.mesh.validate_target(self.target)

    def head_rise(self, clip):
        """Hips head rise and Spine rotation, in rig space, over one clip's frame range."""
        start, end = (round(frame) for frame in clip.frame_range)
        heads = []
        for frame in (start, end):
            self.scene.frame_set(frame)
            heads.append(self.rig.pose.bones["Hips"].head.copy())
        rotation = tuple(self.rig.pose.bones["Spine"].rotation_quaternion)
        self.scene.frame_set(self.timeline[2])
        return heads[1] - heads[0], rotation

    def test_a_rigged_mesh_over_the_work_cap_takes_only_animation(self):
        self.ready_session()
        provenance = submodule("blender.mesh_provenance")
        geometry = bmesh.new()
        bmesh.ops.create_grid(geometry, x_segments=12, y_segments=12, size=1.0)
        geometry.to_mesh(self.source.data)
        geometry.free()
        limit = self.mesh._components(self.source.data) - 1
        self.enterContext(patch.object(self.mesh, "MAX_COMPONENTS", limit))
        fingerprint = self.enterContext(
            patch.object(self.mesh, "_fingerprint", wraps=self.mesh._fingerprint)
        )
        # Its export keeps the source for ANIMATE, which reads neither geometry nor weights.
        origin, source = provenance.export_with_source(
            bpy.context, (self.source,), self.root / "dense.glb", self.session
        )
        binding = self.storage.JobMeshSource("mesh", None, "asset", "upload", 0, origin, source)
        (self.target,) = self.session.mesh_source_targets(binding)
        self.assertTrue(self.target.dense)
        fingerprint.assert_not_called()
        for policy in ("RIG", "REMESH"):
            with self.subTest(policy=policy):
                with self.assertRaises(self.module.MeshResultApplicationError) as caught:
                    self.apply(policy=policy)
                self.assertEqual(
                    str(caught.exception),
                    "Mesh exceeds the synchronous application component limit; only ANIMATE, "
                    "which applies returned clips to its rig, takes it",
                )
        result = self.apply(policy="ANIMATE")
        self.assertIs(result.rig, self.rig)
        self.assertEqual(len(result.clips), 2)
        self.assertIs(self.rig.animation_data.action, result.clips[0])
        # Without a skin, a mesh that large still cannot be captured.
        self.source.modifiers.clear()
        self.source.vertex_groups.clear()
        with self.assertRaisesRegex(self.mesh.MeshApplicationError, "component limit"):
            self.mesh.capture_target(self.scene, self.source)

    def test_clips_play_on_the_existing_rig_keeping_mesh_and_skin(self):
        import math

        objects, mesh, rest = set(bpy.data.objects), self.source.data, _rest(self.rig)
        armatures = set(bpy.data.armatures)
        result = self.apply(policy="ANIMATE")
        self.assertIs(result.source, self.source)
        self.assertIs(result.rig, self.rig)
        self.assertIsNone(result.original)
        self.assertIs(self.source.data, mesh)
        self.assertEqual(_rest(self.rig), rest)
        self.assertEqual(set(bpy.data.armatures), armatures)
        # Only the copied clips stay; the returned character is never added.
        self.assertEqual(set(bpy.data.actions) - self.before["actions"], set(result.clips))
        first, second = result.clips
        # Blender's default range becomes the first clip's; the rest of the timeline stays.
        start, end = (round(frame) for frame in first.frame_range)
        self.assertNotEqual((start, end), self.timeline[:2])
        self.assertEqual(result.frame_range, (start, end))
        self.assert_unchanged_source(objects, (start, end, *self.timeline[2:]))
        self.assertEqual(first.name, "Chain rig Clip 1")
        data = self.rig.animation_data
        self.assertEqual((data.action, data.action_slot.identifier), (first, "OBChain rig"))
        tracks = [(track.name, track.mute, track.strips[0].action) for track in data.nla_tracks]
        self.assertEqual(tracks, [(first.name, True, first), (second.name, True, second)])
        self.assertEqual(data.nla_tracks[1].strips[0].action_slot, second.slots[0])
        # A 0.01 centimetre rig's root motion lands in this rig's metre units.
        rise, rotation = self.head_rise(first)
        self.assertAlmostEqual(rise.z, 1, places=3)
        self.assertAlmostEqual(rise.x, 0, places=3)
        expected = (math.cos(0.25), math.sin(0.25), 0, 0)
        for got, want in zip(rotation, expected, strict=True):
            self.assertAlmostEqual(got, want, places=3)
        self.assertIsNone(result.retargeted_from)
        # Matching rests need no correction: the keys are copied unchanged.
        self.assertEqual(result.rest_correction_deg, 0.0)

    def test_clips_move_the_mesh_as_the_returned_rig_despite_rest_differences(self):
        from helpers import CHAIN, clip_deforms, deform_matrices

        _, spine, head = CHAIN
        # The returned Hips leans 7.1 degrees toward X: with Blender's zero roll, a
        # 10.1 degree rest rotation. Its upright Spine differs that much from Hips
        # but not in armature space, and its Head is rolled by 11.5 degrees. Hips
        # keeps its location keys, in centimetres at 0.01 object scale.
        bones = (("Hips", None, (0, 0, 1), (0.025, 0, 1.2)), spine, (*head, 0.2))
        self.use_clips(bones=bones)
        result = self.apply(policy="ANIMATE")
        frames = range(1, 26, 4)
        data = self.rig.animation_data
        for index, clip in enumerate(result.clips, 1):
            data.action = clip
            got = deform_matrices(self.scene, self.rig, frames)
            want = clip_deforms(self.body, f"Clip {index}", frames, fps=self.scene.render.fps)
            for frame in frames:
                for name, matrix in want[frame].items():
                    with self.subTest(clip=index, frame=frame, bone=name):
                        mine = got[frame][name]
                        turn = mine.to_quaternion().rotation_difference(matrix.to_quaternion())
                        self.assertLess(_degrees(turn), 0.1)
                        # The returned rig's centimetres are this rig's metres.
                        offset = mine.translation - matrix.translation * 0.01
                        self.assertLess(offset.length, 1e-4)
        # The root really moved and turned, so the comparison is not trivial.
        self.assertGreater(want[25]["Hips"].translation.length, 50)
        self.assertGreater(_degrees(want[25]["Head"].to_quaternion()), 30)
        # The largest correction is the Head's roll.
        self.assertAlmostEqual(result.rest_correction_deg, 11.5, delta=0.1)

    def test_clips_follow_rigs_rotated_at_object_level(self):
        import math

        from helpers import CHAIN, clip_deforms, deform_matrices
        from mathutils import Euler

        # An FBX import turns its armature object 90 degrees on X and its bones
        # back: either rig may differ that way while both line up in the world.
        turn = Euler((math.pi / 2, 0, 0))
        _, spine, head = CHAIN
        bones = (("Hips", None, (0, 0, 1), (0.025, 0, 1.2)), spine, (*head, 0.2))
        for rotated in ("result", "destination"):
            with self.subTest(rotated=rotated):
                try:
                    if rotated == "result":
                        self.use_clips(bones=bones, rotation=turn)
                    else:
                        self.use_clips(bones=bones)
                        self.rig.data.transform(turn.to_matrix().to_4x4().inverted())
                        self.rig.rotation_euler = turn
                        bpy.context.view_layer.update()
                        self.target = self.mesh.capture_target(self.scene, self.source)
                    result = self.apply(policy="ANIMATE")
                    frames = range(1, 26, 8)
                    data = self.rig.animation_data
                    for index, clip in enumerate(result.clips, 1):
                        data.action = clip
                        got = deform_matrices(self.scene, self.rig, frames, world=True)
                        want = clip_deforms(
                            self.body,
                            f"Clip {index}",
                            frames,
                            fps=self.scene.render.fps,
                            world=True,
                        )
                        for frame in frames:
                            for name, matrix in want[frame].items():
                                mine = got[frame][name]
                                turned = mine.to_quaternion().rotation_difference(
                                    matrix.to_quaternion()
                                )
                                self.assertLess(_degrees(turned), 0.1, (index, frame, name))
                                offset = mine.translation - matrix.translation
                                self.assertLess(offset.length, 1e-4, (index, frame, name))
                    # The root really moved, so the comparison is not trivial.
                    self.assertGreater(want[25]["Hips"].translation.length, 0.5)
                    # The object turn cancels its bones' turn back: only the leans remain.
                    self.assertAlmostEqual(result.rest_correction_deg, 11.5, delta=0.1)
                finally:
                    self.tearDown()
                    self.setUp()

    def test_clips_play_relative_to_a_turned_character(self):
        import math

        from helpers import CHAIN, clip_deforms, deform_matrices

        # Turning the whole character to face +X is placement, not a rest change:
        # the clip plays in the character's own facing, as in the returned rig.
        _, spine, head = CHAIN
        bones = (("Hips", None, (0, 0, 1), (0.025, 0, 1.2)), spine, (*head, 0.2))
        self.use_clips(bones=bones)
        self.rig.rotation_euler.z = math.pi / 2
        bpy.context.view_layer.update()
        self.target = self.mesh.capture_target(self.scene, self.source)
        result = self.apply(policy="ANIMATE")
        frames = range(1, 26, 8)
        data = self.rig.animation_data
        for index, clip in enumerate(result.clips, 1):
            data.action = clip
            got = deform_matrices(self.scene, self.rig, frames)
            want = clip_deforms(self.body, f"Clip {index}", frames, fps=self.scene.render.fps)
            for frame in frames:
                for name, matrix in want[frame].items():
                    mine = got[frame][name]
                    turned = mine.to_quaternion().rotation_difference(matrix.to_quaternion())
                    self.assertLess(_degrees(turned), 0.1, (index, frame, name))
                    # The returned rig's centimetres are this rig's metres.
                    offset = mine.translation - matrix.translation * 0.01
                    self.assertLess(offset.length, 1e-4, (index, frame, name))
        self.assertGreater(want[25]["Hips"].translation.length, 50)
        self.assertAlmostEqual(result.rest_correction_deg, 11.5, delta=0.1)

    def test_an_unkeyed_root_rest_difference_counts_against_the_tolerance(self):
        import math

        from helpers import CHAIN, chain_rig, clip_deforms, deform_matrices
        from mathutils import Euler

        # An unkeyed Root above Hips: the returned bones are all turned 90 degrees
        # on X in armature space, so every animated bone's correction is 90 degrees
        # there although each matches its parent. Only a returned armature object
        # turned the other way, as FBX imports are, makes them match in the world.
        turn = Euler((math.pi / 2, 0, 0))
        hips, spine, head = CHAIN
        root = ("Root", None, (0, 0, 0), (0, 0, 0.5))
        bones = (root, (hips[0], "Root", *hips[2:]), spine, head)
        for turned in (True, False):
            with self.subTest(turned_object=turned):
                try:
                    self.rig = chain_rig(self.scene, "Rooted rig", bones)
                    self.source.modifiers[0].object = self.rig
                    bpy.context.view_layer.update()
                    self.target = self.mesh.capture_target(self.scene, self.source)
                    self.use_clips(bones=bones, rotation=turn, turn_object=turned, still={"Root"})
                    if not turned:
                        objects, before = set(bpy.data.objects), self.model._snapshot()
                        with self.assertRaises(self.module.MeshResultApplicationError):
                            self.apply(policy="ANIMATE")
                        self.assertEqual(self.model._snapshot(), before)
                        self.assertIsNone(_animation(self.rig))
                        self.assertEqual(set(bpy.data.objects), objects)
                        continue
                    result = self.apply(policy="ANIMATE")
                    clip = result.clips[0]
                    paths = {
                        curve.data_path
                        for bag in self.animation._channelbags(clip, clip.slots[0])
                        for curve in bag.fcurves
                    }
                    # The scenario needs the returned Root to stay unkeyed.
                    self.assertFalse(any('"Root"' in path for path in paths), paths)
                    self.assertLess(result.rest_correction_deg, 0.1)
                    frames = range(1, 26, 8)
                    got = deform_matrices(self.scene, self.rig, frames, world=True)
                    want = clip_deforms(
                        self.body, "Clip 1", frames, fps=self.scene.render.fps, world=True
                    )
                    for frame in frames:
                        for name in ("Hips", "Spine", "Head"):
                            mine, matrix = got[frame][name], want[frame][name]
                            turned_by = mine.to_quaternion().rotation_difference(
                                matrix.to_quaternion()
                            )
                            self.assertLess(_degrees(turned_by), 0.1, (frame, name))
                            offset = mine.translation - matrix.translation
                            self.assertLess(offset.length, 1e-4, (frame, name))
                    self.assertGreater(_degrees(want[25]["Head"].to_quaternion()), 30)
                finally:
                    self.tearDown()
                    self.setUp()

    def test_small_rest_differences_adding_up_down_a_keyed_chain_are_corrected(self):
        from helpers import CHAIN, clip_deforms, deform_matrices

        # Each returned joint is rolled about 8.6 degrees further than its parent,
        # so the Head differs by more than the tolerance in armature space while
        # every keyed bone stays within it relative to its parent.
        bones = tuple((*bone, 0.15 * number) for number, bone in enumerate(CHAIN, 1))
        self.use_clips(bones=bones)
        result = self.apply(policy="ANIMATE")
        self.assertGreater(result.rest_correction_deg, 15)
        frames = range(1, 26, 8)
        self.rig.animation_data.action = result.clips[0]
        got = deform_matrices(self.scene, self.rig, frames)
        want = clip_deforms(self.body, "Clip 1", frames, fps=self.scene.render.fps)
        for frame in frames:
            for name, matrix in want[frame].items():
                mine = got[frame][name]
                turned = mine.to_quaternion().rotation_difference(matrix.to_quaternion())
                self.assertLess(_degrees(turned), 0.1, (frame, name))
                offset = mine.translation - matrix.translation * 0.01
                self.assertLess(offset.length, 1e-4, (frame, name))

    def test_rigs_that_would_not_play_the_clips_fail_without_mutation(self):
        # Constraints and drivers evaluate after the action and would override the
        # clips; a soloed NLA track keeps Blender from playing the active action.
        apply_clips = self.animation.apply_clips
        cases = {
            "constraint": FREE_BONES,
            "driver": FREE_BONES,
            "solo": "Unsolo the destination rig's NLA track",
        }
        for kind, message in cases.items():
            with self.subTest(kind=kind):
                try:
                    if kind == "constraint":
                        self.rig.pose.bones["Spine"].constraints.new("COPY_ROTATION")
                    elif kind == "driver":
                        self.rig.pose.bones["Head"].driver_add("rotation_quaternion", 1)
                    else:
                        self.rig.animation_data_create().nla_tracks.new().is_solo = True
                    objects, before = set(bpy.data.objects), self.model._snapshot()
                    animation, errors = _animation(self.rig), []

                    def spy(*args, errors=errors):
                        try:
                            return apply_clips(*args)
                        except Exception as error:
                            errors.append(str(error))
                            raise

                    with (
                        patch.object(self.animation, "apply_clips", side_effect=spy),
                        self.assertRaises(self.module.MeshResultApplicationError),
                    ):
                        self.apply(policy="ANIMATE")
                    self.assertEqual(errors, [message])
                    self.assertEqual(self.model._snapshot(), before)
                    self.assertEqual(_animation(self.rig), animation)
                    self.assert_unchanged_source(objects)
                finally:
                    self.tearDown()
                    self.setUp()

    def test_rest_correction_rotates_bezier_keys_exactly(self):
        from mathutils import Euler, Vector

        # Exported clips are sampled; a Bezier clip with automatic handles still
        # rotates exactly, between its keys too.
        action = bpy.data.actions.new("Bezier fixture")
        try:
            slot = action.slots.new("OBJECT", "Fixture")
            bag = (
                action.layers.new("Layer").strips.new(type="KEYFRAME").channelbag(slot, ensure=True)
            )
            curves = [bag.fcurves.new("location", index=index) for index in range(3)]
            rows = ((0, 2, -1, 3), (1, -2, 0.5, 0), (0, 0, 4, -1))
            for curve, values in zip(curves, rows, strict=True):
                for frame, value in zip((1, 4, 9, 12), values, strict=True):
                    curve.keyframe_points.insert(frame, value)
            self.assertEqual(curves[0].keyframe_points[1].interpolation, "BEZIER")
            frames = [1 + step / 4 for step in range(45)]
            before = [Vector([curve.evaluate(frame) for curve in curves]) for frame in frames]
            matrix = Euler((0.3, -0.2, 0.5)).to_matrix()
            self.animation._rotate(curves, matrix)
            for frame, vector in zip(frames, before, strict=True):
                after = Vector([curve.evaluate(frame) for curve in curves])
                self.assertLess((after - matrix @ vector).length, 1e-5, frame)
        finally:
            bpy.data.actions.remove(action)

    def test_previous_action_is_kept_in_nla_and_restored_after_failure(self):
        # The rig's animation may change after review: application keeps what is there.
        data = self.rig.animation_data_create()
        kept = data.nla_tracks.new()
        kept.name = "User track"
        hips = self.rig.pose.bones["Hips"]
        hips.keyframe_insert("location", frame=1)
        previous = data.action
        previous.name = "User walk"
        hips.location = (0, 0, 0)
        # Without full influence and replacement the clip would not play as returned.
        data.action_influence, data.action_blend_type = 0.0, "ADD"
        self.mesh.validate_target(self.target)
        before = _animation(self.rig)
        track = self.animation._track
        failures = {
            "cleanup": (self.module, "_release_import", RuntimeError("synthetic")),
            "receipt": (self.animation, "AnimationApplication", RuntimeError("synthetic")),
            # A clip track that fails after Blender created it.
            "track": (
                self.animation,
                "_track",
                lambda data, name, action, slot: track(data, name, object(), slot),
            ),
        }
        for kind, (owner, name, effect) in failures.items():
            with self.subTest(failure=kind):
                snapshot = self.model._snapshot()
                with (
                    patch.object(owner, name, side_effect=effect),
                    self.assertRaises(self.module.MeshResultApplicationError),
                ):
                    self.apply(policy="ANIMATE")
                self.assertEqual(self.model._snapshot(), snapshot)
                self.assertEqual(_animation(self.rig), before)
                self.assertEqual((data.action_influence, data.action_blend_type), (0.0, "ADD"))
                # Rollback also gives back Blender's default frame range.
                self.assertEqual(self.timing(), self.timeline)
                self.assertTrue(self.path.exists())
        result = self.apply(policy="ANIMATE")
        self.assertEqual((data.action_influence, data.action_blend_type), (1.0, "REPLACE"))
        first = result.clips[0]
        self.assertEqual((data.action, data.action_slot.identifier), (first, "OBChain rig"))
        names = [(track.name, track.mute) for track in data.nla_tracks]
        self.assertEqual(
            names,
            [("User track", False), ("User walk", True)]
            + [(clip.name, True) for clip in result.clips],
        )
        self.assertIs(data.nla_tracks[1].strips[0].action, previous)
        self.assertEqual(data.nla_tracks[1].strips[0].action_slot.identifier, "OBChain rig")

    def test_clips_apply_again_keeping_the_earlier_clip(self):
        first = self.apply(policy="ANIMATE")
        self.target = self.mesh.capture_target(self.scene, self.source)
        second = self.apply(policy="ANIMATE")
        data = self.rig.animation_data
        self.assertIs(data.action, second.clips[0])
        self.assertNotEqual(second.clips[0], first.clips[0])
        # The earlier active clip is kept twice: its own track and the previous-action one.
        actions = [track.strips[0].action for track in data.nla_tracks]
        self.assertEqual(actions.count(first.clips[0]), 2)
        self.assertEqual(len(actions), 5)

    def test_smaller_rest_differences_and_another_scale_are_accepted(self):
        from helpers import CHAIN

        # Spine leans about 5.7 degrees; a two-unit rig at object scale 1 halves its keys.
        # Hips, whose rest matches, may stretch along its own axis.
        bones = (CHAIN[0], ("Spine", "Hips", (0, 0, 1.2), (0, 0.04, 1.6)), CHAIN[2])
        self.use_clips(bones=bones, unit=2.0, scale=1.0, clips=(1.0,), stretch=True)
        result = self.apply(policy="ANIMATE")
        rise, _ = self.head_rise(result.clips[0])
        self.assertAlmostEqual(rise.z, 1, places=3)

    def test_float_noise_in_uniform_scale_keys_is_accepted(self):
        from helpers import CHAIN

        # Real provider clips key uniform scale with up to a few 1e-5 between axes.
        hips = ("Hips", None, (0, 0, 1), (0.025, 0, 1.2))
        self.use_clips(bones=(hips, *CHAIN[1:]), clips=(1.0,), stretch=(2e-5, 0, -1e-5))
        result = self.apply(policy="ANIMATE")
        self.assertEqual(len(result.clips), 1)

    def test_incompatible_rigs_and_results_fail_without_mutation(self):
        from helpers import CHAIN

        hips, spine, head = CHAIN
        cases = {
            "missing bone": dict(bones=(hips, spine, ("Skull", *head[1:]))),
            "hierarchy": dict(bones=(hips, spine, (head[0], "Hips", *head[2:]))),
            "rest": dict(bones=(hips, ("Spine", "Hips", (0, 0, 1.2), (0, 0.3, 1.6)), head)),
            # Stretch along a bone's own axis cannot follow a rest that differs.
            "stretch": dict(
                bones=(("Hips", None, (0, 0, 1), (0.025, 0, 1.2)), spine, head), stretch=True
            ),
            "no clips": dict(clips=()),
            "rotation mode": dict(),
            # A mirrored armature object has no rest rotation to correct by.
            "mirrored rig": dict(),
        }
        for kind, options in cases.items():
            with self.subTest(kind=kind):
                try:
                    self.use_clips(**options)
                    if kind == "rotation mode":
                        self.rig.pose.bones["Spine"].rotation_mode = "XYZ"
                    if kind == "mirrored rig":
                        self.rig.scale.x = -1
                        bpy.context.view_layer.update()
                        self.target = self.mesh.capture_target(self.scene, self.source)
                    objects, before = set(bpy.data.objects), self.model._snapshot()
                    with self.assertRaises(self.module.MeshResultApplicationError):
                        self.apply(policy="ANIMATE")
                    self.assertEqual(self.model._snapshot(), before)
                    self.assertIsNone(_animation(self.rig))
                    self.assert_unchanged_source(objects)
                    self.assertTrue(self.path.exists())
                finally:
                    self.tearDown()
                    self.setUp()

    def test_changed_rig_is_stale_before_import(self):
        self.rig.location.x += 1
        bpy.context.view_layer.update()
        before = self.model._snapshot()
        with (
            patch.object(self.model, "_import") as importer,
            self.assertRaises(self.mesh.MeshApplicationError),
        ):
            self.apply(policy="ANIMATE")
        importer.assert_not_called()
        self.assertEqual(self.model._snapshot(), before)
        self.assertIsNone(_animation(self.rig))

    def test_policy_guards_hold_before_import(self):
        before = self.model._snapshot()
        with (
            patch.object(self.model, "_import") as importer,
            self.assertRaisesRegex(self.module.MeshResultApplicationError, "ANIMATE"),
        ):
            self.apply(policy="REMESH")
        # An unskinned mesh has no rig to animate.
        data = bpy.data.meshes.new("Plain mesh")
        data.from_pydata([(0, 0, 0), (1, 0, 0), (0, 1, 0)], [], [(0, 1, 2)])
        plain = bpy.data.objects.new("Plain", data)
        self.scene.collection.objects.link(plain)
        self.target = self.mesh.capture_target(self.scene, plain)
        with (
            patch.object(self.model, "_import") as unskinned,
            self.assertRaisesRegex(self.module.MeshResultApplicationError, "RIG"),
        ):
            self.apply(policy="ANIMATE")
        importer.assert_not_called()
        unskinned.assert_not_called()
        bpy.data.objects.remove(plain)
        bpy.data.meshes.remove(data)
        self.assertLessEqual(self.model._snapshot()["actions"], before["actions"])
        self.assertIsNone(_animation(self.rig))

    def test_session_receipt_retry_never_applies_clips_again(self):
        record = self.ready_session()
        original = self.store.transition

        def fail_receipt(*args, **kwargs):
            if kwargs.get("state") == self.storage.JobState.APPLIED:
                raise OSError("fixture receipt error")
            return original(*args, **kwargs)

        with patch.object(self.store, "transition", side_effect=fail_receipt):
            with self.assertRaises(self.session_module.ModelResultUncertain) as caught:
                self.deliver(self.verify(record), policy="ANIMATE")
        state, actions = _animation(self.rig), set(bpy.data.actions)
        with patch.object(
            self.session_module, "apply_saved_mesh", side_effect=AssertionError("replayed")
        ):
            result = self.session.retry_model_receipt(caught.exception)
        self.assertEqual(result.record.state, self.storage.JobState.APPLIED)
        self.assertEqual((_animation(self.rig), set(bpy.data.actions)), (state, actions))


class RetargetResultTests(unittest.TestCase):
    """A text-to-motion clip on another humanoid skeleton, retargeted onto the source's rig."""

    tearDown = MeshResultTests.tearDown
    apply = MeshResultTests.apply
    unit = MeshResultTests.unit
    use_clips = AnimateResultTests.use_clips
    timing = AnimateResultTests.timing

    def setUp(self):
        from helpers import humanoid_bones

        MeshResultTests.setUp(self)
        self.animation = submodule("blender.animation_application")
        self.humanoid = submodule("core.scene.humanoid")
        # The user's rig: Meshy names, in an A-pose, a tenth smaller, every bone rolled.
        self.use_rig(height=0.9, arms_down=0.7, roll=0.4)
        # The returned clip: a Mixamo skeleton in a T-pose, in centimetres at 0.01.
        self.bones = humanoid_bones(self.names("mixamo"), prefix="mixamorig:")
        self.use_clips(bones=self.bones, clips=(1.0,))
        self.target = self.mesh.capture_target(self.scene, self.source)

    def use_rig(self, **options):
        """Skin the source to a new rig of Meshy-named `humanoid_bones(**options)`."""
        from helpers import chain_rig, humanoid_bones

        rig = humanoid_bones(self.names("meshy"), **options)
        self.rig = chain_rig(self.scene, "Character rig", rig)
        self.source.modifiers.clear()
        self.source.vertex_groups.clear()
        for index, name in enumerate(("Hips", "Spine02", "Head")):
            self.source.vertex_groups.new(name=name).add([index], 1.0, "REPLACE")
        self.source.modifiers.new("Character skin", "ARMATURE").object = self.rig
        bpy.context.view_layer.update()

    def names(self, family):
        return self.humanoid.FAMILIES[family][1]

    def poses(self, clip):
        """Each frame's slot world pose matrices, on this rig and on the returned one."""
        from helpers import clip_poses

        start, end = (round(frame) for frame in clip.frame_range)
        frames = range(start, end + 1, 6)
        theirs = clip_poses(self.body, "Clip 1", frames, fps=self.scene.render.fps)
        returned = dict(zip(self.humanoid.SLOTS, (bone[0] for bone in self.bones), strict=True))
        mine = dict(zip(self.humanoid.SLOTS, self.names("meshy"), strict=True))
        poses = {}
        for frame in frames:
            self.scene.frame_set(frame)
            poses[frame] = {
                slot: (
                    self.rig.matrix_world @ self.rig.pose.bones[mine[slot]].matrix,
                    theirs[frame][returned[slot]],
                )
                for slot in self.humanoid.SLOTS
            }
        self.scene.frame_set(start)
        return poses

    def assert_turns(self, poses):
        """Every slot turns in the world as the returned bone did since the first frame.

        The whole rotation counts, twist about the bone included.
        """

        def turn(matrix):
            return matrix.to_3x3().normalized().to_quaternion()

        first = poses[min(poses)]
        for frame, slots in poses.items():
            for slot, (mine, theirs) in slots.items():
                got = turn(mine) @ turn(first[slot][0]).inverted()
                want = turn(theirs) @ turn(first[slot][1]).inverted()
                self.assertLess(_degrees(got.rotation_difference(want)), 0.5, (frame, slot))

    def assert_follows(self, clip):
        """Every limb points and turns as returned; the hips travel 0.9 times as far.

        Return the returned hips' last sampled world position.
        """
        from mathutils import Vector

        poses = self.poses(clip)
        self.assert_turns(poses)
        for frame, slots in poses.items():
            heads = {slot: tuple(m.translation for m in pair) for slot, pair in slots.items()}
            for slot, child in self.humanoid.CHILDREN.items():
                got = heads[child][0] - heads[slot][0]
                want = heads[child][1] - heads[slot][1]
                self.assertLess(math.degrees(got.angle(want)), 0.5, (frame, slot))
            # Legs of 0.81 m on this rig and 0.9 m returned: 0.9 times the travel.
            hips, returned = heads["hips"]
            travel = (returned - Vector((0, 0, 1.0))) * 0.9
            self.assertLess((hips - Vector((0, 0, 0.9)) - travel).length, 1e-3, frame)
        return returned

    def test_limbs_follow_the_returned_skeleton_and_the_hips_carry_scaled_root_motion(self):
        for mode in ("QUATERNION", "YXZ"):
            with self.subTest(rotation_mode=mode):
                try:
                    for bone in self.rig.pose.bones:
                        bone.rotation_mode = mode
                    self.target = self.mesh.capture_target(self.scene, self.source)
                    objects, rest = set(bpy.data.objects), _rest(self.rig)
                    timeline = self.timing()
                    result = self.apply(policy="ANIMATE")
                    self.assertEqual(result.retargeted_from, "Mixamo")
                    self.assertIsNone(result.rest_correction_deg)
                    self.assertEqual((_rest(self.rig), set(bpy.data.objects)), (rest, objects))
                    (clip,) = result.clips
                    self.assertEqual(clip.name, "Character rig Clip 1")
                    self.assertIs(self.rig.animation_data.action, clip)
                    keyed = {curve.data_path.rsplit(".", 1)[1] for curve in _fcurves(clip)}
                    rotation = "rotation_quaternion" if mode == "QUATERNION" else "rotation_euler"
                    self.assertEqual(keyed, {"location", rotation})
                    # Blender's default range became the clip's; the rest of the timeline stays.
                    start, end = (round(frame) for frame in clip.frame_range)
                    self.assertEqual(result.frame_range, (start, end))
                    self.assertEqual(self.timing(), (start, end, *timeline[2:]))
                    returned = self.assert_follows(clip)
                    # The returned hips rise 1 m over the clip.
                    self.assertAlmostEqual(returned.z, 2.0, places=3)
                finally:
                    self.tearDown()
                    self.setUp()

    def test_root_motion_keyed_on_the_returned_armature_reaches_the_hips(self):
        # As in a file whose skin leaves the scene root, which carries the walk, out of its joints.
        self.use_clips(bones=self.bones, clips=(1.0,), carry=True)
        objects, rest = set(bpy.data.objects), _rest(self.rig)
        result = self.apply(policy="ANIMATE")
        self.assertEqual(result.retargeted_from, "Mixamo")
        self.assertEqual((_rest(self.rig), set(bpy.data.objects)), (rest, objects))
        (clip,) = result.clips
        # Only bones are keyed: the rig object itself stays where the user put it.
        self.assertTrue(all(c.data_path.startswith("pose.bones[") for c in _fcurves(clip)))
        returned = self.assert_follows(clip)
        # The returned armature moved 1 m along X and turned while its hips rose 1 m.
        self.assertAlmostEqual(returned.x, 1.0, places=3)
        self.assertAlmostEqual(returned.z, 2.0, places=3)

    def test_a_crouched_clip_stands_on_the_rest_floor_with_feet_at_their_own_pitch(self):
        # Ankles 16 cm over the floor on this rig and 10 cm on the returned skeleton,
        # over balls 2 cm up on both: the feet point down more steeply here.
        self.use_rig(height=0.9, ankle=0.16)
        self.target = self.mesh.capture_target(self.scene, self.source)
        theirs = dict(zip(self.humanoid.SLOTS, (bone[0] for bone in self.bones), strict=True))
        mine = dict(zip(self.humanoid.SLOTS, self.names("meshy"), strict=True))
        # Soft knees all through the clip: thighs forward, shins upright again, feet flat,
        # and the hips that much lower, so the returned feet start on their floor.
        bend = 0.6
        held = {theirs["hips"]: (0.0, 0.45 * (1 - math.cos(bend)))}
        for side in "lr":
            held[theirs[f"{side}_upleg"]] = (bend, 0.0)
            held[theirs[f"{side}_leg"]] = (-bend, 0.0)
            held[theirs[f"{side}_foot"]] = (0.0, 0.0)
        self.use_clips(bones=self.bones, clips=(1.0,), held=held)
        world = self.rig.matrix_world
        rest = {slot: world @ self.rig.data.bones[name].head_local for slot, name in mine.items()}
        result = self.apply(policy="ANIMATE")
        (clip,) = result.clips
        poses = self.poses(clip)
        self.assert_turns(poses)
        # The hips start below their rest height, by this rig's own thighs' bend.
        start = poses[min(poses)]["hips"][0].translation.z
        self.assertAlmostEqual(start, 0.9 - 0.405 * (1 - math.cos(bend)), delta=1e-3)
        for frame, slots in poses.items():
            # The ankles and balls stand at rest height, then rise as the hips jump.
            rise = slots["hips"][0].translation.z - start
            for side in "lr":
                ankle, ball = (slots[f"{side}_{part}"][0].translation for part in ("foot", "toe"))
                for slot, head in ((f"{side}_foot", ankle), (f"{side}_toe", ball)):
                    self.assertAlmostEqual(head.z - rest[slot].z, rise, delta=1e-3, msg=frame)
                # Each foot keeps its rest pitch, as steep as before.
                want = rest[f"{side}_toe"] - rest[f"{side}_foot"]
                self.assertLess(math.degrees((ball - ankle).angle(want)), 0.5, (frame, side))

    def test_clip_ends_rounded_by_float_keys_stay_on_their_whole_frames(self):
        retarget = submodule("blender.motion_retarget")
        # glTF keys times in float32: the last key of a 239-frame clip can land past it.
        self.assertEqual(retarget.whole_frames((0.0, 239.00001525878906)), (0, 239))
        self.assertEqual(retarget.whole_frames((0.9999996, 89.0)), (1, 89))
        # Keys between frames still widen the range to the whole frames around them.
        self.assertEqual(retarget.whole_frames((0.5, 191.04)), (0, 192))

    def test_a_zero_axis_angle_reads_as_no_rotation(self):
        retarget = submodule("blender.motion_retarget")
        self.rig.rotation_mode = "AXIS_ANGLE"
        self.rig.rotation_axis_angle = (0.7, 0.0, 0.0, 0.0)
        self.rig.location = (1.0, 2.0, 3.0)
        local = retarget._local(self.rig, {}, 1)
        self.assertEqual(local.to_translation(), Vector((1.0, 2.0, 3.0)))
        self.assertEqual(local.to_3x3().to_quaternion(), Quaternion())

    def test_a_carried_clip_on_a_rig_that_is_no_humanoid_says_what_to_do(self):
        from helpers import CHAIN, skin_to_chain_rig

        self.source.modifiers.clear()
        self.source.vertex_groups.clear()
        self.rig = skin_to_chain_rig(self.scene, self.source)
        self.target = self.mesh.capture_target(self.scene, self.source)
        # Even bones named like the rig's: the armature's own motion belongs to no bone.
        self.use_clips(bones=CHAIN, clips=(1.0,), carry=True)
        before, animation = self.model._snapshot(), _animation(self.rig)
        with self.assertRaises(self.module.MeshResultApplicationError) as caught:
            self.apply(policy="ANIMATE")
        self.assertEqual(
            caught.exception.reason,
            "The clips move the returned armature itself, which only a humanoid rig can take. "
            "Rig the mesh again with Edit 3D > Rigging, then apply the animation again",
        )
        self.assertEqual(self.model._snapshot(), before)
        self.assertEqual(_animation(self.rig), animation)

    def test_a_frame_range_the_user_set_stays(self):
        self.scene.frame_start, self.scene.frame_end = 10, 90
        result = self.apply(policy="ANIMATE")
        self.assertIsNone(result.frame_range)
        self.assertEqual((self.scene.frame_start, self.scene.frame_end), (10, 90))
        self.assertEqual(result.retargeted_from, "Mixamo")

    def test_rigs_whose_retargeted_bones_cannot_play_fail_without_mutation(self):
        cases = {
            "axis_angle": "Retargeted bones must use quaternion or Euler rotation",
            "constraint": FREE_BONES,
        }
        for kind, message in cases.items():
            with self.subTest(kind=kind):
                try:
                    bone = self.rig.pose.bones["LeftForeArm"]
                    if kind == "axis_angle":
                        bone.rotation_mode = "AXIS_ANGLE"
                    else:
                        bone.constraints.new("COPY_ROTATION")
                    self.target = self.mesh.capture_target(self.scene, self.source)
                    before, animation = self.model._snapshot(), _animation(self.rig)
                    with self.assertRaises(self.module.MeshResultApplicationError) as caught:
                        self.apply(policy="ANIMATE")
                    self.assertEqual(caught.exception.reason, message)
                    self.assertEqual(self.model._snapshot(), before)
                    self.assertEqual(_animation(self.rig), animation)
                    self.assertEqual(self.timing()[:2], (1, 250))
                finally:
                    self.tearDown()
                    self.setUp()

    def test_another_skeleton_on_a_rig_that_is_no_humanoid_keeps_the_name_error(self):
        from helpers import skin_to_chain_rig

        self.source.modifiers.clear()
        self.source.vertex_groups.clear()
        self.rig = skin_to_chain_rig(self.scene, self.source)
        self.target = self.mesh.capture_target(self.scene, self.source)
        with self.assertRaises(self.module.MeshResultApplicationError) as caught:
            self.apply(policy="ANIMATE")
        self.assertEqual(
            caught.exception.reason,
            "The destination rig lacks a bone the clips animate. "
            "Rig the mesh again with Edit 3D > Rigging, then apply the animation again",
        )


def _fcurves(action):
    return [
        curve
        for layer in action.layers
        for strip in layer.strips
        for bag in strip.channelbags
        for curve in bag.fcurves
    ]


def _rounded(vector):
    return tuple(round(component, 4) for component in vector)


def _corner_keys(mesh):
    """Stable (face centre, corner position) keys, independent of vertex order."""
    keys = []
    for polygon in mesh.polygons:
        centre = _rounded(polygon.center)
        keys.extend(
            (centre, _rounded(mesh.vertices[mesh.loops[loop].vertex_index].co))
            for loop in polygon.loop_indices
        )
    return keys


def _uvs(mesh, layer):
    return {key: tuple(item.uv) for key, item in zip(_corner_keys(mesh), layer.data, strict=True)}


class MatchedResultTests(unittest.TestCase):
    """Exported results that come back triangulated, seam-split or reordered."""

    tearDown = MeshResultTests.tearDown
    apply = MeshResultTests.apply
    unit = MeshResultTests.unit

    def setUp(self):
        MeshResultTests.setUp(self)
        self.export = submodule("blender.mesh_export")
        data = self.source.data
        data.clear_geometry()
        mesh = bmesh.new()
        bmesh.ops.create_cube(mesh, size=2.0)
        ring = [
            mesh.verts.new((3 + math.cos(step * math.tau / 5), math.sin(step * math.tau / 5), 0))
            for step in range(5)
        ]
        mesh.faces.new(ring)
        mesh.to_mesh(data)
        mesh.free()
        for polygon in data.polygons:
            polygon.use_smooth = polygon.index % 2 == 0
            polygon.material_index = polygon.index % 2
        layer = data.uv_layers.new(name="Source UV")
        for index, item in enumerate(layer.data):
            item.uv = (index / 40, 0.5)
        for name in ("Source A", "Source B"):
            data.materials.append(bpy.data.materials.new(name))
        data.update()
        # Far from the scene origin, with rotation and nonuniform scale on both levels.
        parent = bpy.data.objects.new("Matched parent", None)
        self.scene.collection.objects.link(parent)
        parent.location = (400, -250, 120)
        parent.rotation_euler = (0.3, 0.1, 0.7)
        parent.scale = (1.5, 1.5, 1.5)
        self.source.parent = parent
        self.source.location = (2, 3, 4)
        self.source.rotation_euler = (0.2, 0.3, 0.4)
        self.source.scale = (2, 3, 4)
        bpy.context.view_layer.update()
        self.recapture()

    def recapture(self):
        self.target = self.mesh.capture_target(self.scene, self.source)
        self.mapping = self.source.matrix_world.inverted()
        self.geometry = [tuple(vertex.co) for vertex in self.source.data.vertices]

    def result(self, change):
        """Export an edited copy of the source with the plugin's Edit 3D exporter."""
        copy = self.source.copy()
        copy.data = self.source.data.copy()
        self.scene.collection.objects.link(copy)
        objects = change(copy) or [copy]
        bpy.context.view_layer.update()
        # Other fixture scenes stay out: the export uses only the active scene.
        self.export.export_glb(bpy.context, objects, str(self.path))
        for obj in objects:
            data, kind = obj.data, obj.type
            bpy.data.objects.remove(obj)
            (bpy.data.meshes if kind == "MESH" else bpy.data.armatures).remove(data)
        # Flush these scene edits now, so a later capture sees a settled scene.
        bpy.context.view_layer.update()
        self.body = self.path.read_bytes()
        self.item = self.storage.StoredResult(
            self.storage.ResultAsset("mesh", self.path.name, "model/gltf-binary", len(self.body)),
            self.transfers.DownloadedResult(
                self.path.name, len(self.body), hashlib.sha256(self.body).hexdigest()
            ),
        )

    @staticmethod
    def islands(copy, layer=None):
        """Give every face its own UV island, so the exporter splits each seam."""
        layer = layer or copy.data.uv_layers.active
        for polygon in copy.data.polygons:
            for corner, loop in enumerate(polygon.loop_indices):
                layer.data[loop].uv = (0.1 * polygon.index + 0.01 * corner, 0.2 + 0.05 * corner)
        return _uvs(copy.data, layer)

    def assert_unchanged(self, before, reason, **kwargs):
        with self.assertRaises(self.module.MeshResultApplicationError) as raised:
            self.apply(**{"result_to_source": self.mapping, **kwargs})
        self.assertIn(reason, raised.exception.reason)
        self.assertEqual(self.model._snapshot(), before)
        self.mesh.validate_target(self.target)
        self.assertEqual(self.path.read_bytes(), self.body)

    def assert_geometry_kept(self):
        self.assertEqual([tuple(vertex.co) for vertex in self.source.data.vertices], self.geometry)
        self.assertEqual(len(self.source.data.polygons), 7)

    def assert_uvs(self, layer, expected):
        actual = _uvs(self.source.data, layer)
        self.assertEqual(actual.keys(), expected.keys())
        for key, value in expected.items():
            for a, b in zip(actual[key], value, strict=True):
                self.assertAlmostEqual(a, b, places=5)

    def test_uv_applies_triangulated_seam_split_result_to_transformed_source(self):
        expected = {}
        self.result(lambda copy: expected.update(self.islands(copy)))
        materials = list(self.source.data.materials)
        indices = [polygon.material_index for polygon in self.source.data.polygons]
        result = self.apply(policy="UV", result_to_source=self.mapping)
        self.assertEqual(result.policy, "UV")
        self.assert_geometry_kept()
        self.assertEqual(list(self.source.data.materials), materials)
        self.assertEqual([p.material_index for p in self.source.data.polygons], indices)
        self.assertEqual(self.source.data.uv_layers.active.name, "Source UV")
        self.assert_uvs(self.source.data.uv_layers.active, expected)

    def test_uv_applies_reordered_vertices_and_faces(self):
        expected = {}

        def reorder(copy):
            mesh = bmesh.new()
            mesh.from_mesh(copy.data)
            mesh.verts.sort(key=lambda vertex: -vertex.index)
            mesh.faces.sort(key=lambda face: -face.index)
            mesh.to_mesh(copy.data)
            mesh.free()
            expected.update(self.islands(copy))

        self.result(reorder)
        self.apply(policy="UV", result_to_source=self.mapping)
        self.assert_geometry_kept()
        self.assert_uvs(self.source.data.uv_layers.active, expected)

    def test_uv_resolves_a_seam_split_source_by_face(self):
        mesh = bmesh.new()
        mesh.from_mesh(self.source.data)
        mesh.edges.ensure_lookup_table()
        bmesh.ops.split_edges(mesh, edges=[mesh.edges[0]])
        mesh.to_mesh(self.source.data)
        mesh.free()
        self.source.data.update()
        self.recapture()
        expected = {}
        self.result(lambda copy: expected.update(self.islands(copy)))
        self.apply(policy="UV", result_to_source=self.mapping)
        self.assert_geometry_kept()
        self.assert_uvs(self.source.data.uv_layers.active, expected)

    def test_retexture_adopts_split_result_materials_and_uv_layers(self):
        expected = {}
        faces = {}

        def retexture(copy):
            copy.data.materials.clear()
            for name in ("Result A", "Result B"):
                copy.data.materials.append(bpy.data.materials.new(name))
            for polygon in copy.data.polygons:
                polygon.material_index = 1 if polygon.index < 3 else 0
                faces[_rounded(polygon.center)] = ("Result A", "Result B")[polygon.material_index]
            expected["Source UV"] = self.islands(copy)
            detail = copy.data.uv_layers.new(name="Detail UV")
            for index, item in enumerate(detail.data):
                item.uv = (0.75, index / 30)
            expected["Detail UV"] = _uvs(copy.data, detail)

        self.result(retexture)
        result = self.apply(policy="RETEXTURE", result_to_source=self.mapping)
        self.assertEqual(result.policy, "RETEXTURE")
        self.assert_geometry_kept()
        data = self.source.data
        for polygon in data.polygons:
            name = data.materials[polygon.material_index].name
            self.assertTrue(name.startswith(faces[_rounded(polygon.center)]), name)
        self.assertEqual(len(data.uv_layers), 2)
        # glTF does not keep UV names; match each imported layer by its values.
        for layer in data.uv_layers:
            values = _uvs(data, layer)
            name = min(
                expected,
                key=lambda name, values=values: sum(
                    abs(a - b)
                    for key, uv in expected[name].items()
                    for a, b in zip(values[key], uv, strict=True)
                ),
            )
            self.assert_uvs(layer, expected.pop(name))
        self.assertFalse(expected)

    def fit(self):
        rows = [tuple(tuple(row) for row in matrix) for matrix in (self.mapping, Matrix())]
        return self.mesh.FitRequest((("WORLD", rows[0]), ("LOCAL", rows[1])))

    @staticmethod
    def regime(copy, *, bake, normalize):
        """Mimic provider coordinates: baked or dropped node transform, then normalized."""
        if bake:
            copy.data.transform(copy.matrix_world)
        copy.parent = None
        copy.matrix_world = Matrix()
        if normalize:
            low = [min(v.co[axis] for v in copy.data.vertices) for axis in range(3)]
            high = [max(v.co[axis] for v in copy.data.vertices) for axis in range(3)]
            scale = normalize / max(b - a for a, b in zip(low, high, strict=True))
            centre = [(a + b) / 2 for a, b in zip(low, high, strict=True)]
            copy.data.transform(Matrix.Scale(scale, 4) @ Matrix.Translation([-c for c in centre]))

    def test_fit_verifies_normalized_and_rescaled_provider_coordinates(self):
        for bake, normalize, base in (
            (True, 1.0, "WORLD"),
            (True, None, "WORLD"),
            (False, 2.0, "LOCAL"),
        ):
            with self.subTest(bake=bake, normalize=normalize):
                expected = {}

                def change(copy, bake=bake, normalize=normalize, expected=expected):
                    expected.update(self.islands(copy))
                    self.regime(copy, bake=bake, normalize=normalize)
                    if normalize is None:
                        # World coordinates in centimetres.
                        copy.data.transform(Matrix.Scale(100, 4))

                self.result(change)
                strict = self.mapping if base == "WORLD" else Matrix()
                self.assert_unchanged(self.model._snapshot(), "differs", policy="UV")
                result = self.apply(policy="UV", result_to_source=self.fit())
                self.assertEqual(result.fitted_from, base)
                self.assert_geometry_kept()
                self.assert_uvs(self.source.data.uv_layers.active, expected)
                self.assertNotEqual(Matrix(result.mapping), strict)
                self.recapture()

    def test_strict_world_accepts_baked_world_vertices(self):
        expected = {}

        def change(copy):
            expected.update(self.islands(copy))
            self.regime(copy, bake=True, normalize=None)

        self.result(change)
        result = self.apply(policy="UV", result_to_source=self.mapping)
        self.assertIsNone(result.fitted_from)
        self.assert_uvs(self.source.data.uv_layers.active, expected)

    def test_fit_fails_closed_when_both_bases_fit_differently(self):
        self.source.parent = None
        self.source.matrix_basis = Matrix.Rotation(math.pi / 2, 4, "Z")
        mesh = bmesh.new()
        mesh.from_mesh(self.source.data)
        mesh.faces.ensure_lookup_table()
        bmesh.ops.delete(mesh, geom=list(mesh.faces[6].verts), context="VERTS")
        mesh.to_mesh(self.source.data)
        mesh.free()
        bpy.context.view_layer.update()
        self.recapture()
        self.result(lambda copy: self.regime(copy, bake=True, normalize=1.0))
        # A cube rotated a quarter turn fits both bases with different corners.
        self.assert_unchanged(
            self.model._snapshot(), "several ways", policy="UV", result_to_source=self.fit()
        )
        self.apply(policy="UV", result_to_source=self.mapping @ Matrix.Scale(2, 4))

    def test_fit_refuses_a_remesh_of_another_surface(self):
        # The saved GLB is still the setUp triangle, not this cube and pentagon.
        self.assert_unchanged(
            self.model._snapshot(),
            "REMESH result does not match the source surface after fitting",
            policy="REMESH",
            result_to_source=self.fit(),
        )

    def split(self, copy, materials=None):
        """Return the copy as two result meshes, one per source material."""
        other = copy.copy()
        other.data = copy.data.copy()
        self.scene.collection.objects.link(other)
        for obj, keep in ((copy, 0), (other, 1)):
            mesh = bmesh.new()
            mesh.from_mesh(obj.data)
            bmesh.ops.delete(
                mesh, geom=[f for f in mesh.faces if f.material_index != keep], context="FACES"
            )
            mesh.to_mesh(obj.data)
            mesh.free()
        if materials:
            # Each mesh's faces use its first slot; shared slots must merge once.
            for obj, names in zip((copy, other), materials, strict=True):
                obj.data.materials.clear()
                for name in names:
                    material = bpy.data.materials.get(name) or bpy.data.materials.new(name)
                    obj.data.materials.append(material)
                for polygon in obj.data.polygons:
                    polygon.material_index = 0
        return [copy, other]

    def test_several_result_meshes_form_one_surface(self):
        expected = {}

        def change(copy):
            expected.update(self.islands(copy))
            return self.split(copy)

        self.result(change)
        self.apply(policy="UV", result_to_source=self.fit())
        self.assert_geometry_kept()
        self.assert_uvs(self.source.data.uv_layers.active, expected)

    def test_retexture_merges_materials_from_several_result_meshes(self):
        def change(copy):
            self.islands(copy)
            return self.split(copy, materials=(("Result A",), ("Result B", "Result A")))

        self.result(change)
        self.apply(policy="RETEXTURE", result_to_source=self.mapping)
        data = self.source.data
        names = [material.name.split(".")[0] for material in data.materials]
        self.assertEqual(names, ["Result A", "Result B"])
        for polygon in data.polygons:
            # Source faces with material 0 went to the first mesh, 1 to the second.
            self.assertEqual(polygon.material_index, polygon.index % 2)

    def test_session_applies_a_matched_uv_result_once(self):
        expected = {}
        self.result(lambda copy: expected.update(self.islands(copy)))
        record = self.ready_session()
        applied = self.deliver(self.verify(record), policy="UV", result_to_source=self.mapping)
        self.assertEqual(applied.record.state, self.storage.JobState.APPLIED)
        self.assert_uvs(self.source.data.uv_layers.active, expected)

    ready_session = MeshResultTests.ready_session
    verify = MeshResultTests.verify
    deliver = MeshResultTests.deliver

    def test_changed_geometry_fails_closed_with_a_reason(self):
        def moved(copy):
            copy.data.vertices[0].co.x += 0.01

        def extra(copy):
            mesh = bmesh.new()
            mesh.from_mesh(copy.data)
            corners = {_rounded(vertex.co): vertex for vertex in mesh.verts}
            mesh.faces.new([corners[(-1, -1, -1)], corners[(1, 1, -1)], corners[(1, 1, 1)]])
            mesh.to_mesh(copy.data)
            mesh.free()

        def missing(copy):
            mesh = bmesh.new()
            mesh.from_mesh(copy.data)
            mesh.faces.ensure_lookup_table()
            bmesh.ops.delete(mesh, geom=[mesh.faces[0]], context="FACES_ONLY")
            mesh.to_mesh(copy.data)
            mesh.free()

        def triangulated(copy):
            mesh = bmesh.new()
            mesh.from_mesh(copy.data)
            mesh.faces.ensure_lookup_table()
            bmesh.ops.triangulate(mesh, faces=[mesh.faces[0]])
            mesh.to_mesh(copy.data)
            mesh.free()
            return copy

        def inner_seam(copy):
            triangulated(copy)
            self.islands(copy)

        def inner_material(copy):
            triangulated(copy)
            first = next(p for p in copy.data.polygons if len(p.vertices) == 3)
            first.material_index = 1 - first.material_index

        cases = (
            ("UV", moved, "differs from the source at"),
            ("RETEXTURE", moved, "differs from the source at"),
            ("UV", extra, "1 face outside any single source face"),
            ("UV", missing, "missing 1 source face"),
            ("UV", inner_seam, "splits UV coordinates"),
            ("RETEXTURE", inner_material, "several materials inside 1 source face"),
        )
        for policy, change, reason in cases:
            with self.subTest(policy=policy, change=change.__name__):
                self.result(change)
                self.assert_unchanged(self.model._snapshot(), reason, policy=policy)

    def test_coincident_duplicate_source_faces_are_ambiguous(self):
        mesh = bmesh.new()
        mesh.from_mesh(self.source.data)
        mesh.faces.ensure_lookup_table()
        bmesh.ops.duplicate(mesh, geom=[mesh.faces[6]])
        mesh.to_mesh(self.source.data)
        mesh.free()
        self.source.data.update()
        self.recapture()
        self.result(lambda copy: None)
        self.assert_unchanged(self.model._snapshot(), "ambiguous", policy="UV")


class MatchedRigTests(unittest.TestCase):
    """A returned skin on an exported, triangulated copy of a transformed source."""

    setUp = MatchedResultTests.setUp
    tearDown = MeshResultTests.tearDown
    apply = MeshResultTests.apply
    unit = MeshResultTests.unit
    recapture = MatchedResultTests.recapture
    result = MatchedResultTests.result
    assert_unchanged = MatchedResultTests.assert_unchanged
    assert_geometry_kept = MatchedResultTests.assert_geometry_kept

    def rig(self, copy, weights, move=None):
        world = self.source.matrix_world.copy()
        copy.parent = None
        copy.matrix_world = world
        armature = bpy.data.objects.new("Returned rig", bpy.data.armatures.new("Returned rig"))
        self.scene.collection.objects.link(armature)
        armature.location = world.translation
        with bpy.context.temp_override(active_object=armature, object=armature):
            bpy.context.view_layer.objects.active = armature
            bpy.ops.object.mode_set(mode="EDIT")
            root = armature.data.edit_bones.new("Root")
            root.head, root.tail = (0, 0, 0), (0, 0, 1)
            tip = armature.data.edit_bones.new("Tip")
            tip.head, tip.tail, tip.parent = (0, 0, 1), (0, 0, 2), root
            bpy.ops.object.mode_set(mode="OBJECT")
        bpy.context.view_layer.update()
        copy.parent = armature
        copy.matrix_world = world
        groups = [copy.vertex_groups.new(name=name) for name in ("Root", "Tip")]
        for vertex in copy.data.vertices:
            share = (vertex.co.x + 1) / 5
            groups[0].add([vertex.index], 1 - share, "REPLACE")
            groups[1].add([vertex.index], share, "REPLACE")
            # Files omit zero weights.
            weights[_rounded(vertex.co)] = {
                name: weight for name, weight in (("Root", 1 - share), ("Tip", share)) if weight > 0
            }
        copy.modifiers.new("Armature", "ARMATURE").object = armature
        if move:
            move(copy)
        return [copy, armature]

    def test_rig_attaches_triangulated_split_result_weights(self):
        weights = {}
        self.result(lambda copy: self.rig(copy, weights))
        material = list(self.source.data.materials)
        result = self.apply(policy="RIG", result_to_source=self.mapping)
        self.assertEqual(result.policy, "RIG")
        self.assert_geometry_kept()
        self.assertEqual(list(self.source.data.materials), material)
        self.assert_rest_pose()
        self.assertEqual(self.source.modifiers[0].object, result.rig)
        names = [group.name for group in self.source.vertex_groups]
        for vertex in self.source.data.vertices:
            actual = {names[group.group]: group.weight for group in vertex.groups}
            expected = weights[_rounded(vertex.co)]
            self.assertEqual(actual.keys(), expected.keys())
            for name, weight in expected.items():
                self.assertAlmostEqual(actual[name], weight, places=4)

    def test_rig_with_changed_geometry_fails_closed(self):
        def move(copy):
            copy.data.vertices[2].co.z += 0.05

        self.result(lambda copy: self.rig(copy, {}, move))
        self.assert_unchanged(self.model._snapshot(), "differs from the source at", policy="RIG")
        self.assertFalse(self.source.modifiers)
        self.assertFalse(self.source.vertex_groups)

    fit = MatchedResultTests.fit

    def assert_rest_pose(self):
        """At rest, the attached rig must leave every source vertex where it was."""
        self.scene.frame_set(0)
        bpy.context.view_layer.update()
        evaluated = self.source.evaluated_get(bpy.context.evaluated_depsgraph_get()).data
        for vertex, position in zip(evaluated.vertices, self.geometry, strict=True):
            for a, b in zip(vertex.co, position, strict=True):
                self.assertAlmostEqual(a, b, places=3)

    def test_rig_fit_scales_the_rig_group_onto_a_normalized_skin(self):
        weights = {}

        def normalized(copy):
            objects = self.rig(copy, weights)
            # A provider-style rig: the whole skinned character at half size, moved.
            armature = objects[1]
            armature.matrix_world = (
                Matrix.Translation((5, 0, -2)) @ Matrix.Scale(0.5, 4) @ armature.matrix_world
            )
            return objects

        self.result(normalized)
        self.assert_unchanged(self.model._snapshot(), "differs", policy="RIG")
        result = self.apply(policy="RIG", result_to_source=self.fit())
        self.assertEqual(result.fitted_from, "WORLD")
        fit = Matrix(result.mapping) @ self.mapping.inverted()
        self.assertAlmostEqual(fit.to_scale().x, 2, places=4)
        self.assert_geometry_kept()
        self.assert_rest_pose()

    def test_rig_refuses_an_unskinned_mesh_beside_the_skin_with_a_reason(self):
        weights = {}

        def helper(copy):
            objects = self.rig(copy, weights)
            extra = bpy.data.objects.new("Accessory", bpy.data.meshes.new("Accessory"))
            extra.data.from_pydata([(0, 0, 0), (0.1, 0, 0), (0, 0.1, 0)], [], [(0, 1, 2)])
            self.scene.collection.objects.link(extra)
            extra.parent = objects[1]
            return [*objects, extra]

        self.result(helper)
        self.assert_unchanged(self.model._snapshot(), "does not skin", policy="RIG")
        self.assertFalse(self.source.modifiers)

    def test_rig_replaces_an_existing_skin_from_a_normalized_triangulated_result(self):
        from helpers import skin_to_new_rig

        old_rig = skin_to_new_rig(self.scene, self.source, parent=False)
        old_state = _rig_state(old_rig)
        self.recapture()
        self.assertIsNotNone(self.target.skin)
        weights = {}

        def normalized(copy):
            # The upload carries no old skin; the provider returns its own at half size.
            copy.modifiers.clear()
            copy.vertex_groups.clear()
            objects = self.rig(copy, weights)
            armature = objects[1]
            armature.matrix_world = (
                Matrix.Translation((5, 0, -2)) @ Matrix.Scale(0.5, 4) @ armature.matrix_world
            )
            return objects

        self.result(normalized)
        result = self.apply(policy="RIG", result_to_source=self.fit())
        self.assertEqual(result.fitted_from, "WORLD")
        self.assert_geometry_kept()
        self.assertEqual([m.object for m in self.source.modifiers], [result.rig])
        self.assertEqual({g.name for g in self.source.vertex_groups}, {"Root", "Tip"})
        self.assertEqual(_rig_state(old_rig), old_state)
        self.assertEqual(result.original.modifiers[0].object, old_rig)
        self.assert_rest_pose()


def assert_points(case, actual, expected, tolerance=1e-3):
    """Every expected point has an actual one within `tolerance`, and the reverse."""
    from mathutils import kdtree

    for left, right in ((actual, expected), (expected, actual)):
        tree = kdtree.KDTree(len(left))
        for index, point in enumerate(left):
            tree.insert(point, index)
        tree.balance()
        for point in right:
            case.assertLess(tree.find(point)[2], tolerance, tuple(point))


class FormatResultTests(unittest.TestCase):
    """FBX, OBJ and glTF results, exported with Blender's own exporters, applied in place."""

    apply = MeshResultTests.apply
    unit = MeshResultTests.unit
    recapture = MatchedResultTests.recapture
    islands = staticmethod(MatchedResultTests.islands)
    assert_uvs = MatchedResultTests.assert_uvs
    assert_geometry_kept = MatchedResultTests.assert_geometry_kept
    fit = MatchedResultTests.fit

    def setUp(self):
        model = submodule("blender.model_application")
        self.initial = model._snapshot(model._PACKAGE_TRACKED)
        MatchedResultTests.setUp(self)
        self.formats = submodule("core.scene.model_formats")
        # The fixture source exists; every assertion compares against this.
        self.before = self.model._snapshot(self.model._PACKAGE_TRACKED)
        self.items = []

    def tearDown(self):
        if self.session is not None:
            self.session.shutdown()
        bpy.context.window.scene = self.previous
        self.model._remove_new_data(self.initial, self.model._PACKAGE_DATA)

    def exported(self, change, fmt, **options):
        """Export an edited copy of the source at its world transform; return the directory."""
        scratch = self.model._snapshot(self.model._PACKAGE_TRACKED)
        self.directory = directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        world = self.source.matrix_world.copy()
        copy = self.source.copy()
        copy.data = self.source.data.copy()
        self.scene.collection.objects.link(copy)
        # Exporters write world positions only for objects whose parents they export.
        copy.parent = None
        copy.matrix_world = world
        objects = change(copy) or [copy]
        bpy.context.view_layer.update()
        layer = bpy.context.view_layer
        for obj in self.scene.objects:
            obj.select_set(obj in objects)
        layer.objects.active = objects[0]
        path = directory / f"result.{fmt}"
        if fmt == "glb":
            self.export.export_glb(bpy.context, objects, str(path))
        elif fmt == "gltf":
            bpy.ops.export_scene.gltf(
                filepath=str(path),
                export_format="GLTF_SEPARATE",
                use_selection=True,
                use_active_scene=True,
                **options,
            )
        elif fmt == "fbx":
            self.assertEqual(
                bpy.ops.export_scene.fbx(
                    filepath=str(path),
                    use_selection=True,
                    add_leaf_bones=False,
                    path_mode="COPY",
                    embed_textures=True,
                    **{"bake_anim": False, **options},
                ),
                {"FINISHED"},
            )
        else:
            self.assertEqual(
                bpy.ops.wm.obj_export(filepath=str(path), export_selected_objects=True, **options),
                {"FINISHED"},
            )
        # Remove the exported objects and everything made for them.
        self.model._remove_new_data(scratch, self.model._PACKAGE_DATA)
        for obj in self.scene.objects:
            obj.select_set(obj == self.source)
        layer.objects.active = self.source
        layer.update()
        self.recapture()
        return directory

    def save(self, directory, files):
        """Save exported files as one job's results: (asset ID, file, media type, role)."""
        for _, path in self.items:
            path.unlink()
        self.items = []
        for asset_id, name, media_type, role in files:
            body = (directory / name).read_bytes()
            path = self.root / f"{asset_id}.bin"
            path.write_bytes(body)
            digest = hashlib.sha256(body).hexdigest()
            self.items.append(
                (
                    self.storage.StoredResult(
                        self.storage.ResultAsset(
                            asset_id, path.name, media_type, len(body), texture_role=role
                        ),
                        self.transfers.DownloadedResult(path.name, len(body), digest),
                    ),
                    path,
                )
            )
        self.saved = {path: path.read_bytes() for _, path in self.items}

    def fbx(self, change, **options):
        self.save(
            self.exported(change, "fbx", **options),
            (("result-fbx", "result.fbx", "model/x-fbx", None),),
        )

    def obj(self, change, *, texture=False, **options):
        directory = self.exported(change, "obj", **options)
        files = [
            ("result-obj", "result.obj", "model/obj", None),
            ("result-mtl", "result.mtl", "model/mtl", None),
        ]
        if texture:
            files.append(("result-albedo", "albedo.png", "image/png", "albedo"))
        self.save(directory, files)

    def textured(self, copy, expected):
        """New UVs and one new material reading an albedo map saved beside the export."""
        expected.update(self.islands(copy))
        image = bpy.data.images.new("albedo", width=4, height=4)
        image.pixels[:] = [0.25, 0.5, 0.75, 1.0] * 16
        image.file_format = "PNG"
        image.filepath_raw = str(self.directory / "albedo.png")
        image.save()
        material = bpy.data.materials.new("Result paint")
        material.use_nodes = True
        node = material.node_tree.nodes.new("ShaderNodeTexImage")
        node.image = image
        principled = material.node_tree.nodes["Principled BSDF"]
        material.node_tree.links.new(node.outputs["Color"], principled.inputs["Base Color"])
        copy.data.materials.clear()
        copy.data.materials.append(material)
        for polygon in copy.data.polygons:
            polygon.material_index = 0

    def assert_unchanged(self, reason, **kwargs):
        before = self.model._snapshot(self.model._PACKAGE_TRACKED)
        with self.assertRaises(self.module.MeshResultApplicationError) as raised:
            self.apply(**{"result_to_source": self.fit(), **kwargs})
        self.assertIn(reason, raised.exception.reason or str(raised.exception))
        self.assertEqual(self.model._snapshot(self.model._PACKAGE_TRACKED), before)
        self.mesh.validate_target(self.target)
        self.assertEqual({path: path.read_bytes() for _, path in self.items}, self.saved)
        # Only the saved files remain; the private snapshot was removed.
        self.assertEqual(set(self.root.iterdir()), {self.path, *self.saved})

    def assert_only_new(self, result, **kinds):
        """Only the replacement data and the Keep original copy remain after success."""
        after = self.model._snapshot(self.model._PACKAGE_TRACKED)
        self.assertEqual(after["objects"] - self.before["objects"], {result.original})
        self.assertEqual(after["scenes"], self.before["scenes"])
        for name in ("actions", "curves", "textures", "armatures", "collections"):
            self.assertEqual(after[name], self.before[name], name)
        for name in ("materials", "images"):
            self.assertEqual(len(after[name] - self.before[name]), kinds.get(name, 0), name)
        self.assertEqual(set(self.root.iterdir()), {self.path, *self.saved})

    def test_obj_and_glb_of_one_mesh_import_at_the_same_scene_positions(self):
        def positions(fmt, files):
            self.save(self.exported(lambda copy: None, fmt), files)
            unit, members = self.unit()
            snapshot = self.model.prepare_snapshot(unit, members)
            self.addCleanup(snapshot.cleanup)
            self.model.use_snapshot(snapshot)
            before = self.model._snapshot(self.model._PACKAGE_TRACKED)
            with self.model.staged_snapshot(snapshot, before) as (_, objects):
                points = [
                    obj.matrix_world @ vertex.co
                    for obj in objects
                    if obj.type == "MESH"
                    for vertex in obj.data.vertices
                ]
            self.model._remove_new_data(before, self.model._PACKAGE_DATA)
            return points

        world = sorted(
            {_rounded(self.source.matrix_world @ v.co) for v in self.source.data.vertices}
        )
        glb = positions("glb", (("result-glb", "result.glb", "model/gltf-binary", None),))
        obj = positions(
            "obj",
            (
                ("result-obj", "result.obj", "model/obj", None),
                ("result-mtl", "result.mtl", "model/mtl", None),
            ),
        )
        # Float32 positions far from the scene origin: compare within a millimetre.
        assert_points(self, glb, world)
        assert_points(self, obj, world)

    def test_uv_from_a_triangulated_rescaled_fbx_fits_a_transformed_source(self):
        expected = {}
        self.fbx(
            lambda copy: expected.update(self.islands(copy)), use_triangles=True, global_scale=2.0
        )
        (unit, _) = self.unit()
        self.assertEqual(unit.format, self.formats.ModelFormat.FBX)
        materials = list(self.source.data.materials)
        result = self.apply(policy="UV", result_to_source=self.fit())
        self.assertEqual((result.policy, result.fitted_from), ("UV", "WORLD"))
        self.assertAlmostEqual(
            (Matrix(result.mapping) @ self.mapping.inverted()).to_scale().x, 0.5, places=4
        )
        self.assert_geometry_kept()
        self.assertEqual(list(self.source.data.materials), materials)
        self.assertEqual(self.source.data.uv_layers.active.name, "Source UV")
        self.assert_uvs(self.source.data.uv_layers.active, expected)
        self.assert_only_new(result)

    def test_uv_from_a_rescaled_obj_with_its_mtl_fits_a_transformed_source(self):
        expected = {}
        self.obj(lambda copy: expected.update(self.islands(copy)), global_scale=0.5)
        result = self.apply(policy="UV", result_to_source=self.fit())
        self.assertEqual((result.policy, result.fitted_from), ("UV", "WORLD"))
        self.assert_geometry_kept()
        self.assert_uvs(self.source.data.uv_layers.active, expected)
        # The OBJ's own materials were only read, never adopted.
        self.assert_only_new(result)

    def test_uv_from_a_json_gltf_with_its_buffer_fits_a_transformed_source(self):
        expected = {}
        directory = self.exported(
            lambda copy: expected.update(self.islands(copy)), "gltf", export_materials="NONE"
        )
        document = json.loads((directory / "result.gltf").read_text())
        (buffer,) = document["buffers"]
        (directory / "result-buffer.bin").write_bytes((directory / buffer["uri"]).read_bytes())
        buffer["uri"] = "result-buffer.bin"
        (directory / "result.gltf").write_text(json.dumps(document))
        self.save(
            directory,
            (
                ("result-gltf", "result.gltf", "model/gltf+json", None),
                ("result-buffer", "result-buffer.bin", "application/octet-stream", None),
            ),
        )
        result = self.apply(policy="UV", result_to_source=self.fit())
        self.assertEqual(result.fitted_from, "WORLD")
        self.assert_uvs(self.source.data.uv_layers.active, expected)
        self.assert_only_new(result)

    def test_retexture_from_an_fbx_with_an_embedded_map(self):
        expected = {}
        self.fbx(lambda copy: self.textured(copy, expected))
        result = self.apply(policy="RETEXTURE", result_to_source=self.fit())
        self.assertEqual(result.policy, "RETEXTURE")
        self.assert_geometry_kept()
        self.assert_retextured(expected)
        self.assert_only_new(result, materials=1, images=1)

    def test_retexture_from_an_obj_with_its_mtl_and_albedo_map(self):
        expected = {}
        self.obj(lambda copy: self.textured(copy, expected), texture=True)
        result = self.apply(policy="RETEXTURE", result_to_source=self.fit())
        self.assert_geometry_kept()
        self.assert_retextured(expected)
        self.assert_only_new(result, materials=1, images=1)

    def assert_retextured(self, expected):
        data = self.source.data
        (material,) = data.materials
        # The OBJ exporter writes spaces in material names as underscores.
        self.assertTrue(material.name.replace("_", " ").startswith("Result paint"), material.name)
        (image,) = [n.image for n in material.node_tree.nodes if n.type == "TEX_IMAGE"]
        self.assertTrue(image.packed_file and image.filepath == "")
        self.assertFalse(image.colorspace_settings.is_data)
        self.assertEqual({polygon.material_index for polygon in data.polygons}, {0})
        (layer,) = data.uv_layers
        self.assert_uvs(layer, expected)

    def test_remesh_from_a_normalized_fbx_fits_and_verifies_its_bounds(self):
        def retopology(copy):
            # A provider remesh: new tessellation, scene positions baked, unit size.
            mesh = bmesh.new()
            mesh.from_mesh(copy.data)
            bmesh.ops.subdivide_edges(mesh, edges=mesh.edges[:], cuts=1, use_grid_fill=True)
            bmesh.ops.triangulate(mesh, faces=mesh.faces[:])
            mesh.to_mesh(copy.data)
            mesh.free()
            MatchedResultTests.regime(copy, bake=True, normalize=1.0)

        self.fbx(retopology)
        (unit, _) = self.unit()
        self.assertEqual(unit.format, self.formats.ModelFormat.FBX)
        expected = _bounds(self.geometry)
        result = self.apply(policy="REMESH", result_to_source=self.fit())
        self.assertEqual((result.fitted_from, result.joined_meshes), ("WORLD", 1))
        worst, beyond = result.fit_residual
        self.assertLess(worst, 1e-3)
        self.assertEqual(beyond, 0)
        low, high = _bounds(v.co for v in self.source.data.vertices)
        for a, b in zip(low + high, expected[0] + expected[1], strict=True):
            self.assertAlmostEqual(a, b, delta=1e-3)

    def test_remesh_from_an_fbx_under_a_centimetre_empty(self):
        expected = []

        def centimetres(copy):
            # A provider FBX in centimetres: a 0.01-scale Empty over the mesh in cm.
            mesh = bmesh.new()
            bmesh.ops.create_icosphere(mesh, subdivisions=2, radius=1.5)
            mesh.to_mesh(copy.data)
            mesh.free()
            copy.data.materials.clear()
            root = bpy.data.objects.new("Centimetres", None)
            self.scene.collection.objects.link(root)
            root.scale = (0.01, 0.01, 0.01)
            world = copy.matrix_world.copy()
            copy.parent = root
            copy.matrix_world = world
            copy.data.transform(Matrix.Scale(100, 4))
            copy.scale = copy.scale / 100
            bpy.context.view_layer.update()
            expected.extend(copy.matrix_world @ vertex.co for vertex in copy.data.vertices)
            return [copy, root]

        self.fbx(centimetres)
        unit, files = self.unit()
        snapshot = self.model.prepare_snapshot(unit, files)
        self.addCleanup(snapshot.cleanup)
        self.model.use_snapshot(snapshot)
        staged = self.model._snapshot(self.model._PACKAGE_TRACKED)
        with self.model.staged_snapshot(snapshot, staged) as (_, objects):
            (empty,) = [obj for obj in objects if obj.type == "EMPTY"]
            self.assertAlmostEqual(empty.matrix_world.to_scale().x, 0.01, places=6)
        self.model._remove_new_data(staged, self.model._PACKAGE_DATA)
        snapshot.cleanup()
        original = self.source.data
        result = self.apply(policy="REMESH", result_to_source=self.mapping)
        self.assertEqual(result.original.data, original)
        self.assertEqual(len(self.source.data.vertices), len(expected))
        world = self.source.matrix_world
        assert_points(self, [world @ vertex.co for vertex in self.source.data.vertices], expected)
        self.assertEqual(self.source.parent.name, "Matched parent")
        self.assert_only_new(result)

    def test_fbx_failures_roll_back_every_imported_datablock(self):
        def moved(copy):
            self.textured(copy, {})
            copy.data.vertices[2].co.z += 0.05

        self.fbx(moved)
        self.assert_unchanged("differs", policy="UV")
        self.assert_unchanged("differs", policy="RETEXTURE")
        # REMESH joins several meshes; a variant beside the remesh fails its fit.
        self.fbx(lambda copy: [copy, self.duplicate(copy)])
        self.assert_unchanged("does not match the source surface after fitting", policy="REMESH")

    def test_obj_failures_roll_back_every_imported_datablock(self):
        def moved(copy):
            self.textured(copy, {})
            copy.data.vertices[2].co.z += 0.05

        self.obj(moved, texture=True)
        self.assert_unchanged("differs", policy="RETEXTURE")
        self.obj(lambda copy: [copy, self.duplicate(copy)])
        self.assert_unchanged("does not match the source surface after fitting", policy="REMESH")

    def duplicate(self, copy):
        other = copy.copy()
        other.data = copy.data.copy()
        other.name = "Result variant"
        self.scene.collection.objects.link(other)
        other.location.x += 10
        return other

    def test_static_fbx_policies_leave_its_clips_out(self):
        def animated(copy):
            expected.update(self.islands(copy))
            copy.keyframe_insert("location", frame=1)
            copy.location.x += 3
            copy.keyframe_insert("location", frame=10)
            copy.location.x -= 3

        expected = {}
        self.fbx(animated, bake_anim=True)
        actions = set(bpy.data.actions)
        result = self.apply(policy="UV", result_to_source=self.fit())
        self.assert_uvs(self.source.data.uv_layers.active, expected)
        self.assertEqual(set(bpy.data.actions), actions)
        self.assert_only_new(result)

    def test_fbx_and_obj_need_a_window_and_stop_before_a_snapshot(self):
        for fmt, export in (("FBX", self.fbx), ("OBJ", self.obj)):
            with self.subTest(fmt=fmt):
                export(lambda copy: None)
                with bpy.context.temp_override(
                    window=None, scene=self.scene, view_layer=self.scene.view_layers[0]
                ):
                    with self.assertRaises(self.model.ModelPreflightError) as raised:
                        self.apply(policy="UV", result_to_source=self.fit())
                self.assertIn(f"{fmt} import requires a Blender window", str(raised.exception))
                self.assertEqual(self.model._snapshot(self.model._PACKAGE_TRACKED), self.before)
                self.assertEqual(set(self.root.iterdir()), {self.path, *self.saved})

    def test_splat_and_ply_units_are_refused_before_a_snapshot(self):
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (directory / "splats").write_bytes(b"NGSP")
        for key, media_type in (("splats", "model/spz"), ("points", "model/ply")):
            with self.subTest(media_type=media_type):
                self.save(directory, ((key, "splats", media_type, None),))
                unit, files = self.unit()
                self.assertFalse(self.module.applicable(unit))
                with self.assertRaises(self.model.ModelPreflightError):
                    self.apply(policy="REMESH", result_to_source=self.mapping)
                self.assertEqual(self.model._snapshot(self.model._PACKAGE_TRACKED), self.before)
                self.mesh.validate_target(self.target)

    ready_session = MeshResultTests.ready_session
    verify = MeshResultTests.verify
    deliver = MeshResultTests.deliver

    def test_session_claims_every_obj_member_and_reuses_them_for_another_edit(self):
        expected = {}
        self.obj(lambda copy: self.textured(copy, expected), texture=True)
        record = self.ready_session()
        members = ("result-obj", "result-mtl", "result-albedo")
        with self.assertRaises(self.session_module.OriginUnavailable):
            # A unit's members are not units of their own.
            self.deliver(self.verify(record), asset_id="result-mtl")
        self.assertEqual(self.store.get("edit"), record)
        first = self.deliver(
            self.verify(record),
            asset_id="result-obj",
            policy="RETEXTURE",
            result_to_source=self.fit(),
        )
        self.assertEqual(first.record.state, self.storage.JobState.APPLIED)
        self.assert_retextured(expected)
        # A completed job's reuse claim names every member read, unit key first.
        self.target = self.mesh.capture_target(self.scene, self.source)
        self.origin = self.session.capture(self.scene, self.source)
        again = self.deliver(
            self.verify(first.record),
            asset_id="result-obj",
            policy="UV",
            result_to_source=self.fit(),
        )
        local = again.record.local_applications[-1]
        self.assertEqual((local.asset_ids, local.state.value), (members, "applied"))
        self.assertEqual(again.record.intent, first.record.intent)

    def test_session_refuses_a_splat_unit_and_a_changed_member_before_a_claim(self):
        directory = self.exported(lambda copy: None, "fbx")
        (directory / "splats").write_bytes(b"NGSP" + bytes(60))
        self.save(
            directory,
            (
                ("result-fbx", "result.fbx", "model/x-fbx", None),
                ("splats", "splats", "model/spz", None),
            ),
        )
        record = self.ready_session()
        with self.assertRaises(self.session_module.OriginUnavailable):
            self.deliver(self.verify(record), asset_id="splats")
        self.assertEqual(self.store.get("edit"), record)
        completion = self.verify(record)
        # The download changes after verification: the preflight stops before a claim.
        downloads = self.session._coordinator._results._directory(record)
        saved = downloads / self.items[0][0].receipt.name
        saved.write_bytes(saved.read_bytes() + b"changed")
        with self.assertRaises(self.model.ModelPreflightError):
            self.deliver(
                completion, asset_id="result-fbx", policy="UV", result_to_source=self.fit()
            )
        self.assertEqual(self.store.get("edit"), record)
        self.assertEqual(self.model._snapshot(self.model._PACKAGE_TRACKED), self.before)
        self.mesh.validate_target(self.target)

    def test_rig_from_an_fbx_attaches_its_weights_and_rig(self):
        weights = {}
        self.fbx(lambda copy: MatchedRigTests.rig(self, copy, weights))
        result = self.apply(policy="RIG", result_to_source=self.fit())
        self.assertEqual(result.policy, "RIG")
        self.assert_geometry_kept()
        self.assertEqual(self.source.modifiers[0].object, result.rig)
        self.assertEqual({bone.name for bone in result.rig.data.bones}, {"Root", "Tip"})
        names = [group.name for group in self.source.vertex_groups]
        for vertex in self.source.data.vertices:
            actual = {names[group.group]: group.weight for group in vertex.groups}
            expected = weights[_rounded(vertex.co)]
            self.assertEqual(actual.keys(), expected.keys())
            for name, weight in expected.items():
                self.assertAlmostEqual(actual[name], weight, places=4)
        MatchedRigTests.assert_rest_pose(self)
        self.assertFalse(result.frame_rate_mismatch)

    def test_rig_from_an_fbx_at_another_frame_rate_reports_it(self):
        def animated(copy):
            objects = MatchedRigTests.rig(self, copy, {})
            tip = objects[1].pose.bones["Tip"]
            tip.keyframe_insert("rotation_quaternion", frame=1)
            tip.rotation_quaternion = (0.9, 0.1, 0, 0)
            tip.keyframe_insert("rotation_quaternion", frame=10)
            tip.rotation_quaternion = (1, 0, 0, 0)
            return objects

        # Exported from this scene at 30 fps, then applied at 24 fps.
        self.scene.render.fps = 30
        self.fbx(animated, bake_anim=True)
        self.scene.render.fps = 24
        result = self.apply(policy="RIG", result_to_source=self.fit())
        self.assertIsNotNone(result.rig.animation_data.action)
        self.assertTrue(result.frame_rate_mismatch)
        self.assertEqual((self.scene.render.fps, self.scene.render.fps_base), (24, 1.0))


class FbxAnimateTests(unittest.TestCase):
    """Clips exported to FBX by Blender apply to the source's own rig."""

    tearDown = MeshResultTests.tearDown
    apply = MeshResultTests.apply
    unit = MeshResultTests.unit
    use_clips = AnimateResultTests.use_clips
    timing = AnimateResultTests.timing

    def setUp(self):
        AnimateResultTests.setUp(self)
        # Blender's FBX importer connects a bone whose head is on its parent's
        # tail; this source rig was attached from such a file.
        layer = bpy.context.view_layer
        with bpy.context.temp_override(active_object=self.rig, object=self.rig):
            layer.objects.active = self.rig
            bpy.ops.object.mode_set(mode="EDIT")
            for bone in self.rig.data.edit_bones:
                bone.use_connect = bone.parent is not None
            bpy.ops.object.mode_set(mode="OBJECT")
        layer.objects.active = self.source
        layer.update()
        self.target = self.mesh.capture_target(self.scene, self.source)
        self.skin = _skin(self.source, self.mesh)

    def clip_fbx(self, bones, fps=24):
        """Export a character on a chain rig whose Spine bends over one baked FBX clip."""
        from helpers import chain_rig

        names = ("objects", "meshes", "armatures", "scenes", "actions", "collections")
        before = {name: set(getattr(bpy.data, name)) for name in names}
        window = bpy.context.window
        previous = window.scene, window.view_layer
        scene = bpy.data.scenes.new("FBX clip fixture")
        scene.render.fps = fps
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        try:
            window.scene, window.view_layer = scene, scene.view_layers[0]
            rig = chain_rig(scene, "Armature", bones)
            body = bpy.data.objects.new("Body", bpy.data.meshes.new("Body"))
            body.data.from_pydata([(0, 0, 1), (1, 0, 1), (0, 0, 0)], [], [(0, 1, 2)])
            scene.collection.objects.link(body)
            body.parent = rig
            body.vertex_groups.new(name=bones[0][0]).add([0, 1, 2], 1.0, "REPLACE")
            body.modifiers.new("Armature", "ARMATURE").object = rig
            data = rig.animation_data_create()
            data.action = bpy.data.actions.new("Bend")
            spine = rig.pose.bones["Spine"]
            for frame, angle in ((1, 0.0), (25, 0.6)):
                spine.rotation_quaternion = (math.cos(angle / 2), math.sin(angle / 2), 0, 0)
                spine.keyframe_insert("rotation_quaternion", frame=frame)
            spine.rotation_quaternion = (1, 0, 0, 0)
            for obj in (rig, body):
                obj.select_set(True)
            window.view_layer.objects.active = rig
            path = directory / "clip.fbx"
            self.assertEqual(
                bpy.ops.export_scene.fbx(
                    filepath=str(path),
                    use_selection=True,
                    use_active_collection=False,
                    add_leaf_bones=False,
                    bake_anim=True,
                    bake_anim_use_nla_strips=False,
                    bake_anim_use_all_actions=False,
                    bake_anim_force_startend_keying=False,
                ),
                {"FINISHED"},
            )
            return path.read_bytes()
        finally:
            window.scene, window.view_layer = previous
            bpy.data.scenes.remove(scene)
            for name in names:
                values = getattr(bpy.data, name)
                for value in set(values) - before[name]:
                    values.remove(value, do_unlink=True)

    def use_fbx(self, bones, fps=24):
        from helpers import CHAIN

        self.body = self.clip_fbx(bones or CHAIN, fps)
        self.path = self.root / "clip.bin"
        self.path.write_bytes(self.body)
        self.item = self.storage.StoredResult(
            self.storage.ResultAsset("clip", self.path.name, "model/x-fbx", len(self.body)),
            self.transfers.DownloadedResult(
                self.path.name, len(self.body), hashlib.sha256(self.body).hexdigest()
            ),
        )

    def test_fbx_clip_plays_on_the_existing_rig(self):
        self.use_fbx(None)
        objects, mesh = set(bpy.data.objects), self.source.data
        result = self.apply(policy="ANIMATE")
        self.assertIs(result.rig, self.rig)
        self.assertIs(self.source.data, mesh)
        self.assertEqual(set(bpy.data.objects), objects)
        self.assertEqual(_skin(self.source, self.mesh), self.skin)
        self.assertIs(self.rig.animation_data.action, result.clips[0])
        self.scene.frame_set(25)
        bend = self.rig.pose.bones["Spine"].rotation_quaternion.angle
        self.scene.frame_set(1)
        self.assertAlmostEqual(bend, 0.6, places=2)
        self.assertFalse(result.frame_rate_mismatch)

    def test_fbx_clip_at_another_frame_rate_is_reported_without_retiming(self):
        # A 30 fps file in this 24 fps scene: the clip keeps the file's frames.
        self.use_fbx(None, fps=30)
        # A frame range the user set stays too.
        self.scene.frame_start, self.scene.frame_end = 1, 120
        timeline = self.timing()
        result = self.apply(policy="ANIMATE")
        self.assertTrue(result.frame_rate_mismatch)
        self.assertEqual(self.timing(), timeline)
        self.scene.frame_set(25)
        bend = self.rig.pose.bones["Spine"].rotation_quaternion.angle
        self.scene.frame_set(1)
        self.assertAlmostEqual(bend, 0.6, places=2)

    def test_fbx_clip_for_another_rest_pose_is_refused_with_its_reason(self):
        from helpers import CHAIN

        # The same connected bones, but Spine leans sideways at rest.
        lean = {"Spine": ((0, 0, 1.2), (0.3, 0, 1.5)), "Head": ((0.3, 0, 1.5), (0.3, 0.1, 1.8))}
        bones = tuple(
            (name, parent, *lean.get(name, (head, tail))) for name, parent, head, tail in CHAIN
        )
        self.use_fbx(bones)
        objects, actions = set(bpy.data.objects), set(bpy.data.actions)
        with self.assertRaises(self.module.MeshResultApplicationError) as raised:
            self.apply(policy="ANIMATE")
        self.assertIn("rest pose does not match", raised.exception.reason)
        self.assertEqual((set(bpy.data.objects), set(bpy.data.actions)), (objects, actions))
        self.assertEqual(_skin(self.source, self.mesh), self.skin)


def _bounds(points):
    points = [tuple(point) for point in points]
    return (
        [min(point[axis] for point in points) for axis in range(3)],
        [max(point[axis] for point in points) for axis in range(3)],
    )


class PartsAndRemeshTests(unittest.TestCase):
    """Segmented parts split the source; remeshes and remeshed parts fit their bounds."""

    setUp = MatchedResultTests.setUp
    tearDown = MeshResultTests.tearDown
    apply = MeshResultTests.apply
    unit = MeshResultTests.unit
    recapture = MatchedResultTests.recapture
    fit = MatchedResultTests.fit
    assert_unchanged = MatchedResultTests.assert_unchanged

    def copy_source(self):
        copy = self.source.copy()
        copy.data = self.source.data.copy()
        self.scene.collection.objects.link(copy)
        bpy.context.view_layer.update()
        return copy

    def deliver(self, objects):
        """Export provider-like result objects with the plugin's Edit 3D exporter."""
        bpy.context.view_layer.update()
        self.export.export_glb(bpy.context, objects, str(self.path))
        for obj in objects:
            data = obj.data
            bpy.data.objects.remove(obj)
            if data is not None:
                bpy.data.meshes.remove(data)
        bpy.context.view_layer.update()
        self.body = self.path.read_bytes()
        self.item = self.storage.StoredResult(
            self.storage.ResultAsset("mesh", self.path.name, "model/gltf-binary", len(self.body)),
            self.transfers.DownloadedResult(
                self.path.name, len(self.body), hashlib.sha256(self.body).hexdigest()
            ),
        )

    def split(self, copy, owner):
        """Separate a copy into one object per owner value; parts keep only faces."""
        parts = []
        for index in sorted(set(owner)):
            part = copy.copy()
            part.data = copy.data.copy()
            self.scene.collection.objects.link(part)
            mesh = bmesh.new()
            mesh.from_mesh(part.data)
            mesh.faces.ensure_lookup_table()
            others = [face for face in mesh.faces if owner[face.index] != index]
            bmesh.ops.delete(mesh, geom=others, context="FACES")
            bmesh.ops.delete(
                mesh, geom=[v for v in mesh.verts if not v.link_faces], context="VERTS"
            )
            mesh.to_mesh(part.data)
            mesh.free()
            parts.append(part)
        data = copy.data
        bpy.data.objects.remove(copy)
        bpy.data.meshes.remove(data)
        return parts

    def segment(self, assign, *, triangulate=False, normalize=1.0, textured=()):
        """Segmentation-style parts: UVs and materials stripped, split by source face,
        baked into one normalized frame, each part's origin at its own centre.

        Parts listed in `textured` carry new UVs and materials instead, as a
        provider that splits and retextures returns them; `self.textures` holds
        their expected source-local corner UVs and face material names.
        """
        copy = self.copy_source()
        data = copy.data
        if triangulate:
            mesh = bmesh.new()
            mesh.from_mesh(data)
            bmesh.ops.triangulate(mesh, faces=mesh.faces[:])
            mesh.to_mesh(data)
            mesh.free()
        owner = [assign(polygon) for polygon in data.polygons]
        for layer in tuple(data.uv_layers):
            data.uv_layers.remove(layer)
        data.materials.clear()
        if textured:
            layer = data.uv_layers.new(name="Result UV")
            for polygon in data.polygons:
                for corner, loop in enumerate(polygon.loop_indices):
                    layer.data[loop].uv = (0.1 * polygon.index + 0.01 * corner, 0.2 + 0.05 * corner)
            for name in ("Result A", "Result B"):
                data.materials.append(bpy.data.materials.new(name))
            for polygon in data.polygons:
                polygon.material_index = polygon.index % 2
            self.textures = (
                _uvs(data, layer),
                {_rounded(p.center): ("Result A", "Result B")[p.index % 2] for p in data.polygons},
            )
        data.transform(copy.matrix_world)
        copy.parent = None
        copy.matrix_world = Matrix()
        parts = self.split(copy, owner)
        for index, part in enumerate(parts):
            if textured and index not in textured:
                part.data.uv_layers.remove(part.data.uv_layers[0])
                part.data.materials.clear()
        low, high = _bounds(v.co for part in parts for v in part.data.vertices)
        scale = normalize / max(b - a for a, b in zip(low, high, strict=True)) if normalize else 1
        centre = [(a + b) / 2 for a, b in zip(low, high, strict=True)] if normalize else (0, 0, 0)
        for part in parts:
            part.data.transform(Matrix.Scale(scale, 4) @ Matrix.Translation([-c for c in centre]))
            low, high = _bounds(v.co for v in part.data.vertices)
            middle = [(a + b) / 2 for a, b in zip(low, high, strict=True)]
            part.data.transform(Matrix.Translation([-c for c in middle]))
            part.location = middle
        return parts

    def test_segmented_parts_split_the_source_keeping_its_uvs_materials_and_normals(self):
        data = self.source.data
        # Custom normals are stored per corner fan, which the split changes.
        data.normals_split_custom_set(
            [(0.0, 0.6, 0.8) if loop % 2 else (0.6, 0.0, 0.8) for loop in range(len(data.loops))]
        )
        data.update()
        self.recapture()
        uvs = _uvs(data, data.uv_layers.active)
        faces = {_rounded(p.center): (p.material_index, p.use_smooth) for p in data.polygons}
        normals = {
            key: tuple(item.vector)
            for key, item in zip(_corner_keys(data), data.corner_normals, strict=True)
        }
        materials = list(data.materials)
        self.deliver(self.segment(lambda polygon: 0 if polygon.index < 3 else 1))
        result = self.apply(policy="PARTS", result_to_source=self.fit())
        self.assertEqual((result.parts_from, result.fitted_from), ("source_faces", "WORLD"))
        self.assertEqual(result.fit_residual, ())
        self.assertEqual(len(self.source.data.polygons), 0)
        self.assertEqual(result.original.data, data)
        self.assertEqual(sorted(len(part.data.polygons) for part in result.parts), [3, 4])
        seen = {}
        geometry = set(self.geometry)
        for part in result.parts:
            mesh = part.data
            self.assertEqual(part.parent, self.source)
            self.assertEqual(part.matrix_world, self.source.matrix_world)
            self.assertEqual(list(mesh.materials), materials)
            self.assertEqual(mesh.uv_layers.active.name, "Source UV")
            # Source-local positions are kept exactly, not remapped from the result.
            self.assertLessEqual({tuple(vertex.co) for vertex in mesh.vertices}, geometry)
            for polygon in mesh.polygons:
                self.assertEqual(
                    (polygon.material_index, polygon.use_smooth), faces[_rounded(polygon.center)]
                )
            for key, item in zip(_corner_keys(mesh), mesh.corner_normals, strict=True):
                for a, b in zip(item.vector, normals[key], strict=True):
                    self.assertAlmostEqual(a, b, places=3)
            seen.update(_uvs(mesh, mesh.uv_layers.active))
        self.assertEqual(seen, uvs)

    def test_split_parts_adopt_the_uvs_and_materials_they_carry(self):
        self.deliver(self.segment(lambda polygon: 0 if polygon.index < 3 else 1, textured={0, 1}))
        result = self.apply(policy="PARTS", result_to_source=self.fit())
        self.assertEqual(result.parts_from, "source_faces")
        uvs, faces = self.textures
        geometry, seen = set(self.geometry), {}
        for part in result.parts:
            mesh = part.data
            # Source positions, with the result's UVs and only the materials used.
            self.assertLessEqual({tuple(vertex.co) for vertex in mesh.vertices}, geometry)
            self.assertNotIn("Source UV", mesh.uv_layers)
            names = [material.name.split(".")[0] for material in mesh.materials]
            self.assertEqual(
                sorted(names), sorted({faces[_rounded(p.center)] for p in mesh.polygons})
            )
            for polygon in mesh.polygons:
                self.assertEqual(names[polygon.material_index], faces[_rounded(polygon.center)])
            seen.update(_uvs(mesh, mesh.uv_layers.active))
        self.assertEqual(seen.keys(), uvs.keys())
        for key, uv in uvs.items():
            for a, b in zip(seen[key], uv, strict=True):
                self.assertAlmostEqual(a, b, places=5)

    def test_parts_carrying_uvs_on_only_some_parts_are_copied(self):
        self.deliver(self.segment(lambda polygon: 0 if polygon.index < 3 else 1, textured={0}))
        with self.assertLogs("blender_master.jobs", "INFO") as logs:
            result = self.apply(policy="PARTS", result_to_source=self.fit())
        self.assertIn("only some result parts carry UVs or materials", "\n".join(logs.output))
        self.assertEqual(result.parts_from, "result_meshes")

    def test_strict_world_splits_parts_returned_in_scene_coordinates(self):
        self.deliver(self.segment(lambda polygon: polygon.index % 2, normalize=None))
        result = self.apply(policy="PARTS", result_to_source=self.mapping)
        self.assertEqual((result.parts_from, result.fitted_from), ("source_faces", None))
        self.assertEqual(sum(len(part.data.polygons) for part in result.parts), 7)

    def assert_copied_parts(self, reason, faces):
        """The parts match the source surface but cannot split it: they are copied,
        with the exported triangles."""
        expected = _bounds(self.geometry)
        with self.assertLogs("blender_master.jobs", "INFO") as logs:
            result = self.apply(policy="PARTS", result_to_source=self.fit())
        self.assertIn(reason, "\n".join(logs.output))
        self.assertEqual((result.parts_from, result.fitted_from), ("result_meshes", "WORLD"))
        self.assertEqual(len(self.source.data.polygons), 0)
        self.assertEqual(sum(len(part.data.polygons) for part in result.parts), faces)
        # Placed by the verified face match, onto the source's own positions.
        low, high = _bounds(v.co for part in result.parts for v in part.data.vertices)
        for a, b in zip(low + high, expected[0] + expected[1], strict=True):
            self.assertAlmostEqual(a, b, delta=1e-4)

    def test_parts_that_split_source_faces_are_copied_from_the_result(self):
        # Side quads of the cube are triangulated across the two parts.
        self.deliver(self.segment(lambda polygon: int(polygon.center.z > 0), triangulate=True))
        self.assert_copied_parts("the result splits 4 source faces between parts", 15)

    def test_parts_of_a_source_with_loose_geometry_are_copied_from_the_result(self):
        self.deliver(self.segment(lambda polygon: 0 if polygon.index < 3 else 1))
        data = self.source.data
        data.vertices.add(1)
        data.vertices[-1].co = data.vertices[0].co
        data.update()
        self.recapture()
        self.assert_copied_parts("the source has 1 loose vertex or edge that no part covers", 15)

    def test_failed_source_part_publication_restores_the_source(self):
        self.deliver(self.segment(lambda polygon: 0 if polygon.index < 3 else 1))
        before = self.model._snapshot()
        publish = self.module._publish_parts

        def fail(*args):
            publish(*args)
            raise RuntimeError("fixture parts publication failure")

        with patch.object(self.module, "_publish_parts", side_effect=fail):
            with self.assertRaises(self.module.MeshResultApplicationError):
                self.apply(policy="PARTS", result_to_source=self.fit())
        self.assertEqual(self.model._snapshot(), before)
        self.mesh.validate_target(self.target)

    def use_ellipsoid(self, radii=(1.0, 2.0, 0.6)):
        data = self.source.data
        data.clear_geometry()
        data.materials.clear()
        mesh = bmesh.new()
        bmesh.ops.create_uvsphere(mesh, u_segments=32, v_segments=16, radius=1.0)
        bmesh.ops.scale(mesh, vec=radii, verts=mesh.verts)
        mesh.to_mesh(data)
        mesh.free()
        data.uv_layers.new(name="Source UV")
        data.materials.append(bpy.data.materials.new("Source A"))
        data.update()
        bpy.context.view_layer.update()
        self.recapture()

    def remeshed(self, radii=(1.0, 2.0, 0.6), *, shape="ICO", subdivisions=3):
        """A differently tessellated copy of the ellipsoid (or a box), in source-local units."""
        copy = self.copy_source()
        mesh = bmesh.new()
        if shape == "ICO":
            bmesh.ops.create_icosphere(mesh, subdivisions=subdivisions, radius=1.0)
        else:
            bmesh.ops.create_cube(mesh, size=2.0)
        bmesh.ops.scale(mesh, vec=radii, verts=mesh.verts)
        mesh.to_mesh(copy.data)
        mesh.free()
        copy.data.materials.clear()
        for layer in tuple(copy.data.uv_layers):
            copy.data.uv_layers.remove(layer)
        return copy

    @staticmethod
    def place(objects, matrix):
        """Bake scene positions, then move every object by `matrix`, as a provider might."""
        for obj in objects:
            obj.data.transform(matrix @ obj.matrix_world)
            obj.parent = None
            obj.matrix_world = Matrix()

    def test_remeshed_parts_are_copied_under_a_verified_bounds_fit(self):
        self.use_ellipsoid()
        # A third of the size, elsewhere in the scene: a provider's normalized frame.
        moved = Matrix.Translation((5, -2, 1)) @ Matrix.Scale(1 / 3, 4)
        for shape, reason in (
            ("BOX", "PARTS result does not match the source surface after fitting"),
            ("ICO", None),
        ):
            with self.subTest(shape=shape):
                copy = self.remeshed(shape=shape)
                parts = self.split(copy, [int(p.center.z > 0) for p in copy.data.polygons])
                self.place(parts, moved)
                self.deliver(parts)
                if reason:
                    self.assert_unchanged(
                        self.model._snapshot(), reason, policy="PARTS", result_to_source=self.fit()
                    )
                    continue
                result = self.apply(policy="PARTS", result_to_source=self.fit())
        self.assertEqual((result.parts_from, result.fitted_from), ("result_meshes", "WORLD"))
        worst, beyond = result.fit_residual
        self.assertLess(worst, 0.02)
        self.assertEqual(beyond, 0)
        self.assertAlmostEqual(
            (Matrix(result.mapping) @ self.mapping.inverted()).to_scale().x, 3, 1
        )
        low, high = _bounds(v.co for part in result.parts for v in part.data.vertices)
        expected = _bounds(self.geometry)
        for a, b in zip(low + high, expected[0] + expected[1], strict=True):
            self.assertAlmostEqual(a, b, delta=0.05)
        self.assertTrue(all(not part.data.uv_layers for part in result.parts))

    @staticmethod
    def cap(part):
        """Close a part with a dense interior disc, as completed parts are returned."""
        mesh = bmesh.new()
        mesh.from_mesh(part.data)
        disc = bmesh.ops.create_grid(mesh, x_segments=20, y_segments=20, size=0.5)
        bmesh.ops.scale(mesh, vec=(1, 2, 1), verts=disc["verts"])
        mesh.to_mesh(part.data)
        mesh.free()

    def test_completed_parts_with_interior_caps_are_copied_under_a_fit(self):
        self.use_ellipsoid()
        moved = Matrix.Translation((5, -2, 1)) @ Matrix.Scale(1 / 3, 4)
        for shape, reason in (
            ("BOX", "PARTS result does not match the source surface after fitting"),
            ("ICO", None),
        ):
            with self.subTest(shape=shape):
                copy = self.remeshed(shape=shape)
                parts = self.split(copy, [int(p.center.z > 0) for p in copy.data.polygons])
                for part in parts:
                    self.cap(part)
                self.place(parts, moved)
                self.deliver(parts)
                if reason:
                    self.assert_unchanged(
                        self.model._snapshot(), reason, policy="PARTS", result_to_source=self.fit()
                    )
                    continue
                result = self.apply(policy="PARTS", result_to_source=self.fit())
        self.assertEqual((result.parts_from, result.fitted_from), ("result_meshes", "WORLD"))
        self.assertLess(result.fit_residual[0], 0.02)
        low, high = _bounds(v.co for part in result.parts for v in part.data.vertices)
        expected = _bounds(self.geometry)
        for a, b in zip(low + high, expected[0] + expected[1], strict=True):
            self.assertAlmostEqual(a, b, delta=0.05)
        # The caps stay inside the source, at its middle.
        cap = [v.co for part in result.parts for v in part.data.vertices if abs(v.co.z) < 1e-3]
        self.assertGreater(len(cap), 400)

    def test_capped_parts_fit_a_seam_split_glb_source(self):
        # The source comes from a flat-shaded GLB: every face has its own corners.
        self.use_ellipsoid()
        copy = self.copy_source()
        copy.parent = None
        copy.matrix_world = Matrix()
        path = Path(self.temp) / "source.glb"
        self.export.export_glb(bpy.context, [copy], str(path))
        data = copy.data
        bpy.data.objects.remove(copy)
        bpy.data.meshes.remove(data)
        before = set(bpy.data.objects)
        self.model._import(path)
        (imported,) = (obj for obj in bpy.data.objects if obj not in before)
        corners = len(self.source.data.loops)
        self.source.data = imported.data
        bpy.data.objects.remove(imported)
        bpy.context.view_layer.update()
        self.recapture()
        self.assertEqual(len(self.source.data.vertices), corners)
        copy = self.remeshed()
        parts = self.split(copy, [int(p.center.z > 0) for p in copy.data.polygons])
        for part in parts:
            self.cap(part)
        self.place(parts, Matrix.Translation((5, -2, 1)) @ Matrix.Scale(1 / 3, 4))
        self.deliver(parts)
        result = self.apply(policy="PARTS", result_to_source=self.fit())
        self.assertEqual((result.parts_from, result.fitted_from), ("result_meshes", "WORLD"))
        low, high = _bounds(v.co for part in result.parts for v in part.data.vertices)
        expected = _bounds(self.geometry)
        for a, b in zip(low + high, expected[0] + expected[1], strict=True):
            self.assertAlmostEqual(a, b, delta=0.05)

    def test_interior_allowance_needs_a_closed_outward_source(self):
        moved = Matrix.Translation((5, -2, 1)) @ Matrix.Scale(1 / 3, 4)
        reason = "PARTS result does not match the source surface after fitting"
        # An open source: its top pole fan is missing, so caps get no allowance.
        self.use_ellipsoid()
        mesh = bmesh.new()
        mesh.from_mesh(self.source.data)
        top = max(vertex.co.z for vertex in mesh.verts)
        pole = [face for face in mesh.faces if any(v.co.z == top for v in face.verts)]
        bmesh.ops.delete(mesh, geom=pole, context="FACES_ONLY")
        mesh.to_mesh(self.source.data)
        mesh.free()
        self.recapture()
        copy = self.remeshed()
        parts = self.split(copy, [int(p.center.z > 0) for p in copy.data.polygons])
        for part in parts:
            self.cap(part)
        self.place(parts, moved)
        self.deliver(parts)
        self.assert_unchanged(
            self.model._snapshot(), reason, policy="PARTS", result_to_source=self.fit()
        )
        # Inward normals: a part far outside would otherwise count as inside.
        self.use_ellipsoid()
        data = self.source.data
        mesh = bmesh.new()
        mesh.from_mesh(data)
        bmesh.ops.reverse_faces(mesh, faces=mesh.faces[:])
        mesh.to_mesh(data)
        mesh.free()
        self.recapture()
        copy = self.remeshed()
        parts = self.split(copy, [int(p.center.z > 0) for p in copy.data.polygons])
        far = self.remeshed((0.05, 0.05, 0.05), subdivisions=1)
        far.data.transform(Matrix.Translation((1.6, 0, 0)))
        parts.append(far)
        self.place(parts, Matrix())
        self.deliver(parts)
        self.assert_unchanged(
            self.model._snapshot(), reason, policy="PARTS", result_to_source=self.fit()
        )

    def test_split_parts_keep_a_smooth_source_shading_across_boundaries(self):
        self.use_ellipsoid()
        data = self.source.data
        data.polygons.foreach_set("use_smooth", [True] * len(data.polygons))
        data.update()
        self.recapture()
        self.assertFalse(data.has_custom_normals)
        normals = {
            key: tuple(item.vector)
            for key, item in zip(_corner_keys(data), data.corner_normals, strict=True)
        }
        self.deliver(self.segment(lambda polygon: int(polygon.center.z > 0)))
        result = self.apply(policy="PARTS", result_to_source=self.fit())
        self.assertEqual(result.parts_from, "source_faces")
        for part in result.parts:
            mesh = part.data
            # Custom normals are stored compressed, close to 1e-4.
            for key, item in zip(_corner_keys(mesh), mesh.corner_normals, strict=True):
                for a, b in zip(item.vector, normals[key], strict=True):
                    self.assertAlmostEqual(a, b, places=3)

    def test_remesh_with_an_interior_cap_still_fails_its_fit(self):
        self.use_ellipsoid()
        copy = self.remeshed()
        self.cap(copy)
        self.place([copy], Matrix.Translation((5, -2, 1)) @ Matrix.Scale(1 / 3, 4))
        self.deliver([copy])
        self.assert_unchanged(
            self.model._snapshot(),
            "REMESH result does not match the source surface after fitting",
            policy="REMESH",
            result_to_source=self.fit(),
        )

    def test_remesh_fits_a_normalized_result_and_joins_a_local_multi_part_one(self):
        self.use_ellipsoid()
        expected = _bounds(self.geometry)
        copy = self.remeshed()
        MatchedResultTests.regime(copy, bake=True, normalize=1.0)
        self.deliver([copy])
        result = self.apply(policy="REMESH", result_to_source=self.fit())
        self.assertEqual((result.fitted_from, result.joined_meshes), ("WORLD", 1))
        self.assertLess(result.fit_residual[0], 0.02)
        self.assertEqual(len(self.source.data.polygons), 320)
        low, high = _bounds(v.co for v in self.source.data.vertices)
        for a, b in zip(low + high, expected[0] + expected[1], strict=True):
            self.assertAlmostEqual(a, b, delta=0.05)

        # Several meshes under an Empty, in the source's local coordinates (the
        # node transform dropped), with one material shared by two of them.
        self.use_ellipsoid()
        copy = self.remeshed()
        copy.parent = None
        copy.matrix_world = Matrix()
        parts = self.split(copy, [min(int(p.center.x * 2 + 2), 2) for p in copy.data.polygons])
        shared, other = bpy.data.materials.new("Remesh A"), bpy.data.materials.new("Remesh B")
        for part, material in zip(parts, (shared, other, shared), strict=True):
            part.data.materials.append(material)
        group = bpy.data.objects.new("Remesh group", None)
        self.scene.collection.objects.link(group)
        for part in parts:
            part.parent = group
            # Each piece keeps its origin at its own centre, placed by its node.
            low, high = _bounds(v.co for v in part.data.vertices)
            middle = [(a + b) / 2 for a, b in zip(low, high, strict=True)]
            part.data.transform(Matrix.Translation([-c for c in middle]))
            part.location = middle
        counts = [len(part.data.polygons) for part in parts]
        self.deliver([group, *parts])
        result = self.apply(policy="REMESH", result_to_source=self.fit())
        self.assertEqual((result.fitted_from, result.joined_meshes), ("LOCAL", 3))
        data = self.source.data
        self.assertEqual(len(data.polygons), sum(counts))
        self.assertEqual([m.name.split(".")[0] for m in data.materials], ["Remesh A", "Remesh B"])
        used = [polygon.material_index for polygon in data.polygons]
        self.assertEqual((used.count(0), used.count(1)), (counts[0] + counts[2], counts[1]))
        low, high = _bounds(v.co for v in data.vertices)
        for a, b in zip(low + high, expected[0] + expected[1], strict=True):
            self.assertAlmostEqual(a, b, delta=0.05)

    def test_remesh_fit_fails_closed_when_both_bases_fit_differently(self):
        # A spheroid turned a quarter about its axis fits both bases, differently.
        self.source.parent = None
        self.source.matrix_basis = Matrix.Translation((4, 0, 0)) @ Matrix.Rotation(
            math.pi / 2, 4, "Z"
        )
        bpy.context.view_layer.update()
        self.use_ellipsoid((1.0, 1.0, 0.6))
        copy = self.remeshed((1.0, 1.0, 0.6))
        MatchedResultTests.regime(copy, bake=True, normalize=1.0)
        self.deliver([copy])
        self.assert_unchanged(
            self.model._snapshot(), "several ways", policy="REMESH", result_to_source=self.fit()
        )

    def test_remesh_already_in_place_keeps_its_size(self):
        self.use_ellipsoid()
        # Smoothing shrank the remesh a little; its scene positions are still true.
        copy = self.remeshed((0.98, 1.96, 0.588))
        expected = _bounds(v.co for v in copy.data.vertices)
        self.place([copy], Matrix())
        self.deliver([copy])
        result = self.apply(policy="REMESH", result_to_source=self.fit())
        self.assertEqual(result.fitted_from, "WORLD")
        for row, strict in zip(result.mapping, self.mapping, strict=True):
            for a, b in zip(row, strict, strict=True):
                self.assertAlmostEqual(a, b, places=6)
        self.assertLess(result.fit_residual[0], 0.02)
        low, high = _bounds(v.co for v in self.source.data.vertices)
        for a, b in zip(low + high, expected[0] + expected[1], strict=True):
            self.assertAlmostEqual(a, b, delta=1e-4)

    def test_remesh_with_small_touching_pieces_is_joined(self):
        self.use_ellipsoid()
        # Two small pieces touching on the surface, like rows of teeth.
        pieces = [self.remeshed()]
        for side in (-1, 1):
            piece = self.remeshed((0.04, 0.04, 0.04), subdivisions=1)
            piece.data.transform(Matrix.Translation((1.0, 0.03 * side, 0)))
            pieces.append(piece)
        self.place(pieces, Matrix())
        self.deliver(pieces)
        result = self.apply(policy="REMESH", result_to_source=self.fit())
        self.assertEqual(result.joined_meshes, 3)

    def test_remesh_variants_in_one_place_are_not_joined(self):
        self.use_ellipsoid()
        # Two levels of detail of one remesh, as a provider might return together.
        variants = [self.remeshed(), self.remeshed(subdivisions=2)]
        self.place(variants, Matrix())
        self.deliver(variants)
        self.assert_unchanged(
            self.model._snapshot(),
            "result meshes 1 and 2 cover the same surface",
            policy="REMESH",
            result_to_source=self.fit(),
        )

    def test_failed_joined_remesh_cleanup_restores_the_source(self):
        self.use_ellipsoid()
        copy = self.remeshed()
        parts = self.split(copy, [int(p.center.z > 0) for p in copy.data.polygons])
        self.place(parts, Matrix())
        self.deliver(parts)
        before = self.model._snapshot()
        release = self.module._release_import

        def fail(*args):
            release(*args)
            raise RuntimeError("fixture remesh cleanup failure")

        with patch.object(self.module, "_release_import", side_effect=fail):
            with self.assertRaises(self.module.MeshResultApplicationError):
                self.apply(policy="REMESH", result_to_source=self.fit())
        self.assertEqual(self.model._snapshot(), before)
        self.mesh.validate_target(self.target)


class SeveralSourcesTests(unittest.TestCase):
    """One result applied in place to several sources exported together."""

    tearDown = MeshResultTests.tearDown
    ready_session = MeshResultTests.ready_session
    verify = MeshResultTests.verify

    def setUp(self):
        from helpers import several_sources

        MeshResultTests.setUp(self)
        self.rig_module = submodule("blender.rig_application")
        self.sources = several_sources(self.scene)
        self.items = []
        self.capture()

    def capture(self):
        self.targets = tuple(self.mesh.capture_target(self.scene, obj) for obj in self.sources)
        self.geometry = [[tuple(v.co) for v in obj.data.vertices] for obj in self.sources]
        self.data = [obj.data for obj in self.sources]

    def result(self, change, path=None, **options):
        from helpers import several_source_result

        path = path or self.path
        # A returned rig is exported with the copies it skins.
        extra = getattr(change, "extra", ())
        self.body = several_source_result(
            self.scene, self.sources, path, change, extra=extra, **options
        )
        if path != self.path:
            return
        self.item = self.storage.StoredResult(
            self.storage.ResultAsset("mesh", self.path.name, "model/gltf-binary", len(self.body)),
            self.transfers.DownloadedResult(
                self.path.name, len(self.body), hashlib.sha256(self.body).hexdigest()
            ),
        )

    @staticmethod
    def islands(expected):
        """Give each copy's faces their own UV islands, distinct per source."""

        def change(index, copy):
            layer = copy.data.uv_layers.active
            for polygon in copy.data.polygons:
                for corner, loop in enumerate(polygon.loop_indices):
                    layer.data[loop].uv = (
                        index + 0.04 * polygon.index + 0.01 * corner,
                        0.2 + 0.05 * corner,
                    )
            expected[index] = _uvs(copy.data, layer)

        return change

    unit = MeshResultTests.unit
    save = FormatResultTests.save

    def apply(self, **kwargs):
        """Prepare the snapshot as the session does before its claim, then apply it."""
        options = dict(policy="UV", result_to_source=Matrix.Identity(4), keep_original=True)
        options.update(kwargs)
        snapshot = self.module.prepare_saved_mesh(self.targets, *self.unit(), **options)
        try:
            return self.module.apply_saved_mesh(self.targets, snapshot, **options)
        finally:
            snapshot.cleanup()

    def fit(self, label="WORLD", matrix=None):
        rows = tuple(tuple(row) for row in (matrix or Matrix()))
        return self.mesh.FitRequest(((label, rows),))

    def assert_unchanged(self, before, reason, error=None, **kwargs):
        with self.assertRaises(error or self.module.MeshResultApplicationError) as raised:
            self.apply(**kwargs)
        self.assertIn(reason, str(raised.exception))
        self.assertEqual(self.model._snapshot(), before)
        self.assertEqual([obj.data for obj in self.sources], self.data)
        for target in self.targets:
            self.mesh.validate_target(target)
        self.assertTrue(all(not obj.modifiers and not obj.vertex_groups for obj in self.sources))
        self.assertEqual(self.path.read_bytes(), self.body)

    def assert_geometry_kept(self):
        for obj, geometry in zip(self.sources, self.geometry, strict=True):
            self.assertEqual([tuple(v.co) for v in obj.data.vertices], geometry)

    def assert_uvs(self, expected):
        for index, obj in enumerate(self.sources):
            actual = _uvs(obj.data, obj.data.uv_layers.active)
            self.assertEqual(actual.keys(), expected[index].keys())
            for key, value in expected[index].items():
                for a, b in zip(actual[key], value, strict=True):
                    self.assertAlmostEqual(a, b, places=5)

    def assert_applied(self, result, policy):
        self.assertEqual(result.policy, policy)
        self.assertEqual(result.sources, self.sources)
        self.assertEqual(len(result.originals), 3)
        for obj, original, data in zip(self.sources, result.originals, self.data, strict=True):
            self.assertIsNot(obj.data, data)
            self.assertIs(original.data, data)
            # A second application's copies take Blender's numbered names.
            self.assertTrue(original.name.startswith(f"{obj.name} Original"), original.name)
            self.assertEqual(set(original.users_collection), set(obj.users_collection))
            self.assertFalse(original.select_get())
        self.assert_geometry_kept()

    def test_uv_applies_to_every_source_from_shuffled_separate_meshes(self):
        expected = {}
        self.result(self.islands(expected))
        materials = [list(obj.data.materials) for obj in self.sources]
        parents = [obj.parent for obj in self.sources]
        result = self.apply()
        self.assert_applied(result, "UV")
        self.assert_uvs(expected)
        self.assertEqual([list(obj.data.materials) for obj in self.sources], materials)
        self.assertEqual([obj.parent for obj in self.sources], parents)
        self.assertEqual(Matrix(result.mapping), Matrix.Identity(4))
        self.assertIsNone(result.fitted_from)

    def test_uv_applies_from_one_merged_result_mesh(self):
        expected = {}
        self.result(self.islands(expected), merge=True)
        self.assert_applied(self.apply(keep_original=True), "UV")
        self.assert_uvs(expected)

    def test_fit_verifies_a_normalized_merged_result(self):
        from helpers import normalize_objects

        expected = {}
        self.result(self.islands(expected), merge=True, finish=normalize_objects)
        self.assert_unchanged(self.model._snapshot(), "differs from the source")
        result = self.apply(result_to_source=self.fit())
        self.assertEqual(result.fitted_from, "WORLD")
        self.assertNotEqual(Matrix(result.mapping), Matrix.Identity(4))
        self.assert_applied(result, "UV")
        self.assert_uvs(expected)

    def test_retexture_adopts_materials_and_uvs_per_source(self):
        expected, faces = {}, {}
        islands = self.islands(expected)

        def retexture(index, copy):
            copy.data.materials.clear()
            for suffix in ("A", "B"):
                name = f"Result {index} {suffix}"
                copy.data.materials.append(bpy.data.materials.new(name))
            for polygon in copy.data.polygons:
                polygon.material_index = 1 if polygon.index < 2 else 0
                faces[index, _rounded(polygon.center)] = (
                    f"Result {index} " + "AB"[polygon.material_index]
                )
            islands(index, copy)

        self.result(retexture)
        names = [data.name for data in self.data]
        result = self.apply(policy="RETEXTURE", keep_original=False)
        self.assertEqual(result.originals, (None, None, None))
        self.assert_geometry_kept()
        self.assert_uvs(expected)
        for index, obj in enumerate(self.sources):
            for polygon in obj.data.polygons:
                name = obj.data.materials[polygon.material_index].name
                self.assertTrue(name.startswith(faces[index, _rounded(polygon.center)]), name)
        # Without Keep original, the unchanged previous meshes are released.
        self.assertFalse(any(name in bpy.data.meshes for name in names))
        # Each source keeps only its own result materials, in first-use order.
        for index, obj in enumerate(self.sources):
            slots = [material.name for material in obj.data.materials]
            self.assertEqual(
                [name[: len(f"Result {index} B")] for name in slots],
                [
                    f"Result {index} B",
                    f"Result {index} A",
                ],
            )

    def rig(self, weights):
        """One returned rig skinning every copy; weights differ per source and vertex."""
        armature = bpy.data.objects.new("Returned rig", bpy.data.armatures.new("Returned rig"))
        self.scene.collection.objects.link(armature)
        with bpy.context.temp_override(active_object=armature, object=armature):
            bpy.context.view_layer.objects.active = armature
            bpy.ops.object.mode_set(mode="EDIT")
            root = armature.data.edit_bones.new("Root")
            root.head, root.tail = (0, 0, 0), (0, 0, 1)
            tip = armature.data.edit_bones.new("Tip")
            tip.head, tip.tail, tip.parent = (0, 0, 1), (0, 0, 2), root
            bpy.ops.object.mode_set(mode="OBJECT")

        def change(index, copy):
            # The upload carries no old skin; the provider returns its own.
            copy.modifiers.clear()
            copy.vertex_groups.clear()
            world = copy.matrix_world.copy()
            copy.parent = armature
            copy.matrix_world = world
            groups = [copy.vertex_groups.new(name=name) for name in ("Root", "Tip")]
            for vertex in copy.data.vertices:
                share = 0.2 + 0.2 * index + 0.01 * (vertex.index % 5)
                groups[0].add([vertex.index], 1 - share, "REPLACE")
                groups[1].add([vertex.index], share, "REPLACE")
                weights[index, _rounded(vertex.co)] = {"Root": 1 - share, "Tip": share}
            copy.modifiers.new("Armature", "ARMATURE").object = armature

        change.extra = (armature,)
        return change

    def assert_weights(self, weights, rig):
        for index, obj in enumerate(self.sources):
            self.assertEqual(
                [(m.name, m.object) for m in obj.modifiers], [("Blender Master Rig", rig)]
            )
            names = [group.name for group in obj.vertex_groups]
            for vertex in obj.data.vertices:
                actual = {names[group.group]: group.weight for group in vertex.groups}
                expected = weights[index, _rounded(vertex.co)]
                self.assertEqual(actual.keys(), expected.keys())
                for name, weight in expected.items():
                    self.assertAlmostEqual(actual[name], weight, places=4)

    def test_rig_skins_every_source_with_one_returned_rig(self):
        weights = {}

        def normalized(objects):
            # A provider-style rig: the whole skinned scene at half size, moved.
            armature = next(obj for obj in objects if obj.type == "ARMATURE")
            armature.matrix_world = Matrix.Translation((5, 0, -2)) @ Matrix.Scale(0.5, 4)

        self.result(self.rig(weights), finish=normalized)
        self.assert_unchanged(self.model._snapshot(), "differs from the source", policy="RIG")
        result = self.apply(policy="RIG", result_to_source=self.fit())
        self.assert_applied(result, "RIG")
        self.assertEqual(result.fitted_from, "WORLD")
        self.assertAlmostEqual(Matrix(result.mapping).to_scale().x, 2, places=4)
        self.assert_weights(weights, result.rig)
        # One rig group for all sources, placed in the scene, in the first source's collections.
        group = result.rig.parent
        self.assertIsNone(group.parent)
        self.assertEqual(group.name, f"{self.sources[0].name} Rig")
        self.assertEqual(set(group.users_collection), set(self.sources[0].users_collection))
        self.scene.frame_set(0)
        bpy.context.view_layer.update()
        depsgraph = bpy.context.evaluated_depsgraph_get()
        for obj, geometry in zip(self.sources, self.geometry, strict=True):
            evaluated = obj.evaluated_get(depsgraph).data
            for vertex, position in zip(evaluated.vertices, geometry, strict=True):
                for a, b in zip(vertex.co, position, strict=True):
                    self.assertAlmostEqual(a, b, places=3)

    def fine_sources(self):
        """Two 1 m strips 400 m apart whose first ten faces are 0.5 mm wide."""
        sources = []
        for name, x in (("Fine left", -200), ("Fine right", 200)):
            xs = [0.0005 * step for step in range(11)] + [1.0]
            data = bpy.data.meshes.new(name)
            data.from_pydata(
                [(v, y, 0) for v in xs for y in (0, 1)],
                [],
                [(2 * i, 2 * i + 2, 2 * i + 3, 2 * i + 1) for i in range(len(xs) - 1)],
            )
            data.uv_layers.new()
            data.update()
            obj = bpy.data.objects.new(name, data)
            self.scene.collection.objects.link(obj)
            obj.location.x = x
            sources.append(obj)
        bpy.context.view_layer.update()
        return tuple(sources)

    def test_fine_sources_far_apart_match_with_their_own_tolerance(self):
        self.sources = self.fine_sources()
        self.capture()
        expected = {}
        self.result(self.islands(expected))
        self.assert_applied_to(self.apply(), expected)

    def test_stacked_crates_sharing_a_face_apply_together(self):
        # Two equal crates, the upper one's bottom face on the lower one's top face.
        corners = [(x, y, z) for z in (0, 2) for y in (0, 2) for x in (0, 2)]
        faces = [(0, 2, 3, 1), (4, 5, 7, 6), (0, 1, 5, 4), (2, 6, 7, 3), (0, 4, 6, 2), (1, 3, 7, 5)]
        crates = []
        for name, z in (("Lower crate", 0), ("Upper crate", 2)):
            data = bpy.data.meshes.new(name)
            data.from_pydata(corners, [], faces)
            data.uv_layers.new()
            data.update()
            obj = bpy.data.objects.new(name, data)
            self.scene.collection.objects.link(obj)
            obj.location.z = z
            crates.append(obj)
        bpy.context.view_layer.update()
        self.sources = tuple(crates)
        self.capture()
        for policy in ("UV", "RETEXTURE"):
            with self.subTest(policy=policy):
                expected = {}
                islands = self.islands(expected)

                def change(index, copy, islands=islands):
                    material = bpy.data.materials.new(f"Crate {index}")
                    copy.data.materials.clear()
                    copy.data.materials.append(material)
                    islands(index, copy)

                self.result(change)
                self.assert_applied_to(self.apply(policy=policy), expected)
                self.capture()

    def assert_applied_to(self, result, expected):
        self.assertEqual(result.sources, self.sources)
        self.assert_geometry_kept()
        self.assert_uvs(expected)

    def test_sources_and_results_are_each_bounded_like_one_source(self):
        total = sum(self.mesh._components(obj.data) for obj in self.sources)
        copies = []
        for obj in self.sources:
            copy = obj.copy()
            copy.data = obj.data.copy()
            self.scene.collection.objects.link(copy)
            copies.append(copy)
        bpy.context.view_layer.update()
        identity = Matrix.Identity(4)
        # A retained selection at the bound accepts a result of the same size.
        with patch.object(self.mesh, "MAX_COMPONENTS", total):
            surface = self.mesh.match_sources(self.sources, tuple(copies), identity, "UV")
        self.assertEqual(len(surface.source_offsets), 3)
        with patch.object(self.mesh, "MAX_COMPONENTS", total - 1):
            for sources, results in ((self.sources, copies[:1]), (self.sources[:1], copies)):
                with self.assertRaisesRegex(self.mesh.MeshApplicationError, "component limit"):
                    self.mesh.match_sources(sources, tuple(results), identity, "UV")

    def test_rig_gives_each_source_only_the_bone_groups_it_uses(self):
        weights = {}
        skin = self.rig(weights)

        def change(index, copy):
            skin(index, copy)
            if index == 0:
                # The first source follows only the root bone.
                everything = [vertex.index for vertex in copy.data.vertices]
                copy.vertex_groups["Tip"].remove(everything)
                copy.vertex_groups["Root"].add(everything, 1.0, "REPLACE")
                for vertex in copy.data.vertices:
                    weights[0, _rounded(vertex.co)] = {"Root": 1.0}

        change.extra = skin.extra
        self.result(change)
        result = self.apply(policy="RIG")
        self.assertEqual([group.name for group in self.sources[0].vertex_groups], ["Root"])
        for obj in self.sources[1:]:
            self.assertEqual([group.name for group in obj.vertex_groups], ["Root", "Tip"])
        self.assert_weights(weights, result.rig)

    def test_rig_from_one_merged_skin(self):
        weights = {}
        self.result(self.rig(weights), merge=True)
        result = self.apply(policy="RIG", keep_original=False)
        self.assertEqual(result.originals, (None, None, None))
        self.assert_geometry_kept()
        self.assert_weights(weights, result.rig)

    def test_uv_applies_to_every_source_from_obj_and_fbx_units(self):
        for fmt, files in (
            ("obj", (("result-obj", "model/obj"), ("result-mtl", "model/mtl"))),
            ("fbx", (("result-fbx", "model/x-fbx"),)),
        ):
            with self.subTest(format=fmt):
                expected = {}
                directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
                self.result(self.islands(expected), path=directory / f"result.{fmt}", fmt=fmt)
                names = {"model/obj": "result.obj", "model/mtl": "result.mtl"}
                self.save(
                    directory,
                    [
                        (asset_id, names.get(media_type, f"result.{fmt}"), media_type, None)
                        for asset_id, media_type in files
                    ],
                )
                self.assertEqual(self.unit()[0].format.value, fmt)
                result = self.apply(result_to_source=self.fit())
                self.assert_applied(result, "UV")
                self.assert_uvs(expected)
                self.capture()

    def test_rig_replaces_one_sources_existing_skin_and_skins_the_others(self):
        from helpers import skin_to_new_rig

        old_rig = skin_to_new_rig(self.scene, self.sources[1], parent=False)
        old_state = _rig_state(old_rig)
        self.capture()
        self.assertIsNotNone(self.targets[1].skin)
        weights = {}
        self.result(self.rig(weights))
        # A static policy would drop that skin.
        self.assert_unchanged_skin("skinned to an armature", policy="UV")
        result = self.apply(policy="RIG")
        self.assert_applied(result, "RIG")
        self.assert_weights(weights, result.rig)
        self.assertNotIn("Old bone", self.sources[1].vertex_groups)
        self.assertEqual(_rig_state(old_rig), old_state)
        # Keep original's copy of the rigged source still follows the old rig.
        self.assertEqual(result.originals[1].modifiers[0].object, old_rig)
        self.assertFalse(result.originals[0].modifiers)

    def assert_unchanged_skin(self, reason, **kwargs):
        before = self.model._snapshot()
        with self.assertRaises(self.module.MeshResultApplicationError) as raised:
            self.apply(**kwargs)
        self.assertIn(reason, str(raised.exception))
        self.assertEqual(self.model._snapshot(), before)
        for target in self.targets:
            self.mesh.validate_target(target)

    def test_result_changed_on_one_source_fails_closed(self):
        def change(index, copy):
            if index == 1:
                copy.data.vertices[2].co.z += 0.05

        self.result(change)
        before = self.model._snapshot()
        for policy in ("UV", "RETEXTURE"):
            with self.subTest(policy=policy):
                self.assert_unchanged(before, "differs from the source at", policy=policy)

    def test_source_changed_after_review_is_refused_before_import(self):
        self.result(self.islands({}))
        self.sources[1].location.x += 1
        bpy.context.view_layer.update()
        with patch.object(self.model, "_import") as importer:
            with self.assertRaises(self.mesh.MeshApplicationError):
                self.apply()
        importer.assert_not_called()
        self.assertEqual([obj.data for obj in self.sources], self.data)

    def test_failed_second_publication_restores_every_source(self):
        publish = self.mesh._publish
        for policy, change in (("UV", self.islands({})), ("RIG", None)):
            for keep_original in (False, True):
                with self.subTest(policy=policy, keep_original=keep_original):
                    self.result(change or self.rig({}))
                    calls = []

                    def fail_second(source, staged, calls=calls):
                        calls.append(source)
                        if len(calls) == 2:
                            raise RuntimeError("synthetic publication failure")
                        publish(source, staged)

                    before = self.model._snapshot()
                    with patch.object(self.mesh, "_publish", side_effect=fail_second):
                        self.assert_unchanged(
                            before,
                            "source and saved files remain",
                            policy=policy,
                            keep_original=keep_original,
                        )
                    self.assertEqual(calls, list(self.sources[:2]))

    def test_failed_rig_binding_restores_every_source(self):
        self.result(self.rig({}))
        before = self.model._snapshot()
        with patch.object(self.rig_module, "_bind", side_effect=[None, RuntimeError("bind")]):
            with self.assertRaises(self.module.MeshResultApplicationError):
                self.apply(policy="RIG")
        self.assertEqual(self.model._snapshot(), before)
        self.assertEqual([obj.data for obj in self.sources], self.data)
        self.assertTrue(all(not obj.modifiers and not obj.vertex_groups for obj in self.sources))

    def assert_rig_kept(self, count):
        """Every published source is still skinned: no rollback started."""
        for obj, data in zip(self.sources[:count], self.data, strict=False):
            self.assertIsNot(obj.data, data)
            self.assertEqual([m.name for m in obj.modifiers], ["Blender Master Rig"])

    def test_rig_rollback_checks_every_source_before_unwinding_any(self):
        self.result(self.rig({}))
        release = self.module._release_import

        def fail_after_publication(*args):
            # The last source's restore check now fails: its original mesh changed.
            self.data[-1].vertices[0].co.x += 1
            release(*args)
            raise RuntimeError("synthetic failure after publication")

        with patch.object(self.module, "_release_import", side_effect=fail_after_publication):
            with self.assertRaises(RuntimeError) as raised:
                self.apply(policy="RIG")
        self.assertIn("uncertain", str(raised.exception))
        self.assert_rig_kept(3)

    def test_failed_rig_binding_unwinds_nothing_when_one_source_cannot_restore(self):
        self.result(self.rig({}))
        bind = self.rig_module._bind
        calls = []

        def fail_second(*args):
            calls.append(args)
            if len(calls) == 2:
                self.data[0].vertices[0].co.x += 1
                raise RuntimeError("bind")
            bind(*args)

        with patch.object(self.rig_module, "_bind", side_effect=fail_second):
            with self.assertRaises(RuntimeError) as raised:
                self.apply(policy="RIG")
        self.assertNotIsInstance(raised.exception, self.module.MeshResultApplicationError)
        self.assertIsNot(self.sources[1].data, self.data[1])
        self.assert_rig_kept(1)

    def test_geometry_policies_and_object_local_coordinates_are_refused(self):
        self.result(self.islands({}))
        before = self.model._snapshot()
        for policy in ("REMESH", "PARTS", "ANIMATE"):
            with self.subTest(policy=policy), patch.object(self.model, "_import") as importer:
                self.assert_unchanged(before, "accept only UV, RETEXTURE or RIG", policy=policy)
                importer.assert_not_called()
        for mapping in (self.fit("LOCAL"), Matrix.Scale(2, 4), self.fit(matrix=Matrix.Scale(2, 4))):
            with self.subTest(mapping=mapping):
                self.assert_unchanged(before, "scene coordinates", result_to_source=mapping)
        with self.assertRaises(self.module.MeshResultApplicationError):
            self.module.prepare_saved_mesh(
                self.targets[:1],
                *self.unit(),
                policy="UV",
                result_to_source=Matrix(),
                keep_original=True,
            )

    def test_session_applies_every_source_under_one_scene_claim_once(self):
        expected = {}
        self.result(self.islands(expected))
        record = self.ready_session()
        destination = self.session.capture(self.scene)
        original = self.store.transition

        def fail_receipt(*args, **kwargs):
            if kwargs.get("state") == self.storage.JobState.APPLIED:
                raise OSError("fixture receipt error")
            return original(*args, **kwargs)

        options = dict(
            destination=destination,
            asset_id="mesh",
            policy="UV",
            result_to_source=Matrix.Identity(4),
            keep_original=True,
        )
        # A single target cannot claim a scene destination.
        with self.assertRaises(self.session_module.OriginUnavailable):
            self.session.apply_recovered_mesh(
                self.verify(record), target=self.targets[0], **options
            )
        with patch.object(self.store, "transition", side_effect=fail_receipt):
            with self.assertRaises(self.session_module.ModelResultUncertain) as caught:
                self.session.apply_recovered_mesh(
                    self.verify(record), target=self.targets, **options
                )
        self.assert_uvs(expected)
        meshes = [obj.data for obj in self.sources]
        with patch.object(
            self.session_module, "apply_saved_mesh", side_effect=AssertionError("replayed")
        ):
            result = self.session.retry_model_receipt(caught.exception)
        self.assertEqual(result.record.state, self.storage.JobState.APPLIED)
        self.assertEqual(result.record.application_origin, destination)
        self.assertIsNone(result.record.application_origin.target_id)
        self.assertEqual(result.application.sources, self.sources)
        self.assertEqual([obj.data for obj in self.sources], meshes)

    def test_export_retains_every_source_only_when_all_are_capturable(self):
        self.ready_session()
        provenance = submodule("blender.mesh_provenance")
        path = self.root / "source.glb"
        origin, source = provenance.export_with_source(
            bpy.context, self.sources, path, self.session
        )
        self.assertIsNone(origin.target_id)
        self.assertEqual(len(source.objects), 3)
        binding = self.storage.JobMeshSource("mesh", None, "asset", "upload", 0, origin, source)
        targets = self.session.mesh_source_targets(binding)
        self.assertEqual(tuple(target.obj for target in targets), self.sources)
        with self.assertRaises(self.session_module.OriginUnavailable):
            self.session.mesh_source_target(binding)
        # Any changed source refuses the whole retained export.
        self.sources[2].name = "Renamed sphere"
        with self.assertRaises(self.mesh.MeshApplicationError):
            self.session.mesh_source_targets(binding)
        self.sources[2].name = "Several sphere"
        self.assertEqual(len(self.session.mesh_source_targets(binding)), 3)
        # One unsupported source keeps the upload without any in-place authority.
        self.sources[1].modifiers.new("Keep bevel", "BEVEL")
        retained = dict(self.session._mesh_sources)
        origin, source = provenance.export_with_source(
            bpy.context, self.sources, self.root / "other.glb", self.session
        )
        self.assertEqual(len(source.objects), 3)
        self.assertEqual(self.session._mesh_sources, retained)

    def test_export_over_the_joint_bound_uploads_without_capturing_any_source(self):
        self.ready_session()
        provenance = submodule("blender.mesh_provenance")
        total = sum(self.mesh._components(obj.data) for obj in self.sources)
        retained = dict(self.session._mesh_sources)
        capture = patch.object(provenance, "capture_target", wraps=provenance.capture_target)
        fingerprint = patch.object(self.mesh, "_fingerprint", wraps=self.mesh._fingerprint)
        # Application refuses sources beyond the joint bound: capture none of them.
        with patch.object(self.mesh, "MAX_COMPONENTS", total - 1):
            with capture as captured, fingerprint as fingerprinted:
                _, source = provenance.export_with_source(
                    bpy.context, self.sources, self.root / "large.glb", self.session
                )
        self.assertEqual(len(source.objects), 3)
        self.assertEqual(self.session._mesh_sources, retained)
        captured.assert_not_called()
        fingerprinted.assert_not_called()
        # At the bound, every source is retained.
        with patch.object(self.mesh, "MAX_COMPONENTS", total):
            origin, source = provenance.export_with_source(
                bpy.context, self.sources, self.root / "bound.glb", self.session
            )
        binding = self.storage.JobMeshSource("mesh", None, "asset", "upload", 0, origin, source)
        self.assertEqual(len(self.session.mesh_source_targets(binding)), 3)
