#!/usr/bin/env python3
"""Generate original geometric Looper brand icons for macOS and iOS.

Uses only the Python standard library (plus macOS ``sips`` and ``iconutil`` when
building ``.icns``) so icon regeneration works reproducibly with zero third-party
dependencies.

Outputs:
  - desktop/assets/icon.png (1024x1024 RGBA, macOS squircle with subtle highlight)
  - desktop/assets/icon.icns (multi-resolution macOS icon bundle)
  - mobile/ios/LooperApp/Assets.xcassets/AppIcon.appiconset/AppIcon-1024.png
    (1024x1024 strictly opaque RGB, zero alpha channel for App Store Connect ITMS-90717)
"""

from __future__ import annotations

import argparse
import math
import platform
import shutil
import struct
import subprocess
import tempfile
import zlib
from pathlib import Path

PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
SIZE = 1024


def _png_chunk(chunk_type: bytes, data: bytes) -> bytes:
    crc = zlib.crc32(chunk_type)
    crc = zlib.crc32(data, crc) & 0xFFFFFFFF
    return struct.pack(">I", len(data)) + chunk_type + data + struct.pack(">I", crc)


def _encode_png(width: int, height: int, color_type: int, raw_rows: bytes) -> bytes:
    ihdr = struct.pack(">IIBBBBB", width, height, 8, color_type, 0, 0, 0)
    idat = zlib.compress(raw_rows, level=6)
    return (
        PNG_SIGNATURE
        + _png_chunk(b"IHDR", ihdr)
        + _png_chunk(b"IDAT", idat)
        + _png_chunk(b"IEND", b"")
    )


def _clamp01(v: float) -> float:
    if v <= 0.0:
        return 0.0
    if v >= 1.0:
        return 1.0
    return v


def _smoothstep(edge0: float, edge1: float, x: float) -> float:
    t = _clamp01((x - edge0) / (edge1 - edge0))
    return t * t * (3.0 - 2.0 * t)


