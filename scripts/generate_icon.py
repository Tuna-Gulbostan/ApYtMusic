#!/usr/bin/env python3
"""Programmatic macOS .icns generator for ApYtMusic using pure AppKit/CoreGraphics (zero external deps)."""

from __future__ import annotations

import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

from AppKit import (
    NSBezierPath,
    NSBitmapImageFileTypePNG,
    NSBitmapImageRep,
    NSColor,
    NSFont,
    NSFontAttributeName,
    NSFontWeightBold,
    NSForegroundColorAttributeName,
    NSGradient,
    NSGraphicsContext,
    NSLineCapStyleRound,
    NSString,
)
from Foundation import NSDictionary, NSMakePoint, NSMakeRect

# Standard Apple .iconset specification: (filename, pixel_size)
ICONSET_SPECS: tuple[tuple[str, int], ...] = (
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
)


def render_icon_png(size_px: int, output_path: Path) -> None:
    """Render a crisp macOS squircle icon with crimson radio waves and music glyph at `size_px`."""
    rep = NSBitmapImageRep.alloc().initWithBitmapDataPlanes_pixelsWide_pixelsHigh_bitsPerSample_samplesPerPixel_hasAlpha_isPlanar_colorSpaceName_bytesPerRow_bitsPerPixel_(
        None,
        size_px,
        size_px,
        8,
        4,
        True,
        False,
        "NSCalibratedRGBColorSpace",
        0,
        0,
    )
    ctx = NSGraphicsContext.graphicsContextWithBitmapImageRep_(rep)
    NSGraphicsContext.saveGraphicsState()
    NSGraphicsContext.setCurrentContext_(ctx)
    try:
        s = float(size_px)
        pad = s * 0.045
        card_size = s - (2.0 * pad)
        radius = card_size * 0.225
        card_rect = NSMakeRect(pad, pad, card_size, card_size)

        # 1. Deep obsidian-indigo squircle background
        bg_path = NSBezierPath.bezierPathWithRoundedRect_xRadius_yRadius_(
            card_rect, radius, radius
        )
        top_bg = NSColor.colorWithCalibratedRed_green_blue_alpha_(0.13, 0.12, 0.19, 1.0)
        bot_bg = NSColor.colorWithCalibratedRed_green_blue_alpha_(0.06, 0.06, 0.09, 1.0)
        bg_grad = NSGradient.alloc().initWithStartingColor_endingColor_(bot_bg, top_bg)
        bg_grad.drawInBezierPath_angle_(bg_path, 90.0)

        # Subtle inner crimson/violet ambient glow disk
        glow_r = card_size * 0.40
        glow_rect = NSMakeRect(
            (s / 2.0) - glow_r,
            (s / 2.0) - glow_r,
            glow_r * 2.0,
            glow_r * 2.0,
        )
        glow_path = NSBezierPath.bezierPathWithOvalInRect_(glow_rect)
        glow_center = NSColor.colorWithCalibratedRed_green_blue_alpha_(0.98, 0.20, 0.36, 0.25)
        glow_edge = NSColor.colorWithCalibratedRed_green_blue_alpha_(0.98, 0.20, 0.36, 0.0)
        glow_grad = NSGradient.alloc().initWithStartingColor_endingColor_(glow_center, glow_edge)
        glow_grad.drawInBezierPath_relativeCenterPosition_(glow_path, NSMakePoint(0.0, 0.0))

        # Subtle crisp glass border
        NSColor.colorWithCalibratedWhite_alpha_(1.0, 0.14).setStroke()
        bg_path.setLineWidth_(max(1.0, s * 0.012))
        bg_path.stroke()

        # 2. Concentric crimson-coral radio wave arcs (left & right)
        center = NSMakePoint(s * 0.50, s * 0.50)
        coral = NSColor.colorWithCalibratedRed_green_blue_alpha_(1.0, 0.24, 0.38, 0.92)
        coral_outer = NSColor.colorWithCalibratedRed_green_blue_alpha_(1.0, 0.42, 0.32, 0.62)

        for ring_color, r_factor, width_factor, span_deg in (
            (coral, 0.24, 0.036, 38.0),
            (coral_outer, 0.34, 0.030, 46.0),
        ):
            ring_color.setStroke()
            ring_r = s * r_factor
            lw = max(1.2, s * width_factor)
            for base_angle in (0.0, 180.0):
                arc = NSBezierPath.bezierPath()
                arc.setLineCapStyle_(NSLineCapStyleRound)
                arc.setLineWidth_(lw)
                arc.appendBezierPathWithArcWithCenter_radius_startAngle_endAngle_(
                    center,
                    ring_r,
                    base_angle - span_deg,
                    base_angle + span_deg,
                )
                arc.stroke()

        # 3. Central crimson pill + crisp white music glyph
        core_r = s * 0.155
        core_rect = NSMakeRect(center.x - core_r, center.y - core_r, core_r * 2.0, core_r * 2.0)
        core_path = NSBezierPath.bezierPathWithOvalInRect_(core_rect)
        c1 = NSColor.colorWithCalibratedRed_green_blue_alpha_(1.0, 0.18, 0.34, 1.0)
        c2 = NSColor.colorWithCalibratedRed_green_blue_alpha_(1.0, 0.40, 0.28, 1.0)
        core_grad = NSGradient.alloc().initWithStartingColor_endingColor_(c1, c2)
        core_grad.drawInBezierPath_angle_(core_path, 65.0)

        glyph = NSString.stringWithString_("♫")
        font = NSFont.systemFontOfSize_weight_(max(7.0, s * 0.185), NSFontWeightBold)
        attrs = NSDictionary.dictionaryWithObjects_forKeys_(
            [font, NSColor.whiteColor()],
            [NSFontAttributeName, NSForegroundColorAttributeName],
        )
        g_size = glyph.sizeWithAttributes_(attrs)
        glyph.drawAtPoint_withAttributes_(
            NSMakePoint(
                center.x - (g_size.width / 2.0),
                center.y - (g_size.height / 2.0) - (s * 0.006),
            ),
            attrs,
        )
    finally:
        NSGraphicsContext.restoreGraphicsState()

    png_data = rep.representationUsingType_properties_(NSBitmapImageFileTypePNG, {})
    output_path.write_bytes(bytes(png_data))


def build_icns(output_icns: Path) -> Path:
    """Generate all required iconset resolutions and compile into an .icns file via iconutil."""
    output_icns.parent.mkdir(parents=True, exist_ok=True)
    tmp_root = Path(tempfile.mkdtemp(prefix="apyt_icon_"))
    try:
        iconset_dir = tmp_root / "ApYtMusic.iconset"
        iconset_dir.mkdir(parents=True, exist_ok=True)
        for filename, px in ICONSET_SPECS:
            render_icon_png(px, iconset_dir / filename)

        subprocess.run(
            ["/usr/bin/iconutil", "-c", "icns", "-o", str(output_icns), str(iconset_dir)],
            check=True,
        )
    finally:
        shutil.rmtree(tmp_root, ignore_errors=True)
    return output_icns


def main(argv: list[str] | None = None) -> int:
    args = argv if argv is not None else sys.argv[1:]
    target = Path(args[0]) if args else (Path(__file__).resolve().parents[1] / "dist" / "ApYtMusic.icns")
    built = build_icns(target)
    print(f"Generated macOS icon: {built} ({built.stat().st_size} bytes)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
