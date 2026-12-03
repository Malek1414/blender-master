# SPDX-FileCopyrightText: 2026 Blender Master contributors
# SPDX-License-Identifier: GPL-3.0-or-later
"""Pure-Python media writers for the local server: PNG, PBR maps, GLB, WAV and MP4.

Nothing here needs a GPU, a download or a third-party package. The procedural
backend uses these to produce real, valid files; the ComfyUI backend uses the
PNG reader and the MP4 writer to package frames it receives.
"""

import array
import hashlib
import json
import math
import random
import re
import shutil
import struct
import subprocess
import tempfile
import zlib
from pathlib import Path

# Words in a prompt that pick a palette. Each palette runs dark to light.
PALETTES = {
    "copper": [(46, 26, 16), (122, 66, 38), (184, 115, 51), (96, 160, 130)],
    "patina": [(30, 60, 50), (60, 120, 100), (100, 170, 140), (150, 110, 60)],
    "rust": [(50, 20, 10), (120, 50, 20), (170, 80, 30), (200, 130, 70)],
    "stone": [(50, 50, 52), (95, 94, 90), (140, 138, 130), (185, 182, 172)],
    "rock": [(45, 42, 40), (90, 84, 78), (135, 128, 118), (175, 168, 155)],
    "brick": [(70, 25, 20), (140, 55, 40), (175, 85, 60), (200, 170, 150)],
    "wood": [(55, 30, 15), (110, 65, 30), (160, 105, 55), (200, 150, 95)],
    "moss": [(25, 40, 15), (55, 90, 30), (95, 130, 50), (150, 170, 90)],
    "grass": [(30, 60, 20), (60, 110, 35), (100, 160, 60), (160, 200, 100)],
    "sand": [(140, 110, 70), (190, 160, 110), (220, 195, 150), (240, 225, 190)],
    "snow": [(170, 180, 195), (210, 218, 228), (235, 240, 246), (252, 253, 255)],
    "ice": [(60, 100, 140), (120, 170, 210), (180, 215, 235), (235, 248, 255)],
    "water": [(10, 40, 70), (20, 80, 120), (40, 130, 170), (120, 200, 220)],
    "ocean": [(5, 30, 60), (15, 70, 110), (30, 120, 160), (110, 190, 215)],
    "lava": [(20, 5, 5), (120, 20, 5), (230, 90, 10), (255, 210, 60)],
    "fire": [(40, 5, 0), (170, 40, 0), (250, 130, 20), (255, 230, 120)],
    "marble": [(170, 168, 165), (205, 203, 200), (230, 228, 225), (250, 250, 248)],
    "metal": [(60, 62, 66), (110, 113, 118), (160, 163, 168), (210, 212, 216)],
    "steel": [(55, 60, 66), (105, 112, 120), (155, 162, 170), (205, 210, 216)],
    "gold": [(90, 60, 10), (170, 125, 30), (220, 180, 60), (250, 230, 140)],
    "sky": [(40, 80, 150), (90, 140, 210), (150, 190, 235), (225, 235, 250)],
    "sunset": [(50, 20, 60), (180, 60, 60), (240, 140, 60), (255, 210, 120)],
    "night": [(5, 5, 20), (20, 25, 60), (50, 60, 110), (120, 130, 190)],
    "forest": [(15, 30, 15), (35, 70, 35), (70, 110, 55), (130, 160, 100)],
    "desert": [(120, 70, 40), (190, 130, 80), (225, 180, 120), (245, 220, 170)],
    "concrete": [(80, 80, 80), (120, 120, 118), (160, 160, 156), (195, 195, 190)],
    "fabric": [(40, 30, 60), (80, 60, 110), (130, 100, 160), (190, 170, 210)],
    "leather": [(40, 22, 12), (85, 50, 28), (125, 80, 48), (165, 120, 80)],
    "neon": [(10, 0, 30), (120, 0, 160), (0, 200, 255), (255, 80, 200)],
}
METALLIC_WORDS = ("copper", "metal", "steel", "gold", "iron", "rust", "chrome", "silver", "bronze")


def seed_of(*parts):
    """A stable 32-bit seed from any values (prompt, seed input, index)."""
    text = json.dumps([str(p) for p in parts], ensure_ascii=False)
    return int.from_bytes(hashlib.sha256(text.encode()).digest()[:4], "big")


def palette_for(prompt, seed):
    words = re.findall(r"[a-z]+", (prompt or "").lower())
    for word in words:
        for key, colours in PALETTES.items():
            if word.startswith(key) or key.startswith(word) and len(word) >= 4:
                return colours
    rng = random.Random(seed)
    hue = rng.random()
    out = []
    for step, light in enumerate((0.18, 0.38, 0.6, 0.82)):
        h = (hue + step * 0.04) % 1.0
        out.append(_hsl(h, 0.45 + rng.random() * 0.3, light))
    return out


def is_metallic(prompt):
    text = (prompt or "").lower()
    return any(word in text for word in METALLIC_WORDS)


def _hsl(h, s, light):
    def channel(n):
        k = (n + h * 12) % 12
        a = s * min(light, 1 - light)
        return round(255 * (light - a * max(-1, min(k - 3, 9 - k, 1))))

    return channel(0), channel(8), channel(4)


def _ramp(palette, t):
    t = 0.0 if t < 0 else 1.0 if t > 1 else t
    scaled = t * (len(palette) - 1)
    i = min(int(scaled), len(palette) - 2)
    f = scaled - i
    a, b = palette[i], palette[i + 1]
    return (
        int(a[0] + (b[0] - a[0]) * f),
        int(a[1] + (b[1] - a[1]) * f),
        int(a[2] + (b[2] - a[2]) * f),
    )