def _render_icon(size: int, *, macos_squircle: bool) -> bytes:
    """Render the Looper geometric icon as raw PNG scanlines.

    Returns RGBA scanlines (color_type=6) when ``macos_squircle=True`` and
    strictly opaque RGB scanlines (color_type=2) when ``macos_squircle=False``.
    """
    half = size * 0.5
    inv_half = 1.0 / half
    # Geometric infinity-loop parameters in normalized coordinates [-1, 1]:
    # Two circles at (+/-cx, 0) of radius R bridged cleanly by +/-45 deg tangents
    # passing through (0, 0), giving G1 continuity and uniform ribbon width.
    if macos_squircle:
        loop_r = 0.235
        stroke_half = 0.056
    else:
        # iOS full-bleed square has no outer shadow margin so emblem sits slightly bolder.
        loop_r = 0.270
        stroke_half = 0.064

    sqrt2 = math.sqrt(2.0)
    cx = loop_r * sqrt2
    split_x = cx * 0.5  # = loop_r / sqrt(2), exact tangent point x-coordinate
    aa_px = 2.0 / size  # ~1px anti-aliasing band in normalized coords

    # Squircle (superellipse-like rounded box) geometry for macOS:
    # Standard macOS icon occupies ~80.5% of the 1024px canvas (824x824) with corner radius ~186px.
    sq_half = 0.805
    sq_rad = 0.362
    sq_inner = sq_half - sq_rad
    shadow_offset_y = 0.032

    # Brand palette
    # Background charcoal #18181B with subtle vertical gradient #1F1F26 -> #131317
    bg_top = (31.0, 31.0, 38.0)
    bg_bot = (19.0, 19.0, 23.0)
    # Luminous indigo #6366F1 -> electric sky cyan #38BDF8
    c_left = (99.0, 102.0, 241.0)
    c_mid = (79.0, 146.0, 248.0)
    c_right = (56.0, 189.0, 248.0)

    # Precompute loop bounding box for fast rejection of far pixels
    max_x = cx + loop_r + stroke_half + 0.32
    max_y = loop_r + stroke_half + 0.32
    inv_span_x = 1.0 / (2.0 * (cx + loop_r))
    span_x_min = -(cx + loop_r)

    bytes_per_pixel = 4 if macos_squircle else 3
    row_stride = 1 + size * bytes_per_pixel
    buf = bytearray(size * row_stride)

    hypot = math.hypot
    exp = math.exp
    fabs = math.fabs
    sqrt = math.sqrt
    inv_sqrt2 = 1.0 / sqrt2

    for py in range(size):
        row_base = py * row_stride
        buf[row_base] = 0  # PNG filter type 0 (None)
        ny = (py + 0.5) * inv_half - 1.0  # [-1, 1], top=-1, bottom=+1
        bg_t = (ny + 1.0) * 0.5
        base_r = bg_top[0] + (bg_bot[0] - bg_top[0]) * bg_t
        base_g = bg_top[1] + (bg_bot[1] - bg_top[1]) * bg_t
        base_b = bg_top[2] + (bg_bot[2] - bg_top[2]) * bg_t

        in_loop_y = fabs(ny) <= max_y
        abs_ny = fabs(ny)

        # Precompute y components for squircle SDF
        if macos_squircle:
            qy = abs_ny - sq_inner
            qy_pos = qy if qy > 0.0 else 0.0
            qy_sh = fabs(ny - shadow_offset_y) - sq_inner
            qy_sh_pos = qy_sh if qy_sh > 0.0 else 0.0

        off = row_base + 1
        for px in range(size):
            nx = (px + 0.5) * inv_half - 1.0
            abs_nx = fabs(nx)

            if macos_squircle:
                qx = abs_nx - sq_inner
                qx_pos = qx if qx > 0.0 else 0.0
                if qx_pos > 0.0 or qy_pos > 0.0:
                    sd_sq = hypot(qx_pos, qy_pos) - sq_rad
                else:
                    sd_sq = (qx if qx > qy else qy) - sq_rad

                # Outside squircle: render soft drop shadow and transparent background
                if sd_sq > aa_px:
                    qx_sh = abs_nx - sq_inner
                    qx_sh_pos = qx_sh if qx_sh > 0.0 else 0.0
                    if qx_sh_pos > 0.0 or qy_sh_pos > 0.0:
                        sd_sh = hypot(qx_sh_pos, qy_sh_pos) - sq_rad
                    else:
                        sd_sh = (qx_sh if qx_sh > qy_sh else qy_sh) - sq_rad
                    if sd_sh < 0.14:
                        sh_alpha = 0.34 * exp(-((sd_sh if sd_sh > 0.0 else 0.0) / 0.052) ** 2)
                        buf[off] = 6
                        buf[off + 1] = 6
                        buf[off + 2] = 10
                        buf[off + 3] = int(sh_alpha * 255.0 + 0.5)
                    off += 4
                    continue

            # Subtle ambient indigo-cyan radial vignette on charcoal backdrop
            rad2 = nx * nx * 0.65 + ny * ny * 1.1
            amb = 0.16 * exp(-rad2 * 2.4)
            r = base_r + amb * 48.0
            g = base_g + amb * 68.0
            b = base_b + amb * 118.0

            if in_loop_y and abs_nx <= max_x:
                # Exact SDF to the G1-continuous infinity loop composed of:
                # 1. Left circular arc centered at (-cx, 0) for x <= -split_x
                # 2. Right circular arc centered at (+cx, 0) for x >= +split_x
                # 3. Over-strand diagonal from (-split_x, -split_x) to (+split_x, +split_x)
                # 4. Under-strand diagonal from (-split_x, +split_x) to (+split_x, -split_x)
                #
                # Distance to the two diagonal line segments:
                # Strand A (over, slope +1, y = x): u_a = (nx + ny)/sqrt2, v_a = (ny - nx)/sqrt2
                u_a = (nx + ny) * inv_sqrt2
                if u_a < -loop_r:
                    du_a = u_a + loop_r
                elif u_a > loop_r:
                    du_a = u_a - loop_r
                else:
                    du_a = 0.0
                v_a = (ny - nx) * inv_sqrt2
                d_over = hypot(du_a, v_a)

                # Strand B (under, slope -1, y = -x): u_b = (nx - ny)/sqrt2, v_b = (nx + ny)/sqrt2
                u_b = (nx - ny) * inv_sqrt2
                if u_b < -loop_r:
                    du_b = u_b + loop_r
                elif u_b > loop_r:
                    du_b = u_b - loop_r
                else:
                    du_b = 0.0
                v_b = (nx + ny) * inv_sqrt2
                d_under = hypot(du_b, v_b)

                # Left and right lobes: exact SDF to 270-degree circular arcs
                # centered at (+/-cx, 0) spanning angles [45deg, 315deg] away from origin.
                # Exact Voronoi boundary is dx_toward_origin <= abs_ny (C1 continuous everywhere).
                if nx < 0.0:
                    dx_in = nx + cx  # positive toward origin
                    if dx_in <= abs_ny:
                        d_lobe = fabs(hypot(dx_in, abs_ny) - loop_r)
                    else:
                        d_lobe = hypot(nx + split_x, abs_ny - split_x)
                else:
                    dx_in = cx - nx  # positive toward origin
                    if dx_in <= abs_ny:
                        d_lobe = fabs(hypot(dx_in, abs_ny) - loop_r)
                    else:
                        d_lobe = hypot(nx - split_x, abs_ny - split_x)

                # Combined distance to the infinity center curve
                d_curve = d_lobe
                if d_over < d_curve:
                    d_curve = d_over
                if d_under < d_curve:
                    d_curve = d_under

                sd_ribbon = d_curve - stroke_half

                # Gradient color along horizontal axis (#6366F1 -> #4F92F8 -> #38BDF8)
                gt = _clamp01((nx - span_x_min) * inv_span_x)
                if gt < 0.5:
                    lt = gt * 2.0
                    gr = c_left[0] + (c_mid[0] - c_left[0]) * lt
                    gg = c_left[1] + (c_mid[1] - c_left[1]) * lt
                    gb = c_left[2] + (c_mid[2] - c_left[2]) * lt
                else:
                    lt = (gt - 0.5) * 2.0
                    gr = c_mid[0] + (c_right[0] - c_mid[0]) * lt
                    gg = c_mid[1] + (c_right[1] - c_mid[1]) * lt
                    gb = c_mid[2] + (c_right[2] - c_mid[2]) * lt

                # Soft luminous outer glow around the loop
                if sd_ribbon < 0.26:
                    glow_d = sd_ribbon if sd_ribbon > 0.0 else 0.0
                    glow = 0.34 * exp(-((glow_d / 0.095) ** 2))
                    r += glow * (gr - r)
                    g += glow * (gg - g)
                    b += glow * (gb - b)

                # Crisp anti-aliased ribbon stroke with subtle inner specular sheen
                if sd_ribbon < aa_px:
                    cov = 1.0 - _smoothstep(-aa_px, aa_px, sd_ribbon)

                    # Subtle metallic/luminous 3D depth across ribbon cross-section
                    ridge = 1.0 - _clamp01(d_curve / stroke_half)
                    spec = 0.22 * (ridge * ridge)
                    # Slight top-left specular lift
                    top_lift = _clamp01((-ny + 0.4) * 0.5) * 0.08
                    sr = gr + (255.0 - gr) * (spec + top_lift)
                    sg = gg + (255.0 - gg) * (spec + top_lift)
                    sb = gb + (255.0 - gb) * (spec + top_lift)

                    # Clean over-under weave shadow where the over-strand crosses the under-strand
                    if d_under < stroke_half + aa_px and d_over > stroke_half - aa_px:
                        if fabs(nx) < split_x * 1.15 and fabs(ny) < split_x * 1.15:
                            gap = d_over - stroke_half
                            if gap < 0.055:
                                shadow_t = 1.0 - _smoothstep(0.0, 0.055, gap if gap > 0.0 else 0.0)
                                darken = 1.0 - 0.42 * shadow_t
                                sr *= darken
                                sg *= darken
                                sb *= darken

                    r = r + (sr - r) * cov
                    g = g + (sg - g) * cov
                    b = b + (sb - b) * cov

            if macos_squircle:
                # Subtle top-weighted specular rim highlight inside the squircle edge
                rim_band = -sd_sq
                if 0.0 <= rim_band < 0.012:
                    rim = (1.0 - rim_band / 0.012) * (0.16 - 0.09 * bg_t)
                    r += (255.0 - r) * rim
                    g += (255.0 - g) * rim
                    b += (255.0 - b) * rim

                alpha = 1.0 - _smoothstep(-aa_px, aa_px, sd_sq)
                ri = 255 if r >= 255.0 else (0 if r <= 0.0 else int(r + 0.5))
                gi = 255 if g >= 255.0 else (0 if g <= 0.0 else int(g + 0.5))
                bi = 255 if b >= 255.0 else (0 if b <= 0.0 else int(b + 0.5))
                ai = 255 if alpha >= 1.0 else (0 if alpha <= 0.0 else int(alpha * 255.0 + 0.5))
                buf[off] = ri
                buf[off + 1] = gi
                buf[off + 2] = bi
                buf[off + 3] = ai
                off += 4
            else:
                # Strictly opaque RGB (zero alpha channel)
                ri = 255 if r >= 255.0 else (0 if r <= 0.0 else int(r + 0.5))
                gi = 255 if g >= 255.0 else (0 if g <= 0.0 else int(g + 0.5))
                bi = 255 if b >= 255.0 else (0 if b <= 0.0 else int(b + 0.5))
                buf[off] = ri
                buf[off + 1] = gi
                buf[off + 2] = bi
                off += 3

    return bytes(buf)


