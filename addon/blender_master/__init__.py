# SPDX-FileCopyrightText: 2026 Scenario Inc.
# SPDX-License-Identifier: GPL-3.0-or-later
"""Scenario for Blender.

Entry point of the extension. Imports of bpy stay inside register/unregister
so that `blender_master.core` is importable from plain Python (unit tests, tooling).
"""

__version__ = "0.13.1"  # x-release-please-version


def register():
    from .blender import job_session, registry

    registry.register()
    job_session.register()


def unregister():
    from .blender import job_session, registry

    job_session.unregister()
    registry.unregister()
