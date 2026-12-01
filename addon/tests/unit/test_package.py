# SPDX-FileCopyrightText: 2026 Scenario Inc.
# SPDX-License-Identifier: GPL-3.0-or-later
import sys


def test_core_imports_without_bpy():
    import blender_master
    import blender_master.core

    assert "bpy" not in sys.modules
    assert callable(blender_master.register)
    assert callable(blender_master.unregister)
