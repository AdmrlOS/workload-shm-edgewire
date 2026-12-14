"""Simulated overhead camera, pixel-only detector and grayscale PNG encoder.

Camera coordinates are orthographic. +X points up and +Y points right.
The detector consumes only a contiguous GRAY8 buffer. It never reads arm state.
"""

import functools
import math
import re
import struct
import zlib

W, H = 1280, 720
SCALE = 875  # pixels per metre
RADIUS = 21  # 24 mm radius at this calibration


def _project(x, y, *_):
    return round(W / 2 + y * SCALE), round(H - x * SCALE)


def _span(buf, y, left, right, level):
    left, right = max(left, 0), min(right, W)
    if 0 <= y < H and left < right:
        buf[y * W + left:y * W + right] = bytes([level]) * (right - left)


def _rect(buf, x, y, width, height, level):
    for row in range(y, y + height):
        _span(buf, row, x, x + width, level)


def _disc(buf, x, y, radius, level):
    for dy in range(-radius, radius + 1):
        dx = math.isqrt(radius * radius - dy * dy)
        _span(buf, y + dy, x - dx, x + dx + 1, level)


def _bolt(buf, x, y):
    for radius, level in ((8, 19), (6, 118), (4, 84), (3, 28)):
        _disc(buf, x, y, radius, level)


@functools.lru_cache(maxsize=1)
def _table():
    """Rasterise fixed geometry once. The trough spans ±1.1 rad plus ball clearance."""
    table = bytearray([27]) * (W * H)
    for u in range(28, W, 68):
        _rect(table, u, 0, 1, H, 42)
    for v in range(20, H, 68):
        _rect(table, 0, v, W, 1, 42)
    for v in range(20, H, 136):
        for u in range(28, W, 136):
            _rect(table, u - 4, v, 9, 1, 74)
            _rect(table, u, v - 4, 1, 9, 74)

    # Two concentric rails and an inset lane bounded by the simulator's walls.
    cx = W // 2
    for v in range(H):
        h = H - v
        edge = round(h * math.tan(1.14))
        for outer, inner, level in (
            (658, 502, 14), (651, 508, 109), (649, 510, 68),
            (639, 520, 127), (636, 523, 20), (633, 526, 56),
            (629, 530, 63), (597, 562, 58),
        ):
            if h > outer:
                continue
            a = math.isqrt(max(0, inner * inner - h * h))
            b = min(edge, math.isqrt(outer * outer - h * h))
            _span(table, v, cx - b, cx - a + 1, level)
            _span(table, v, cx + a, cx + b + 1, level)
    for i in range(-32, 33):
        angle = i * math.pi / 90
        for r in range(530, 550 if i % 5 == 0 else 539):
            u = cx + round(r * math.sin(angle))
            v = H - round(r * math.cos(angle))
            _span(table, v, u - 1, u + 2, 118)
        if i % 4 == 0:
            _bolt(table, cx + round(644 * math.sin(angle)), H - round(644 * math.cos(angle)))

    # The placement pad is a square with a circular acceptance mark.
    u, v = _project(.55, .38)
    _rect(table, u - 105, v - 105, 210, 210, 18)
    _rect(table, u - 102, v - 102, 204, 204, 87)
    _rect(table, u - 99, v - 99, 198, 198, 46)
    for radius, level in ((84, 105), (81, 37), (73, 79), (71, 47), (26, 81), (23, 47)):
        _disc(table, u, v, radius, level)
    for s in (-1, 1):
        _rect(table, u + s * 80 - 14, v - 1, 29, 3, 153)
        _rect(table, u - 1, v + s * 80 - 14, 3, 29, 153)
        for t in (-1, 1):
            _bolt(table, u + s * 87, v + t * 87)

    for radius, level in ((163, 14), (156, 99), (153, 45), (118, 30), (99, 78), (91, 43)):
        _disc(table, cx, H, radius, level)
    for i in range(1, 8):
        _bolt(table, cx + round(135 * math.cos(i * math.pi / 8)), H - round(135 * math.sin(i * math.pi / 8)))
    for x in (26, W - 26):
        for y in (26, H - 26):
            _rect(table, x if x < cx else x - 44, y, 44, 3, 173)
            _rect(table, x, y if y < H / 2 else y - 44, 3, 44, 173)
    return bytes(table)


