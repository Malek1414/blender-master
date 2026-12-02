# SPDX-FileCopyrightText: 2026 Blender Master contributors
# SPDX-License-Identifier: GPL-3.0-or-later
"""The fixed depth range and inverse-depth mapping of a depth-pass capture."""

import pytest

from blender_master.core.scene import depth_range as dr


def test_range_pads_the_measured_depths_inside_the_clip_range():
    near, far = dr.depth_range([2.0, 5.0, 40.0, -3.0], 0.1, 1000)
    assert near == pytest.approx(1.7) and far == pytest.approx(42.0)


def test_range_stays_inside_the_camera_clip_range():
    near, far = dr.depth_range([0.05, 5000], 0.1, 100)
    assert 0.1 <= near < far <= 100


def test_an_empty_view_still_gives_a_usable_range():
    near, far = dr.depth_range([], 0.1, 100)
    assert 0 < near < far <= 100
    near, far = dr.depth_range([-1.0], 0.1, 100)  # everything behind the camera
    assert 0 < near < far


def test_a_flat_view_keeps_a_range_around_it():
    near, far = dr.depth_range([4.0, 4.0], 0.1, 100)
    assert near < 4.0 < far


@pytest.mark.parametrize(("near", "far"), [(1.0, 10.0), (0.5, 300.0)])
def test_inverse_depth_is_one_near_zero_far_and_falls_off(near, far):
    a, b = dr.inverse_depth_weights(near, far)
    value = lambda z: a / z + b  # noqa: E731
    assert value(near) == pytest.approx(1.0) and value(far) == pytest.approx(0.0, abs=1e-12)
    middle = (near + far) / 2
    assert 0 < value(middle) < 0.5  # disparity: near detail gets most of the grey levels


def test_inverse_depth_needs_an_ordered_positive_range():
    with pytest.raises(ValueError):
        dr.inverse_depth_weights(0, 10)
    with pytest.raises(ValueError):
        dr.inverse_depth_weights(10, 5)


def test_sampled_frames_cover_both_ends():
    assert dr.sample_frames(1, 5) == [1, 2, 3, 4, 5]
    frames = dr.sample_frames(1, 240, 24)
    assert frames[0] == 1 and frames[-1] == 240 and len(frames) == 24
    assert dr.sample_frames(7, 7) == [7]