def build_icns(source_png: Path, output_icns: Path) -> None:
    """Convert a 1024x1024 RGBA PNG to a multi-resolution macOS .icns bundle."""
    if platform.system() != "Darwin":
        raise RuntimeError("Building .icns requires macOS (sips and iconutil)")
    if not shutil.which("sips") or not shutil.which("iconutil"):
        raise RuntimeError("macOS 'sips' and 'iconutil' tools are required to build .icns")

    sizes = [
        ("icon_16x16.png", 16),
        ("icon_16x16@2x.png", 32),
        ("icon_32x32.png", 32),
        ("icon_32x32@2x.png", 64),
        ("icon_128x128.png", 128),
        ("icon_128x128@2x.png", 256),
        ("icon_256x256.png", 256),
        ("icon_256x256@2x.png", 512),
        ("icon_512x512.png", 512),
        ("icon_512x512@2x.png", 1024),
    ]

    with tempfile.TemporaryDirectory(prefix="looper-iconset-") as tmpdir:
        iconset_dir = Path(tmpdir) / "Looper.iconset"
        iconset_dir.mkdir(parents=True, exist_ok=True)
        for filename, px in sizes:
            target = iconset_dir / filename
            if px == SIZE:
                shutil.copyfile(source_png, target)
            else:
                subprocess.run(
                    ["sips", "-z", str(px), str(px), str(source_png), "--out", str(target)],
                    check=True,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.PIPE,
                )
        output_icns.parent.mkdir(parents=True, exist_ok=True)
        subprocess.run(
            ["iconutil", "-c", "icns", str(iconset_dir), "-o", str(output_icns)],
            check=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
        )