def _capsule(buf, u, v, c, s, half_length, radius, level):
    """Merge the circular end caps with the straight section, one span per row."""
    # The centre line always runs from the lower to the higher row index.
    if s < 0:
        c, s = -c, -s
    dx, dy = round(c * half_length), round(s * half_length)
    for row in range(-dy - radius, dy + radius + 1):
        edges = []
        for x, y in ((-dx, -dy), (dx, dy)):
            if abs(row - y) <= radius:
                span = math.isqrt(radius ** 2 - (row - y) ** 2)
                edges.extend((x - span, x + span))
        if s > 0:
            for k in (-radius, radius):
                if abs(row - k * c) <= s * half_length:
                    edges.append(round((row * c - k) / s))
        if edges:
            _span(buf, v + row, u + min(edges), u + max(edges) + 1, level)


def _gripper(buf, x, y, joints):
    """Orthographic outlines of the two jaws. Keep the reflective marker visible."""
    gap = joints[5] if joints else .06
    yaw = joints[0] - joints[4] if joints else 0
    c, s = math.cos(yaw), math.sin(yaw)
    for side in (-1, 1):
        dist = side * (.5 * gap + .015) * SCALE
        u, v = x + round(dist * s), y - round(dist * c)
        _capsule(buf, u, v, c, s, 23, 10, 16)
        _capsule(buf, u, v, c, s, 22, 7, 168)
        _capsule(buf, u, v, c, s, 12, 7, 126)
        _disc(buf, u, v, 4, 55)


@functools.lru_cache(maxsize=1)
def _sphere():
    """A bright retroreflective rim around a shaded centre."""
    rows = []
    for y in range(-RADIUS, RADIUS + 1):
        width = math.isqrt(RADIUS ** 2 - y ** 2)
        row = bytearray()
        for x in range(-width, width + 1):
            r2 = x * x + y * y
            light = max(0, 1 - math.hypot(x + 7, y + 8) / 29)
            row.append(255 if r2 >= (RADIUS - 2) ** 2 else 208 + round(light * 46))
        rows.append(bytes(row))
    return rows


def draw(buf, state, seq):
    """Render into a GRAY8 slot. The registration strip changes even at rest."""
    buf[:] = _table()
    for bit in range(24):
        _rect(buf, 69 + bit * 7, H - 44, 4, 17, 151 if (seq >> bit) & 1 else 60)
    ball = state.get("ball", {})
    target = ball.get("p")
    if target:
        u, v = _project(*target)
        _disc(buf, u + 5, v + 7, RADIUS + 1, 19)
    if state.get("tool"):
        _gripper(buf, *_project(*state["tool"]), state.get("positions"))
    if target:
        for i, row in enumerate(_sphere()):
            y = v + i - RADIUS
            left = u - len(row) // 2
            first, end = max(0, -left), min(W - left, len(row))
            if 0 <= y < H and first < end:
                start = y * W + left
                buf[start + first:start + end] = row[first:end]


# The saturated rim starts each bright run. Matching a literal first lets CPython
# scan dark regions in C directly against the mapped pages, without a frame copy.
_BRIGHT = re.compile(rb"\xff[\xd0-\xff]*")
_MISS = dict(xy=None, pixel=None, radius=0)


def detect(buf):
    """Find one marker by its bright runs, expected area and calibrated diameter."""
    left, top, right, bottom = W, H, 0, 0
    count = 0
    for match in _BRIGHT.finditer(buf):
        v, u = divmod(match.start(), W)
        n = match.end() - match.start()
        left, right = min(left, u), max(right, u + n - 1)
        top, bottom = min(top, v), max(bottom, v)
        count += n
        if right - left > 2 * RADIUS + 2 or bottom - top > 2 * RADIUS + 2:
            return _MISS.copy()
    if (abs(count - math.pi * RADIUS ** 2) > 80 or
            min(right - left, bottom - top) < 2 * RADIUS - 1):
        return _MISS.copy()
    u, v = (left + right) / 2, (top + bottom) / 2
    if left == 0 or right == W - 1 or top == 0 or bottom == H - 1:
        return _MISS.copy()
    return dict(xy=[(H - v) / SCALE, (u - W / 2) / SCALE],
                pixel=[u, v], radius=(right - left + bottom - top) / 4)


def _chunk(tag, data):
    return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data))


def preview(buf):
    """PNG encoding for the browser only. Each scanline uses filter type 0."""
    header = struct.pack(">IIBBBBB", W, H, 8, 0, 0, 0, 0)
    encoder = zlib.compressobj(level=1)
    parts = []
    for offset in range(0, W * H, W):
        parts.append(encoder.compress(b"\0"))
        parts.append(encoder.compress(buf[offset:offset + W]))
    parts.append(encoder.flush())
    return (b"\x89PNG\r\n\x1a\n" + _chunk(b"IHDR", header) +
            _chunk(b"IDAT", b"".join(parts)) + _chunk(b"IEND", b""))
