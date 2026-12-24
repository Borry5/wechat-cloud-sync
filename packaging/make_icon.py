#!/usr/bin/env python3
"""Generate a clean 1024x1024 macOS app icon PNG using pure Python stdlib."""

from __future__ import annotations

import math
import struct
import sys
import zlib
from pathlib import Path


def _chunk(ctype: bytes, data: bytes) -> bytes:
    crc = zlib.crc32(ctype + data) & 0xFFFFFFFF
    return struct.pack(">I", len(data)) + ctype + data + struct.pack(">I", crc)


def _clamp(v: float, lo: float = 0.0, hi: float = 1.0) -> float:
    return lo if v < lo else (hi if v > hi else v)


def _smooth(edge0: float, edge1: float, x: float) -> float:
    t = _clamp((x - edge0) / (edge1 - edge0))
    return t * t * (3.0 - 2.0 * t)


def _lerp(a: float, b: float, t: float) -> float:
    return a + (b - a) * t


def render_icon(out_png: Path, size: int = 512) -> None:
    """Render sleek dark-slate squircle icon with cyan-emerald cloud/sync bubble glyph."""
    raw = bytearray()
    cx = (size - 1) * 0.5
    cy = (size - 1) * 0.5
    half = size * 0.415
    corner = size * 0.19

    for y in range(size):
        raw.append(0)  # PNG filter type 0
        ny = y / (size - 1)
        for x in range(size):
            nx = x / (size - 1)
            # Rounded-square SDF for macOS icon body
            dx = abs(x - cx) - (half - corner)
            dy = abs(y - cy) - (half - corner)
            sdf_box = math.hypot(max(dx, 0.0), max(dy, 0.0)) + min(max(dx, dy), 0.0) - corner
            alpha = 1.0 - _smooth(-1.5, 1.5, sdf_box)
            if alpha <= 0.001:
                raw.extend((0, 0, 0, 0))
                continue

            # Dark navy-indigo diagonal gradient base
            t = _clamp(0.55 * ny + 0.45 * nx)
            r = _lerp(13, 20, t)
            g = _lerp(24, 34, t)
            b = _lerp(48, 66, t)

            # Soft radial cyan glow at top-left and emerald glow bottom-right
            d_glow1 = math.hypot(nx - 0.30, ny - 0.28)
            g1 = max(0.0, 1.0 - d_glow1 / 0.65) ** 2 * 0.45
            r = _lerp(r, 56, g1)
            g = _lerp(g, 189, g1)
            b = _lerp(b, 248, g1)

            d_glow2 = math.hypot(nx - 0.72, ny - 0.75)
            g2 = max(0.0, 1.0 - d_glow2 / 0.58) ** 2 * 0.36
            r = _lerp(r, 16, g2)
            g = _lerp(g, 185, g2)
            b = _lerp(b, 129, g2)

            # Subtle inner border highlight
            edge_band = 1.0 - _smooth(0.0, 3.0, abs(sdf_box + 2.0))
            r = _lerp(r, 255, edge_band * 0.16)
            g = _lerp(g, 255, edge_band * 0.16)
            b = _lerp(b, 255, edge_band * 0.16)

            # Outer sync orbit ring
            dr = math.hypot(nx - 0.5, ny - 0.5)
            ring = (1.0 - _smooth(0.011, 0.018, abs(dr - 0.275)))
            ang = math.atan2(ny - 0.5, nx - 0.5)
            # Leave two subtle gaps to evoke rotating sync arrows
            if abs(ang - 0.35) < 0.24 or abs(ang + 2.79) < 0.24:
                ring = 0.0
            if ring > 0.0:
                rt = _clamp((nx + ny) * 0.5)
                r = _lerp(r, _lerp(56, 52, rt), ring * 0.92)
                g = _lerp(g, _lerp(189, 211, rt), ring * 0.92)
                b = _lerp(b, _lerp(248, 153, rt), ring * 0.92)

            # Center chat bubble (rounded ellipse + tiny tail)
            bx = (nx - 0.495) / 0.165
            by = (ny - 0.485) / 0.13
            d_bub = math.hypot(bx, by) - 1.0
            # Tail triangle approximation bottom-left
            tx = nx - 0.375
            ty = ny - 0.585
            in_tail = (tx >= -0.025 and tx <= 0.045 and ty >= -0.045 and ty <= 0.03 and (ty <= 0.025 - tx * 0.7))
            bub_m = 1.0 - _smooth(-0.04, 0.04, d_bub)
            if in_tail:
                bub_m = max(bub_m, 0.96)
            if bub_m > 0.0:
                bt = _clamp((nx - 0.32) / 0.36)
                r = _lerp(r, _lerp(224, 255, bt), bub_m * 0.96)
                g = _lerp(g, _lerp(242, 255, bt), bub_m * 0.96)
                b = _lerp(b, _lerp(254, 255, bt), bub_m * 0.96)

                # Three dots inside bubble representing encrypted chat stream
                for dx_c in (0.435, 0.495, 0.555):
                    dd = math.hypot(nx - dx_c, ny - 0.485)
                    dot = 1.0 - _smooth(0.018, 0.024, dd)
                    if dot > 0.0:
                        r = _lerp(r, 14, dot)
                        g = _lerp(g, 116, dot)
                        b = _lerp(b, 144, dot)

            raw.extend((int(_clamp(r, 0, 255)), int(_clamp(g, 0, 255)), int(_clamp(b, 0, 255)), int(_clamp(alpha * 255, 0, 255))))

    ihdr = struct.pack(">IIBBBBB", size, size, 8, 6, 0, 0, 0)
    idat = zlib.compress(bytes(raw), level=6)
    png = b"\x89PNG\r\n\x1a\n" + _chunk(b"IHDR", ihdr) + _chunk(b"IDAT", idat) + _chunk(b"IEND", b"")
    out_png.parent.mkdir(parents=True, exist_ok=True)
    out_png.write_bytes(png)


if __name__ == "__main__":
    dest = Path(sys.argv[1]) if len(sys.argv) > 1 else Path("AppIcon.png")
    sz = int(sys.argv[2]) if len(sys.argv) > 2 else 512
    render_icon(dest, sz)
    print(f"Wrote {dest} ({sz}x{sz})")
