# SPDX-FileCopyrightText: 2026 Blender Master contributors
# SPDX-License-Identifier: GPL-3.0-or-later
"""The depth range of a depth-pass capture, chosen once for the whole clip.

A depth pass is inverse depth (disparity), white near and black far, as the depth
maps video models learn from: v = a / z + b, 1 at `near`, 0 at `far`. One range for
every frame keeps the clip from flickering as objects move in and out of view.
"""

PAD = 0.05
NEAR_PAD = 0.15  # rays sample the frame; leave room for surfaces nearer than any ray hit


def depth_range(depths, clip_start, clip_end, pad=PAD, near_pad=NEAR_PAD):
    """(near, far) around the camera-space depths in front of the lens, inside the clip range."""
    clip_start = max(float(clip_start), 1e-4)
    clip_end = max(float(clip_end), clip_start * 2)
    front = [float(d) for d in depths if d is not None and float(d) > clip_start]
    if not front:
        return clip_start, min(clip_end, clip_start * 1000)
    near = min(max(clip_start, min(front) * (1 - near_pad)), clip_end / 2)
    far = min(clip_end, max(front) * (1 + pad))
    if far <= near * 1.01:
        far = min(clip_end, near * 1.5)
    return near, far


def inverse_depth_weights(near, far):
    """(a, b) so that a / z + b is 1 at `near` and 0 at `far`."""
    if not 0 < near < far:
        raise ValueError("near must be positive and below far")
    a = 1.0 / (1.0 / near - 1.0 / far)
    return a, -a / far


def sample_frames(start, end, count=24):
    """Up to `count` evenly spread frames of [start, end], both ends included."""
    start, end = int(start), int(end)
    if end <= start:
        return [start]
    if end - start + 1 <= count:
        return list(range(start, end + 1))
    step = (end - start) / (count - 1)
    return sorted({round(start + i * step) for i in range(count)})
