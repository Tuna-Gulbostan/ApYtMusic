"""Lightweight native AppKit view helpers for ApYtMusic's NSPopover."""

from __future__ import annotations

from typing import Any

import objc
from AppKit import (
    NSBezierPath,
    NSBezelStyleRounded,
    NSButton,
    NSColor,
    NSControlStateValueOff,
    NSControlStateValueOn,
    NSFont,
    NSFontWeightBold,
    NSFontWeightMedium,
    NSFontWeightRegular,
    NSFontWeightSemibold,
    NSLineBreakByTruncatingTail,
    NSLineBreakByWordWrapping,
    NSTextAlignmentCenter,
    NSTextAlignmentLeft,
    NSTextAlignmentRight,
    NSTextField,
    NSView,
)
from Foundation import NSInsetRect, NSMakeRect

from apyt_music.ui.state import StatusDotColor

POPOVER_WIDTH = 290.0
POPOVER_HEIGHT = 336.0
SETTINGS_HEIGHT = 432.0


class FlippedView(NSView):
    """NSView with top-left origin for predictable vertical scroll list layout."""

    def isFlipped(self) -> bool:  # noqa: N802
        return True


class CardView(NSView):
    """Rounded translucent card view drawn via AppKit NSBezierPath (auto Light/Dark Mode)."""

    def initWithFrame_tint_(self, frame: Any, tint: str):  # noqa: N802
        self = objc.super(CardView, self).initWithFrame_(frame)
        if self is None:
            return None
        self._tint = tint
        return self

    def drawRect_(self, _dirty_rect: Any) -> None:  # noqa: N802
        inset = NSInsetRect(self.bounds(), 0.5, 0.5)
        path = NSBezierPath.bezierPathWithRoundedRect_xRadius_yRadius_(inset, 12.0, 12.0)
        if self._tint == "danger":
            bg = NSColor.systemRedColor().colorWithAlphaComponent_(0.13)
            border = NSColor.systemRedColor().colorWithAlphaComponent_(0.38)
        elif self._tint == "hero":
            bg = NSColor.labelColor().colorWithAlphaComponent_(0.055)
            border = NSColor.labelColor().colorWithAlphaComponent_(0.10)
        else:
            bg = NSColor.labelColor().colorWithAlphaComponent_(0.04)
            border = NSColor.labelColor().colorWithAlphaComponent_(0.08)
        bg.setFill()
        path.fill()
        border.setStroke()
        path.setLineWidth_(1.0)
        path.stroke()


class DotView(NSView):
    """Circular colored status indicator dot."""

    def initWithFrame_(self, frame: Any):  # noqa: N802
        self = objc.super(DotView, self).initWithFrame_(frame)
        if self is None:
            return None
        self._dot_color = StatusDotColor.GREEN
        return self

    def setDotColor_(self, color: StatusDotColor) -> None:  # noqa: N802
        self._dot_color = color
        self.setNeedsDisplay_(True)

    def drawRect_(self, _dirty_rect: Any) -> None:  # noqa: N802
        path = NSBezierPath.bezierPathWithOvalInRect_(self.bounds())
        resolve_dot_nscolor(self._dot_color).setFill()
        path.fill()


class DividerView(NSView):
    """1pt horizontal separator using dynamic NSColor.separatorColor()."""

    def drawRect_(self, _dirty_rect: Any) -> None:  # noqa: N802
        NSColor.separatorColor().setFill()
        NSBezierPath.fillRect_(self.bounds())


def resolve_dot_nscolor(color: StatusDotColor) -> Any:
    if color == StatusDotColor.GREEN:
        return NSColor.systemGreenColor()
    if color == StatusDotColor.BLUE:
        return NSColor.systemBlueColor()
    if color == StatusDotColor.ORANGE:
        return NSColor.systemOrangeColor()
    return NSColor.systemRedColor()


def make_label(
    text: str,
    frame: tuple[float, float, float, float],
    *,
    size: float = 12.0,
    weight: float = NSFontWeightRegular,
    color: Any | None = None,
    align: int = NSTextAlignmentLeft,
    wrap: bool = False,
) -> Any:
    x, y, w, h = frame
    lbl = NSTextField.alloc().initWithFrame_(NSMakeRect(x, y, w, h))
    lbl.setStringValue_(text)
    lbl.setBezeled_(False)
    lbl.setDrawsBackground_(False)
    lbl.setEditable_(False)
    lbl.setSelectable_(False)
    lbl.setFont_(NSFont.systemFontOfSize_weight_(size, weight))
    lbl.setTextColor_(color if color is not None else NSColor.labelColor())
    lbl.setAlignment_(align)
    cell = lbl.cell()
    if cell is not None:
        if wrap:
            cell.setWraps_(True)
            cell.setLineBreakMode_(NSLineBreakByWordWrapping)
            lbl.setMaximumNumberOfLines_(2)
        else:
            cell.setWraps_(False)
            cell.setScrollable_(False)
            cell.setLineBreakMode_(NSLineBreakByTruncatingTail)
            lbl.setMaximumNumberOfLines_(1)
    return lbl


def make_button(
    title: str,
    frame: tuple[float, float, float, float],
    *,
    target: Any,
    action: str,
    tooltip: str = "",
    bordered: bool = True,
    font_size: float = 12.0,
    weight: float = NSFontWeightMedium,
    accent: bool = False,
) -> Any:
    x, y, w, h = frame
    btn = NSButton.alloc().initWithFrame_(NSMakeRect(x, y, w, h))
    btn.setTitle_(title)
    btn.setTarget_(target)
    btn.setAction_(action)
    btn.setBordered_(bordered)
    if bordered:
        btn.setBezelStyle_(NSBezelStyleRounded)
    btn.setFont_(NSFont.systemFontOfSize_weight_(font_size, weight))
    if accent and hasattr(btn, "setBezelColor_"):
        btn.setBezelColor_(NSColor.controlAccentColor())
    if tooltip:
        btn.setToolTip_(tooltip)
    return btn


def make_divider(frame: tuple[float, float, float, float]) -> Any:
    x, y, w, h = frame
    return DividerView.alloc().initWithFrame_(NSMakeRect(x, y, w, h))


def set_switch_state(control: Any, enabled: bool) -> None:
    control.setState_(NSControlStateValueOn if enabled else NSControlStateValueOff)


def get_switch_state(control: Any) -> bool:
    return int(control.state()) == int(NSControlStateValueOn)


__all__ = [
    "POPOVER_HEIGHT",
    "POPOVER_WIDTH",
    "SETTINGS_HEIGHT",
    "CardView",
    "DotView",
    "FlippedView",
    "NSFontWeightBold",
    "NSFontWeightMedium",
    "NSFontWeightRegular",
    "NSFontWeightSemibold",
    "NSTextAlignmentCenter",
    "NSTextAlignmentLeft",
    "NSTextAlignmentRight",
    "get_switch_state",
    "make_button",
    "make_divider",
    "make_label",
    "resolve_dot_nscolor",
    "set_switch_state",
]