def verify_png_header(png_path: Path, *, expected_size: int, expected_color_type: int) -> None:
    data = png_path.read_bytes()
    if data[:8] != PNG_SIGNATURE:
        raise ValueError(f"{png_path}: invalid PNG signature")
    width, height, bit_depth, color_type = struct.unpack(">IIBB", data[16:26])
    if width != expected_size or height != expected_size:
        raise ValueError(f"{png_path}: expected {expected_size}x{expected_size}, got {width}x{height}")
    if bit_depth != 8 or color_type != expected_color_type:
        raise ValueError(
            f"{png_path}: expected 8-bit color_type={expected_color_type}, got {bit_depth}-bit color_type={color_type}"
        )


def main() -> int:
    parser = argparse.ArgumentParser(description="Generate Looper macOS & iOS brand icons")
    parser.add_argument(
        "--skip-icns",
        action="store_true",
        help="Skip generating desktop/assets/icon.icns (useful on non-macOS hosts)",
    )
    args = parser.parse_args()

    script_dir = Path(__file__).resolve().parent
    desktop_root = script_dir.parent
    repo_root = desktop_root.parent

    macos_png = desktop_root / "assets" / "icon.png"
    macos_icns = desktop_root / "assets" / "icon.icns"
    ios_png = (
        repo_root
        / "mobile"
        / "ios"
        / "LooperApp"
        / "Assets.xcassets"
        / "AppIcon.appiconset"
        / "AppIcon-1024.png"
    )

    macos_png.parent.mkdir(parents=True, exist_ok=True)
    ios_png.parent.mkdir(parents=True, exist_ok=True)

    print(f"Rendering macOS icon ({SIZE}x{SIZE} RGBA) -> {macos_png.relative_to(repo_root)}")
    macos_raw = _render_icon(SIZE, macos_squircle=True)
    macos_png.write_bytes(_encode_png(SIZE, SIZE, 6, macos_raw))
    verify_png_header(macos_png, expected_size=SIZE, expected_color_type=6)

    print(f"Rendering iOS AppIcon ({SIZE}x{SIZE} opaque RGB) -> {ios_png.relative_to(repo_root)}")
    ios_raw = _render_icon(SIZE, macos_squircle=False)
    ios_png.write_bytes(_encode_png(SIZE, SIZE, 2, ios_raw))
    verify_png_header(ios_png, expected_size=SIZE, expected_color_type=2)

    if not args.skip_icns:
        print(f"Building macOS icon bundle -> {macos_icns.relative_to(repo_root)}")
        build_icns(macos_png, macos_icns)

    print("Done.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