# ---------------------------------------------------------------- noise


def tileable_fbm(width, height, seed, *, octaves=5, base=4):
    """Seamless fractal value noise in [0, 1], row-major floats.

    Each octave uses a lattice that wraps at the image edge, so the result
    tiles in both directions.
    """
    rng = random.Random(seed)
    total = [0.0] * (width * height)
    amplitude, norm = 1.0, 0.0
    for octave in range(octaves):
        cells_x = max(1, base * (2**octave) * width // max(width, height))
        cells_y = max(1, base * (2**octave) * height // max(width, height))
        lattice = [rng.random() for _ in range(cells_x * cells_y)]
        xs = []
        for x in range(width):
            gx = x * cells_x / width
            ix = int(gx)
            fx = gx - ix
            xs.append((ix % cells_x, (ix + 1) % cells_x, fx * fx * (3 - 2 * fx)))
        for y in range(height):
            gy = y * cells_y / height
            iy = int(gy)
            fy = gy - iy
            sy = fy * fy * (3 - 2 * fy)
            row0 = (iy % cells_y) * cells_x
            row1 = ((iy + 1) % cells_y) * cells_x
            offset = y * width
            for x, (x0, x1, sx) in enumerate(xs):
                a = lattice[row0 + x0]
                b = lattice[row0 + x1]
                c = lattice[row1 + x0]
                d = lattice[row1 + x1]
                top = a + (b - a) * sx
                bottom = c + (d - c) * sx
                total[offset + x] += (top + (bottom - top) * sy) * amplitude
        norm += amplitude
        amplitude *= 0.5
    lo, hi = min(total), max(total)
    span = (hi - lo) or 1.0
    return [(v - lo) / span for v in total]


# ---------------------------------------------------------------- PNG


def png_bytes(width, height, pixels, channels=3):
    """Encode 8-bit pixels (flat bytes, row-major) as PNG."""
    if channels not in (1, 3, 4):
        raise ValueError("PNG channels must be 1, 3 or 4")
    pixels = bytes(pixels)
    stride = width * channels
    if len(pixels) != stride * height:
        raise ValueError("Pixel buffer does not match the image size")
    raw = bytearray()
    for y in range(height):
        raw.append(0)
        raw += pixels[y * stride : (y + 1) * stride]
    colour = {1: 0, 3: 2, 4: 6}[channels]

    def chunk(kind, data):
        body = kind + data
        return (
            struct.pack(">I", len(data)) + body + struct.pack(">I", zlib.crc32(body) & 0xFFFFFFFF)
        )

    header = struct.pack(">IIBBBBB", width, height, 8, colour, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", header)
        + chunk(b"IDAT", zlib.compress(bytes(raw), 6))
        + chunk(b"IEND", b"")
    )


def read_png(data):
    """Decode a non-interlaced 8-bit PNG to (width, height, rgb bytes).

    Grey, grey+alpha, RGB, RGBA and palette images are converted to RGB.
    Raises ValueError for anything else.
    """
    if not data.startswith(b"\x89PNG\r\n\x1a\n"):
        raise ValueError("Not a PNG file")
    pos, idat, palette = 8, bytearray(), None
    width = height = depth = colour = interlace = None
    while pos + 8 <= len(data):
        (length,) = struct.unpack(">I", data[pos : pos + 4])
        kind = data[pos + 4 : pos + 8]
        body = data[pos + 8 : pos + 8 + length]
        pos += 12 + length
        if kind == b"IHDR":
            width, height, depth, colour, _, _, interlace = struct.unpack(">IIBBBBB", body)
        elif kind == b"PLTE":
            palette = body
        elif kind == b"IDAT":
            idat += body
        elif kind == b"IEND":
            break
    if width is None or depth != 8 or interlace != 0:
        raise ValueError("Only 8-bit non-interlaced PNG images are supported")
    channels = {0: 1, 2: 3, 3: 1, 4: 2, 6: 4}.get(colour)
    if channels is None:
        raise ValueError("Unsupported PNG colour type")
    raw = zlib.decompress(bytes(idat))
    stride = width * channels
    out = bytearray(stride * height)
    prev = bytearray(stride)
    src = 0
    for y in range(height):
        kind = raw[src]
        line = bytearray(raw[src + 1 : src + 1 + stride])
        src += 1 + stride
        if kind == 1:
            for i in range(channels, stride):
                line[i] = (line[i] + line[i - channels]) & 0xFF
        elif kind == 2:
            for i in range(stride):
                line[i] = (line[i] + prev[i]) & 0xFF
        elif kind == 3:
            for i in range(stride):
                left = line[i - channels] if i >= channels else 0
                line[i] = (line[i] + ((left + prev[i]) >> 1)) & 0xFF
        elif kind == 4:
            for i in range(stride):
                a = line[i - channels] if i >= channels else 0
                b = prev[i]
                c = prev[i - channels] if i >= channels else 0
                p = a + b - c
                pa, pb, pc = abs(p - a), abs(p - b), abs(p - c)
                pred = a if pa <= pb and pa <= pc else b if pb <= pc else c
                line[i] = (line[i] + pred) & 0xFF
        elif kind != 0:
            raise ValueError("Invalid PNG filter")
        out[y * stride : (y + 1) * stride] = line
        prev = line
    if colour == 2:
        return width, height, bytes(out)
    rgb = bytearray(width * height * 3)
    for i in range(width * height):
        if colour == 6:
            rgb[i * 3 : i * 3 + 3] = out[i * 4 : i * 4 + 3]
        elif colour == 4:
            rgb[i * 3 : i * 3 + 3] = bytes((out[i * 2],)) * 3
        elif colour == 0:
            rgb[i * 3 : i * 3 + 3] = bytes((out[i],)) * 3
        else:
            index = out[i] * 3
            rgb[i * 3 : i * 3 + 3] = palette[index : index + 3]
    return width, height, bytes(rgb)


def image_size(data):
    """(width, height) of a PNG or JPEG, or None."""
    if data.startswith(b"\x89PNG\r\n\x1a\n") and len(data) >= 24:
        return struct.unpack(">II", data[16:24])
    if data.startswith(b"\xff\xd8"):
        pos = 2
        while pos + 9 < len(data):
            if data[pos] != 0xFF:
                pos += 1
                continue
            marker = data[pos + 1]
            (length,) = struct.unpack(">H", data[pos + 2 : pos + 4])
            if marker in (0xC0, 0xC1, 0xC2):
                h, w = struct.unpack(">HH", data[pos + 5 : pos + 9])
                return w, h
            pos += 2 + length
    return None


def average_colours(rgb, count=4):
    """A dark-to-light palette sampled from an RGB buffer."""
    n = len(rgb) // 3
    if n == 0:
        return None
    step = max(1, n // 4096)
    samples = sorted((rgb[i * 3] + rgb[i * 3 + 1] + rgb[i * 3 + 2], i) for i in range(0, n, step))
    out = []
    for k in range(count):
        chunk = samples[k * len(samples) // count : (k + 1) * len(samples) // count] or samples
        r = sum(rgb[i * 3] for _, i in chunk) // len(chunk)
        g = sum(rgb[i * 3 + 1] for _, i in chunk) // len(chunk)
        b = sum(rgb[i * 3 + 2] for _, i in chunk) // len(chunk)
        out.append((r, g, b))
    return out


def resample_rgb(width, height, rgb, new_width, new_height):
    out = bytearray(new_width * new_height * 3)
    for y in range(new_height):
        sy = min(height - 1, y * height // new_height)
        for x in range(new_width):
            sx = min(width - 1, x * width // new_width)
            s = (sy * width + sx) * 3
            d = (y * new_width + x) * 3
            out[d : d + 3] = rgb[s : s + 3]
    return bytes(out)


def _seam_weights(size, band=1 / 6):
    """Per-position weight of the original image in a 1D wrap blend.

    The original keeps full weight except in a band at each border, where its
    half-offset copy fades in to hide the wrap seam. The copy's own seam lies in the
    middle, where its weight is 0. Weights must not be complementary between x and
    x + size/2: that would make the result repeat every half size.
    """
    width = max(1.0, size * band)
    weights = []
    for i in range(size):
        t = min(1.0, (min(i, size - 1 - i) + 0.5) / width)
        weights.append(t * t * (3 - 2 * t))  # smoothstep keeps the transition soft
    return weights


def make_tileable(width, height, rgb):
    """Make an image wrap seamlessly: blend with a half-offset copy, one axis at a time.

    Blending along x and then along y never places either copy's seam at full weight,
    unlike a single 2D blend, which leaves the offset copy's middle cross visible where
    it reaches the borders.
    """
    wx, wy = _seam_weights(width), _seam_weights(height)
    hx, hy = width // 2, height // 2
    across = bytearray(len(rgb))
    for y in range(height):
        row = y * width
        for x in range(width):
            k = wx[x]
            i = (row + x) * 3
            j = (row + (x + hx) % width) * 3
            across[i] = int(rgb[i] * k + rgb[j] * (1 - k) + 0.5)
            across[i + 1] = int(rgb[i + 1] * k + rgb[j + 1] * (1 - k) + 0.5)
            across[i + 2] = int(rgb[i + 2] * k + rgb[j + 2] * (1 - k) + 0.5)
    out = bytearray(len(rgb))
    for y in range(height):
        k = wy[y]
        row, shifted = y * width, ((y + hy) % height) * width
        for x in range(width):
            i = (row + x) * 3
            j = (shifted + x) * 3
            out[i] = int(across[i] * k + across[j] * (1 - k) + 0.5)
            out[i + 1] = int(across[i + 1] * k + across[j + 1] * (1 - k) + 0.5)
            out[i + 2] = int(across[i + 2] * k + across[j + 2] * (1 - k) + 0.5)
    return bytes(out)


# ---------------------------------------------------------------- images


def procedural_image(prompt, width, height, seed, *, reference=None, strength=0.6):
    """A deterministic picture for a prompt: a lit landscape-like field.

    ``reference`` is an optional (width, height, rgb) image to vary from.
    """
    palette = palette_for(prompt, seed)
    noise = tileable_fbm(width, height, seed, octaves=5, base=3)
    detail = tileable_fbm(width, height, seed + 1, octaves=3, base=24)
    rgb = bytearray(width * height * 3)
    ref = None
    if reference is not None:
        rw, rh, rdata = reference
        ref = resample_rgb(rw, rh, rdata, width, height) if (rw, rh) != (width, height) else rdata
    for y in range(height):
        horizon = y / max(1, height - 1)
        for x in range(width):
            i = y * width + x
            t = 0.55 * noise[i] + 0.25 * horizon + 0.2 * detail[i]
            r, g, b = _ramp(palette, t)
            if ref is not None:
                k = 1.0 - max(0.0, min(1.0, strength))
                j = i * 3
                r = int(ref[j] * k + r * (1 - k))
                g = int(ref[j + 1] * k + g * (1 - k))
                b = int(ref[j + 2] * k + b * (1 - k))
            j = i * 3
            rgb[j], rgb[j + 1], rgb[j + 2] = r, g, b
    return bytes(rgb)


def pbr_maps(prompt, width, height, seed, *, maps=None, base_rgb=None):
    """Seamless base colour plus derived PBR maps.

    Returns {role: (channels, bytes)} where role is one of base, albedo, normal,
    smoothness, metallic, height. The base image is tileable; the other maps
    are computed from its luminance with wrap-around neighbours so they tile too.
    """
    wanted = set(maps or ("basecolor", "normal", "roughness", "metalness", "height"))
    palette = palette_for(prompt, seed)
    if base_rgb is None:
        height_field = tileable_fbm(width, height, seed, octaves=6, base=4)
        base = bytearray(width * height * 3)
        for i, v in enumerate(height_field):
            base[i * 3 : i * 3 + 3] = bytes(_ramp(palette, v))
        base = bytes(base)
    else:
        base = base_rgb
        height_field = [
            (base[i * 3] * 0.299 + base[i * 3 + 1] * 0.587 + base[i * 3 + 2] * 0.114) / 255
            for i in range(width * height)
        ]
    out = {"base": (3, base)}
    if "basecolor" in wanted:
        out["albedo"] = (3, base)
    if "height" in wanted:
        out["height"] = (1, bytes(int(v * 255) for v in height_field))
    if "normal" in wanted:
        strength = 4.0
        normal = bytearray(width * height * 3)
        for y in range(height):
            up = ((y - 1) % height) * width
            down = ((y + 1) % height) * width
            row = y * width
            for x in range(width):
                left = (x - 1) % width
                right = (x + 1) % width
                dx = (height_field[row + right] - height_field[row + left]) * strength
                dy = (height_field[down + x] - height_field[up + x]) * strength
                length = math.sqrt(dx * dx + dy * dy + 1.0)
                j = (row + x) * 3
                normal[j] = int((-dx / length * 0.5 + 0.5) * 255)
                normal[j + 1] = int((dy / length * 0.5 + 0.5) * 255)
                normal[j + 2] = int((1.0 / length * 0.5 + 0.5) * 255)
        out["normal"] = (3, bytes(normal))
    if "roughness" in wanted:
        # Scenario's texture contract ships smoothness (1 - roughness).
        out["smoothness"] = (1, bytes(int(40 + v * 150) for v in height_field))
    if "metalness" in wanted:
        level = 0.85 if is_metallic(prompt) else 0.0
        out["metallic"] = (1, bytes(int(255 * level * (0.6 + 0.4 * v)) for v in height_field))
    return out


# ---------------------------------------------------------------- GLB


def _icosphere(subdivisions):
    t = (1 + 5**0.5) / 2
    verts = [
        (-1, t, 0), (1, t, 0), (-1, -t, 0), (1, -t, 0),
        (0, -1, t), (0, 1, t), (0, -1, -t), (0, 1, -t),
        (t, 0, -1), (t, 0, 1), (-t, 0, -1), (-t, 0, 1),
    ]  # fmt: skip
    verts = [tuple(c / math.sqrt(sum(k * k for k in v)) for c in v) for v in verts]
    faces = [
        (0, 11, 5), (0, 5, 1), (0, 1, 7), (0, 7, 10), (0, 10, 11),
        (1, 5, 9), (5, 11, 4), (11, 10, 2), (10, 7, 6), (7, 1, 8),
        (3, 9, 4), (3, 4, 2), (3, 2, 6), (3, 6, 8), (3, 8, 9),
        (4, 9, 5), (2, 4, 11), (6, 2, 10), (8, 6, 7), (9, 8, 1),
    ]  # fmt: skip
    for _ in range(subdivisions):
        cache, new_faces = {}, []

        def mid(a, b, cache=cache):
            key = (a, b) if a < b else (b, a)
            if key not in cache:
                p = [(verts[a][i] + verts[b][i]) / 2 for i in range(3)]
                n = math.sqrt(sum(c * c for c in p))
                verts.append(tuple(c / n for c in p))
                cache[key] = len(verts) - 1
            return cache[key]

        for a, b, c in faces:
            ab, bc, ca = mid(a, b), mid(b, c), mid(c, a)
            new_faces += [(a, ab, ca), (b, bc, ab), (c, ca, bc), (ab, bc, ca)]
        faces = new_faces
    return verts, faces


def procedural_glb(prompt, seed, *, palette=None, subdivisions=4):
    """A valid binary glTF: a noise-displaced, vertex-coloured blob on its base."""
    palette = palette or palette_for(prompt, seed)
    verts, faces = _icosphere(subdivisions)
    rng = random.Random(seed)
    waves = [
        (rng.uniform(1, 4), rng.uniform(1, 4), rng.uniform(1, 4), rng.uniform(0, 6.28))
        for _ in range(4)
    ]
    positions, heights = [], []
    for x, y, z in verts:
        d = sum(math.sin(a * x + b * y + c * z + p) for a, b, c, p in waves) / len(waves)
        r = 1.0 + 0.18 * d
        positions.append((x * r * 0.5, y * r * 0.5 + 0.5, z * r * 0.5))
        heights.append(d * 0.5 + 0.5)
    normals = [[0.0, 0.0, 0.0] for _ in positions]
    for a, b, c in faces:
        pa, pb, pc = positions[a], positions[b], positions[c]
        u = [pb[i] - pa[i] for i in range(3)]
        v = [pc[i] - pa[i] for i in range(3)]
        n = (u[1] * v[2] - u[2] * v[1], u[2] * v[0] - u[0] * v[2], u[0] * v[1] - u[1] * v[0])
        for k in (a, b, c):
            for i in range(3):
                normals[k][i] += n[i]
    for n in normals:
        length = math.sqrt(sum(c * c for c in n)) or 1.0
        for i in range(3):
            n[i] /= length
    colours = [tuple(c / 255 for c in _ramp(palette, h)) + (1.0,) for h in heights]
    return glb_from_mesh(positions, normals, colours, faces, name=_mesh_name(prompt))


def _mesh_name(prompt):
    words = re.findall(r"[A-Za-z0-9]+", prompt or "")[:4]
    return "_".join(words) or "LocalMesh"


def glb_from_mesh(positions, normals, colours, faces, *, name="Mesh"):
    pos = array.array("f", [c for p in positions for c in p])
    nor = array.array("f", [c for n in normals for c in n])
    col = array.array("f", [c for k in colours for c in k])
    idx = array.array("I", [i for f in faces for i in f])
    for buffer in (pos, nor, col, idx):
        if buffer.itemsize != 4:
            raise RuntimeError("Unexpected array item size")
    import sys

    if sys.byteorder != "little":
        for buffer in (pos, nor, col, idx):
            buffer.byteswap()
    blobs = [pos.tobytes(), nor.tobytes(), col.tobytes(), idx.tobytes()]
    views, offset = [], 0
    for i, blob in enumerate(blobs):
        view = {"buffer": 0, "byteOffset": offset, "byteLength": len(blob)}
        view["target"] = 34963 if i == 3 else 34962
        views.append(view)
        offset += len(blob)
    xs, ys, zs = zip(*positions, strict=True)
    count = len(positions)
    document = {
        "asset": {"version": "2.0", "generator": "Blender Master local server"},
        "scene": 0,
        "scenes": [{"nodes": [0]}],
        "nodes": [{"mesh": 0, "name": name}],
        "meshes": [
            {
                "name": name,
                "primitives": [
                    {
                        "attributes": {"POSITION": 0, "NORMAL": 1, "COLOR_0": 2},
                        "indices": 3,
                        "material": 0,
                    }
                ],
            }
        ],
        "materials": [
            {
                "name": name + "_Material",
                "pbrMetallicRoughness": {
                    "baseColorFactor": [1, 1, 1, 1],
                    "metallicFactor": 0.0,
                    "roughnessFactor": 0.7,
                },
            }
        ],
        "accessors": [
            {
                "bufferView": 0,
                "componentType": 5126,
                "count": count,
                "type": "VEC3",
                "min": [min(xs), min(ys), min(zs)],
                "max": [max(xs), max(ys), max(zs)],
            },
            {"bufferView": 1, "componentType": 5126, "count": count, "type": "VEC3"},
            {"bufferView": 2, "componentType": 5126, "count": count, "type": "VEC4"},
            {"bufferView": 3, "componentType": 5125, "count": len(idx), "type": "SCALAR"},
        ],
        "bufferViews": views,
        "buffers": [{"byteLength": offset}],
    }
    text = json.dumps(document, separators=(",", ":")).encode()
    text += b" " * (-len(text) % 4)
    binary = b"".join(blobs)
    binary += b"\x00" * (-len(binary) % 4)
    total = 12 + 8 + len(text) + 8 + len(binary)
    return (
        struct.pack("<4sII", b"glTF", 2, total)
        + struct.pack("<I4s", len(text), b"JSON")
        + text
        + struct.pack("<I4s", len(binary), b"BIN\x00")
        + binary
    )


# ---------------------------------------------------------------- WAV


def wav_bytes(samples, rate=44100, channels=2):
    """16-bit PCM WAV from interleaved int samples."""
    data = array.array("h", samples)
    import sys

    if sys.byteorder != "little":
        data.byteswap()
    payload = data.tobytes()
    header = struct.pack(
        "<4sI4s4sIHHIIHH4sI",
        b"RIFF",
        36 + len(payload),
        b"WAVE",
        b"fmt ",
        16,
        1,
        channels,
        rate,
        rate * channels * 2,
        channels * 2,
        16,
        b"data",
        len(payload),
    )
    return header + payload


def procedural_music(prompt, seed, seconds=10.0, rate=44100):
    """A short stereo piece: a chord progression with a bass line and plucked arpeggio."""
    seconds = max(1.0, min(float(seconds), 60.0))
    rng = random.Random(seed)
    text = (prompt or "").lower()
    minor = any(w in text for w in ("sad", "dark", "minor", "night", "horror", "calm", "ambient"))
    tempo = 70 if minor or "slow" in text else 110 if "upbeat" not in text else 128
    root = 220.0 * 2 ** (rng.randrange(12) / 12)
    scale = (0, 2, 3, 5, 7, 8, 10) if minor else (0, 2, 4, 5, 7, 9, 11)
    progression = [0, 5, 3, 4] if not minor else [0, 5, 2, 6]
    beat = 60.0 / tempo
    bar = beat * 4
    total = int(seconds * rate)
    left = [0.0] * total
    right = [0.0] * total

    def note(degree, octave=0):
        semis = scale[degree % 7] + 12 * (degree // 7 + octave)
        return root * 2 ** (semis / 12)

    def add(freq, start, length, gain, pan, decay):
        s0 = int(start * rate)
        n = min(int(length * rate), total - s0)
        w = 2 * math.pi * freq / rate
        for k in range(max(0, n)):
            env = math.exp(-decay * k / rate) * min(1.0, k / 200)
            v = gain * env * (math.sin(w * k) + 0.3 * math.sin(2 * w * k))
            left[s0 + k] += v * (1 - pan)
            right[s0 + k] += v * pan

    t, bar_index = 0.0, 0
    while t < seconds:
        degree = progression[bar_index % len(progression)]
        add(note(degree, -1), t, bar, 0.22, 0.5, 1.2)
        for step in range(8):
            pick = degree + (0, 2, 4, 7)[rng.randrange(4)]
            add(note(pick, 1), t + step * beat / 2, beat, 0.12, 0.3 + 0.4 * (step % 2), 6.0)
        t += bar
        bar_index += 1
    fade = int(min(1.0, seconds / 4) * rate)
    samples = array.array("h", bytes(4 * total))
    for k in range(total):
        g = min(1.0, (total - k) / fade) if fade else 1.0
        samples[2 * k] = int(max(-1.0, min(1.0, left[k] * g)) * 30000)
        samples[2 * k + 1] = int(max(-1.0, min(1.0, right[k] * g)) * 30000)
    return wav_bytes(samples, rate, 2)


# ---------------------------------------------------------------- MP4 / H.264


class _Bits:
    def __init__(self):
        self.bits = []

    def u(self, n, value):
        self.bits += [(value >> (n - 1 - i)) & 1 for i in range(n)]

    def ue(self, value):
        code = value + 1
        length = code.bit_length()
        self.bits += [0] * (length - 1)
        self.u(length, code)

    def se(self, value):
        self.ue(2 * value - 1 if value > 0 else -2 * value)

    def align(self, bit=0):
        while len(self.bits) % 8:
            self.bits.append(bit)

    def trailing(self):
        self.bits.append(1)
        self.align()

    def tobytes(self):
        out = bytearray()
        for i in range(0, len(self.bits), 8):
            byte = 0
            for b in self.bits[i : i + 8]:
                byte = (byte << 1) | b
            out.append(byte)
        return bytes(out)


_EMULATION = re.compile(b"\x00\x00(?=[\x00-\x03])")


def _nal(header, rbsp):
    return bytes((header,)) + _EMULATION.sub(b"\x00\x00\x03", rbsp)


def _sps(mbs_w, mbs_h):
    b = _Bits()
    b.u(8, 66)  # Baseline
    b.u(8, 0xC0)  # constraint_set0 and set1: constrained baseline
    b.u(8, 31)  # level 3.1
    b.ue(0)  # seq_parameter_set_id
    b.ue(0)  # log2_max_frame_num_minus4
    b.ue(2)  # pic_order_cnt_type
    b.ue(0)  # max_num_ref_frames
    b.u(1, 0)  # gaps_in_frame_num_value_allowed_flag
    b.ue(mbs_w - 1)
    b.ue(mbs_h - 1)
    b.u(1, 1)  # frame_mbs_only_flag
    b.u(1, 1)  # direct_8x8_inference_flag
    b.u(1, 0)  # frame_cropping_flag
    b.u(1, 0)  # vui_parameters_present_flag
    b.trailing()
    return _nal(0x67, b.tobytes())


def _pps():
    b = _Bits()
    b.ue(0)  # pic_parameter_set_id
    b.ue(0)  # seq_parameter_set_id
    b.u(1, 0)  # CAVLC
    b.u(1, 0)  # bottom_field_pic_order_in_frame_present_flag
    b.ue(0)  # num_slice_groups_minus1
    b.ue(0)
    b.ue(0)
    b.u(1, 0)  # weighted_pred_flag
    b.u(2, 0)  # weighted_bipred_idc
    b.se(0)  # pic_init_qp_minus26
    b.se(0)  # pic_init_qs_minus26
    b.se(0)  # chroma_qp_index_offset
    b.u(1, 1)  # deblocking_filter_control_present_flag
    b.u(1, 0)  # constrained_intra_pred_flag
    b.u(1, 0)  # redundant_pic_cnt_present_flag
    b.trailing()
    return _nal(0x68, b.tobytes())


def _yuv420(width, height, rgb):
    y_plane = bytearray(width * height)
    u_plane = bytearray((width // 2) * (height // 2))
    v_plane = bytearray((width // 2) * (height // 2))
    for i in range(width * height):
        r, g, b = rgb[i * 3], rgb[i * 3 + 1], rgb[i * 3 + 2]
        y_plane[i] = min(235, max(16, (66 * r + 129 * g + 25 * b + 128) // 256 + 16))
    for cy in range(height // 2):
        for cx in range(width // 2):
            r = g = b = 0
            for dy in (0, 1):
                for dx in (0, 1):
                    j = ((cy * 2 + dy) * width + cx * 2 + dx) * 3
                    r += rgb[j]
                    g += rgb[j + 1]
                    b += rgb[j + 2]
            r, g, b = r // 4, g // 4, b // 4
            k = cy * (width // 2) + cx
            u_plane[k] = min(240, max(16, (-38 * r - 74 * g + 112 * b + 128) // 256 + 128))
            v_plane[k] = min(240, max(16, (112 * r - 94 * g - 18 * b + 128) // 256 + 128))
    return y_plane, u_plane, v_plane


def _idr_slice(width, height, rgb, idr_id):
    """One IDR picture where every macroblock is I_PCM (uncompressed samples)."""
    y_plane, u_plane, v_plane = _yuv420(width, height, rgb)
    b = _Bits()
    b.ue(0)  # first_mb_in_slice
    b.ue(7)  # slice_type: I, all slices
    b.ue(0)  # pic_parameter_set_id
    b.u(4, 0)  # frame_num
    b.ue(idr_id)  # idr_pic_id
    b.u(1, 0)  # no_output_of_prior_pics_flag
    b.u(1, 0)  # long_term_reference_flag
    b.se(0)  # slice_qp_delta
    b.ue(1)  # disable_deblocking_filter_idc
    b.ue(25)  # first mb_type: I_PCM
    b.align()
    out = bytearray(b.tobytes())
    half = width // 2
    first = True
    for my in range(height // 16):
        for mx in range(width // 16):
            if not first:
                out += b"\x0d\x00"  # ue(25) then pcm_alignment_zero_bits
            first = False
            for row in range(16):
                start = (my * 16 + row) * width + mx * 16
                out += y_plane[start : start + 16]
            for plane in (u_plane, v_plane):
                for row in range(8):
                    start = (my * 8 + row) * half + mx * 8
                    out += plane[start : start + 8]
    out.append(0x80)  # rbsp_stop_one_bit and alignment
    return _nal(0x65, bytes(out))


def _box(kind, *parts):
    payload = b"".join(parts)
    return struct.pack(">I4s", 8 + len(payload), kind) + payload


def _full(kind, version, flags, *parts):
    return _box(kind, struct.pack(">I", (version << 24) | flags), *parts)


_MATRIX = struct.pack(">9I", 0x10000, 0, 0, 0, 0x10000, 0, 0, 0, 0x40000000)


def mp4_from_samples(width, height, fps, sps, pps, samples):
    """Wrap length-prefixed H.264 access units in an ISO base media file."""
    timescale, delta = fps * 1000, 1000
    duration = len(samples) * delta
    avcc = _box(
        b"avcC",
        bytes((1, sps[1], sps[2], sps[3], 0xFF, 0xE1)),
        struct.pack(">H", len(sps)),
        sps,
        b"\x01",
        struct.pack(">H", len(pps)),
        pps,
    )
    avc1 = _box(
        b"avc1",
        b"\x00" * 6,
        struct.pack(">H", 1),
        b"\x00" * 16,
        struct.pack(">HH", width, height),
        struct.pack(">II", 0x480000, 0x480000),
        b"\x00" * 4,
        struct.pack(">H", 1),
        b"\x00" * 32,
        struct.pack(">Hh", 0x18, -1),
        avcc,
    )
    ftyp = _box(b"ftyp", b"isom", struct.pack(">I", 512), b"isomiso2avc1mp41")
    mdat_payload = b"".join(samples)
    mdat = _box(b"mdat", mdat_payload)
    chunk_offset = len(ftyp) + 8
    stbl = _box(
        b"stbl",
        _full(b"stsd", 0, 0, struct.pack(">I", 1), avc1),
        _full(b"stts", 0, 0, struct.pack(">III", 1, len(samples), delta)),
        _full(b"stsc", 0, 0, struct.pack(">IIII", 1, 1, len(samples), 1)),
        _full(
            b"stsz",
            0,
            0,
            struct.pack(">II", 0, len(samples)),
            b"".join(struct.pack(">I", len(s)) for s in samples),
        ),
        _full(b"stco", 0, 0, struct.pack(">II", 1, chunk_offset)),
    )
    minf = _box(
        b"minf",
        _full(b"vmhd", 0, 1, struct.pack(">HHHH", 0, 0, 0, 0)),
        _box(b"dinf", _full(b"dref", 0, 0, struct.pack(">I", 1), _full(b"url ", 0, 1))),
        stbl,
    )
    mdia = _box(
        b"mdia",
        _full(b"mdhd", 0, 0, struct.pack(">IIIIHH", 0, 0, timescale, duration, 0x55C4, 0)),
        _full(b"hdlr", 0, 0, b"\x00" * 4, b"vide", b"\x00" * 12, b"VideoHandler\x00"),
        minf,
    )
    movie_duration = duration * 1000 // timescale
    tkhd = _full(
        b"tkhd",
        0,
        3,
        struct.pack(">IIIII", 0, 0, 1, 0, movie_duration),
        b"\x00" * 8,
        struct.pack(">hhhH", 0, 0, 0, 0),
        _MATRIX,
        struct.pack(">II", width << 16, height << 16),
    )
    mvhd = _full(
        b"mvhd",
        0,
        0,
        struct.pack(">IIII", 0, 0, 1000, movie_duration),
        struct.pack(">IH", 0x10000, 0x100),
        b"\x00" * 10,
        _MATRIX,
        b"\x00" * 24,
        struct.pack(">I", 2),
    )
    moov = _box(b"moov", mvhd, _box(b"trak", tkhd, mdia))
    return ftyp + mdat + moov


def pcm_h264_mp4(width, height, fps, frames):
    """Encode RGB frames as a valid H.264 Baseline MP4 using I_PCM macroblocks.

    Every decoder that reads H.264 plays it; files are large because the
    samples are stored uncompressed. Width and height must be multiples of 16.
    """
    if width % 16 or height % 16:
        raise ValueError("Width and height must be multiples of 16")
    sps, pps = _sps(width // 16, height // 16), _pps()
    samples = []
    for index, rgb in enumerate(frames):
        nal = _idr_slice(width, height, rgb, index % 2)
        samples.append(struct.pack(">I", len(nal)) + nal)
    return mp4_from_samples(width, height, fps, sps, pps, samples)


def ffmpeg_path():
    return shutil.which("ffmpeg")


def encode_mp4(width, height, fps, frames):
    """Prefer a local ffmpeg (small H.264 files); fall back to the pure-Python encoder."""
    frames = list(frames)
    tool = ffmpeg_path()
    if tool:
        with tempfile.TemporaryDirectory(prefix="blender-master-mp4-") as temporary:
            target = Path(temporary) / "out.mp4"
            command = [
                tool, "-hide_banner", "-loglevel", "error", "-y",
                "-f", "rawvideo", "-pix_fmt", "rgb24", "-s", f"{width}x{height}",
                "-r", str(fps), "-i", "-",
                "-c:v", "libx264", "-pix_fmt", "yuv420p", "-movflags", "+faststart",
                str(target),
            ]  # fmt: skip
            try:
                subprocess.run(command, input=b"".join(frames), check=True, timeout=600)
                return target.read_bytes()
            except (OSError, subprocess.SubprocessError):
                pass
    return pcm_h264_mp4(width, height, fps, frames)


def procedural_frames(prompt, width, height, seed, count, *, first=None):
    """Animated frames: a seamless noise field drifting under a shifting light."""
    palette = palette_for(prompt, seed)
    field = tileable_fbm(width, height, seed, octaves=5, base=3)
    if first is not None:
        fw, fh, frgb = first
        frgb = resample_rgb(fw, fh, frgb, width, height) if (fw, fh) != (width, height) else frgb
    else:
        frgb = None
    for f in range(count):
        phase = f / max(1, count)
        shift_x = int(phase * width * 0.25)
        shift_y = int(phase * height * 0.1)
        light = 0.9 + 0.2 * math.sin(phase * 2 * math.pi)
        rgb = bytearray(width * height * 3)
        for y in range(height):
            sy = ((y + shift_y) % height) * width
            for x in range(width):
                v = field[sy + (x + shift_x) % width]
                r, g, b = _ramp(palette, 0.6 * v + 0.4 * y / height)
                if frgb is not None:
                    j = (y * width + x) * 3
                    k = 0.65
                    r = int(frgb[j] * k + r * (1 - k))
                    g = int(frgb[j + 1] * k + g * (1 - k))
                    b = int(frgb[j + 2] * k + b * (1 - k))
                j = (y * width + x) * 3
                rgb[j] = min(255, int(r * light))
                rgb[j + 1] = min(255, int(g * light))
                rgb[j + 2] = min(255, int(b * light))
        yield bytes(rgb)


# ---------------------------------------------------------------- control clips


def video_probe(data):
    """(width, height, fps, frame_count) of an encoded clip, read with a local ffprobe/ffmpeg."""
    tool = ffmpeg_path()
    if not tool:
        raise ValueError("Reading a video clip needs ffmpeg on this computer")
    probe = shutil.which("ffprobe") or str(Path(tool).with_name("ffprobe"))
    with tempfile.TemporaryDirectory(prefix="blender-master-probe-") as temporary:
        source = Path(temporary) / "in.mp4"
        source.write_bytes(data)
        try:
            reply = subprocess.run(
                [
                    probe,
                    "-v",
                    "error",
                    "-select_streams",
                    "v:0",
                    "-count_frames",
                    "-show_entries",
                    "stream=width,height,r_frame_rate,nb_read_frames",
                    "-of",
                    "json",
                    str(source),
                ],  # fmt: skip
                check=True,
                capture_output=True,
                timeout=120,
            )
            stream = json.loads(reply.stdout)["streams"][0]
        except (OSError, subprocess.SubprocessError, ValueError, KeyError, IndexError) as error:
            raise ValueError("The clip is not a readable video") from error
    num, _, den = str(stream.get("r_frame_rate", "24/1")).partition("/")
    fps = float(num) / float(den or 1) if float(den or 1) else 24.0
    return int(stream["width"]), int(stream["height"]), fps, int(stream.get("nb_read_frames") or 0)


def control_size(width, height, long_side=832):
    """The generation size for a clip of this shape: the long side given, both multiples of 16."""
    if width <= 0 or height <= 0:
        return long_side, long_side * 9 // 16 // 16 * 16
    scale = long_side / max(width, height)
    w = max(16, round(width * scale / 16) * 16)
    h = max(16, round(height * scale / 16) * 16)
    return w, h


def wan_length(frames, limit=81):
    """The longest Wan frame count (4n + 1) that fits in `frames`, at most `limit`."""
    frames = max(1, min(int(frames), limit))
    return (frames - 1) // 4 * 4 + 1


def decode_video(data, width, height, fps, max_frames):
    """Frames of a clip as RGB bytes, resampled to `fps` and scaled/cropped to width x height."""
    tool = ffmpeg_path()
    if not tool:
        raise ValueError("Reading a video clip needs ffmpeg on this computer")
    with tempfile.TemporaryDirectory(prefix="blender-master-decode-") as temporary:
        source = Path(temporary) / "in.mp4"
        source.write_bytes(data)
        command = [
            tool, "-hide_banner", "-loglevel", "error", "-i", str(source),
            "-vf", (
                f"fps={fps},scale={width}:{height}:force_original_aspect_ratio=increase,"
                f"crop={width}:{height}"
            ),
            "-frames:v", str(int(max_frames)), "-f", "rawvideo", "-pix_fmt", "rgb24", "-",
        ]  # fmt: skip
        try:
            raw = subprocess.run(command, check=True, capture_output=True, timeout=600).stdout
        except (OSError, subprocess.SubprocessError) as error:
            raise ValueError("The clip is not a readable video") from error
    size = width * height * 3
    return [raw[i : i + size] for i in range(0, len(raw) - size + 1, size)]


def tint_depth(rgb, palette, *, fog=(0.82, 0.86, 0.9)):
    """Colour a depth frame (white near, black far) with a palette and a far-away haze."""
    out = bytearray(len(rgb))
    fog = tuple(int(255 * c) for c in fog)
    table = []
    for value in range(256):
        near = value / 255
        r, g, b = _ramp(palette, 0.25 + 0.7 * near)
        haze = (1 - near) ** 2 * 0.85
        table.append(
            bytes(
                (
                    int(r * (1 - haze) + fog[0] * haze),
                    int(g * (1 - haze) + fog[1] * haze),
                    int(b * (1 - haze) + fog[2] * haze),
                )
            )
        )
    for i in range(0, len(rgb) - 2, 3):
        out[i : i + 3] = table[rgb[i]]
    return bytes(out)
