"""Main Card view for ApYtMusic's native macOS NSPopover."""

from __future__ import annotations

from typing import Any

from AppKit import (
    NSColor,
    NSControlSizeLarge,
    NSControlSizeSmall,
    NSProgressIndicator,
    NSProgressIndicatorStyleSpinning,
    NSView,
)
from Foundation import NSMakeRect

from apyt_music.ui.state import MainViewSnapshot
from apyt_music.ui.widgets import (
    POPOVER_HEIGHT,
    POPOVER_WIDTH,
    CardView,
    DotView,
    NSFontWeightBold,
    NSFontWeightMedium,
    NSFontWeightRegular,
    NSFontWeightSemibold,
    NSTextAlignmentCenter,
    make_button,
    make_label,
)


class MainPopoverView:
    """Constructs and updates the compact Main view inside the popover."""

    def __init__(self, target: Any) -> None:
        self.root = NSView.alloc().initWithFrame_(NSMakeRect(0, 0, POPOVER_WIDTH, POPOVER_HEIGHT))

        card_w = POPOVER_WIDTH - 24.0  # 266pt at 290pt width
        inner_w = card_w - 24.0        # 242pt inner label width

        # --------------------------------------------------------------
        # 1. Header Bar (y = 300..328)
        # --------------------------------------------------------------
        self.status_dot = DotView.alloc().initWithFrame_(NSMakeRect(14, 311, 10, 10))
        self.root.addSubview_(self.status_dot)

        self.title_label = make_label(
            "ApYtMusic",
            (30, 306, 94, 20),
            size=14.0,
            weight=NSFontWeightBold,
        )
        self.root.addSubview_(self.title_label)

        self.subtitle_label = make_label(
            "Idle",
            (114, 307, 136, 17),
            size=11.0,
            weight=NSFontWeightMedium,
            color=NSColor.secondaryLabelColor(),
        )
        self.root.addSubview_(self.subtitle_label)

        self.gear_button = make_button(
            "⚙",
            (POPOVER_WIDTH - 36, 302, 26, 26),
            target=target,
            action="openSettingsClicked:",
            tooltip="Settings, Accounts & Blacklist",
            bordered=False,
            font_size=16.0,
        )
        self.root.addSubview_(self.gear_button)

        # --------------------------------------------------------------
        # 2. Conditional Auth Error Banner (y = 252..294, hidden normally)
        # --------------------------------------------------------------
        self.auth_banner = CardView.alloc().initWithFrame_tint_(
            NSMakeRect(12, 252, card_w, 42),
            "danger",
        )
        self.auth_banner_label = make_label(
            "",
            (10, 5, card_w - 102, 32),
            size=10.0,
            weight=NSFontWeightMedium,
            color=NSColor.systemRedColor(),
            wrap=True,
        )
        self.auth_banner.addSubview_(self.auth_banner_label)

        self.fix_auth_button = make_button(
            "Fix →",
            (card_w - 86, 8, 78, 26),
            target=target,
            action="fixAuthClicked:",
            tooltip="Open Accounts & Keys Settings",
            font_size=10.5,
            weight=NSFontWeightSemibold,
        )
        self.auth_banner.addSubview_(self.fix_auth_button)
        self.auth_banner.setHidden_(True)
        self.root.addSubview_(self.auth_banner)

        # --------------------------------------------------------------
        # 3. Center Hero Card (Now Playing & Primary Action)
        # --------------------------------------------------------------
        self._hero_normal_frame = NSMakeRect(12, 104, card_w, 192)
        self._hero_compact_frame = NSMakeRect(12, 104, card_w, 142)

        self.hero_card = CardView.alloc().initWithFrame_tint_(self._hero_normal_frame, "hero")

        self.now_playing_caption = make_label(
            "NOW PLAYING",
            (12, 166, inner_w, 13),
            size=9.5,
            weight=NSFontWeightSemibold,
            color=NSColor.tertiaryLabelColor(),
            align=NSTextAlignmentCenter,
        )
        self.hero_card.addSubview_(self.now_playing_caption)

        self.track_title_label = make_label(
            "Not Playing in Music.app",
            (12, 140, inner_w, 22),
            size=14.5,
            weight=NSFontWeightBold,
            align=NSTextAlignmentCenter,
        )
        self.hero_card.addSubview_(self.track_title_label)

        self.track_artist_label = make_label(
            "Play a track in Music.app to seed radio",
            (12, 121, inner_w, 16),
            size=11.5,
            weight=NSFontWeightRegular,
            color=NSColor.secondaryLabelColor(),
            align=NSTextAlignmentCenter,
        )
        self.hero_card.addSubview_(self.track_artist_label)

        # Prominent primary Start Radio pill button + inline spinner
        self.start_button = make_button(
            "Start Radio",
            (32, 64, card_w - 64, 38),
            target=target,
            action="startRadioClicked:",
            tooltip="Build and launch personalized YouTube Music radio (⌃⌥⌘R)",
            font_size=13.5,
            weight=NSFontWeightSemibold,
            accent=True,
        )
        if hasattr(self.start_button, "setControlSize_"):
            self.start_button.setControlSize_(NSControlSizeLarge)
        self.hero_card.addSubview_(self.start_button)

        self.spinner = NSProgressIndicator.alloc().initWithFrame_(NSMakeRect(11, 75, 16, 16))
        self.spinner.setStyle_(NSProgressIndicatorStyleSpinning)
        self.spinner.setControlSize_(NSControlSizeSmall)
        self.spinner.setDisplayedWhenStopped_(False)
        self.hero_card.addSubview_(self.spinner)

        # Compact secondary action row (y = 14, total 246pt inside 266pt card)
        self.reroll_button = make_button(
            "↻ Re-roll",
            (10, 14, 76, 26),
            target=target,
            action="refreshRadioClicked:",
            tooltip="Generate a fresh radio session from current track",
            font_size=10.5,
        )
        self.hero_card.addSubview_(self.reroll_button)

        self.like_button = make_button(
            "♥ Like",
            (92, 14, 70, 26),
            target=target,
            action="likeTrackClicked:",
            tooltip="Like on YouTube Music & Love on Apple Music (⌃⌥⌘L)",
            font_size=10.5,
        )
        self.hero_card.addSubview_(self.like_button)

        self.dislike_button = make_button(
            "✕ Dislike",
            (168, 14, 88, 26),
            target=target,
            action="dislikeTrackClicked:",
            tooltip="Dislike on YouTube Music, permanently blacklist & skip (⌃⌥⌘D)",
            font_size=10.5,
        )
        self.hero_card.addSubview_(self.dislike_button)

        self.root.addSubview_(self.hero_card)

        # --------------------------------------------------------------
        # 4. Compact Bottom Telemetry Card (Daily Stats + Last Radio)
        # --------------------------------------------------------------
        self.info_card = CardView.alloc().initWithFrame_tint_(
            NSMakeRect(12, 42, card_w, 52),
            "default",
        )

        self.today_label = make_label(
            "Today: 0 tracks • 0 min • YTM Sync ✓",
            (12, 28, inner_w, 16),
            size=10.5,
            weight=NSFontWeightMedium,
        )
        self.info_card.addSubview_(self.today_label)

        self.last_radio_label = make_label(
            "Ready for personalized 40-track radio",
            (12, 10, inner_w, 14),
            size=10.0,
            weight=NSFontWeightRegular,
            color=NSColor.secondaryLabelColor(),
        )
        self.info_card.addSubview_(self.last_radio_label)

        self.root.addSubview_(self.info_card)

        # --------------------------------------------------------------
        # 5. Footer Strip (Pause/Resume & Quit)
        # --------------------------------------------------------------
        self.pause_button = make_button(
            "Pause",
            (12, 8, 72, 26),
            target=target,
            action="togglePauseClicked:",
            tooltip="Pause or resume background listener",
            font_size=11.0,
        )
        self.root.addSubview_(self.pause_button)

        self.quit_button = make_button(
            "Quit",
            (POPOVER_WIDTH - 74, 8, 62, 26),
            target=target,
            action="quitClicked:",
            tooltip="Quit ApYtMusic",
            font_size=11.0,
        )
        self.root.addSubview_(self.quit_button)

    def stop_animations(self) -> None:
        """Stop spinner timers immediately when popover closes (0% idle CPU)."""
        self.spinner.stopAnimation_(None)

    def apply_snapshot(self, snap: MainViewSnapshot, playlist_size: int) -> None:
        """Render an immutable MainViewSnapshot onto the AppKit views."""
        card_w = POPOVER_WIDTH - 24.0
        inner_w = card_w - 24.0

        self.status_dot.setDotColor_(snap.dot_color)
        self.subtitle_label.setStringValue_(snap.status_subtitle)

        if snap.show_auth_banner:
            self.auth_banner_label.setStringValue_(snap.auth_banner_text)
            self.auth_banner.setHidden_(False)
            self.hero_card.setFrame_(self._hero_compact_frame)
            self.now_playing_caption.setHidden_(True)
            self.track_title_label.setFrame_(NSMakeRect(12, 112, inner_w, 22))
            self.track_artist_label.setFrame_(NSMakeRect(12, 94, inner_w, 16))
            self.start_button.setFrame_(NSMakeRect(32, 50, card_w - 64, 34))
            self.spinner.setFrame_(NSMakeRect(11, 59, 16, 16))
        else:
            self.auth_banner.setHidden_(True)
            self.hero_card.setFrame_(self._hero_normal_frame)
            self.now_playing_caption.setHidden_(False)
            self.track_title_label.setFrame_(NSMakeRect(12, 140, inner_w, 22))
            self.track_artist_label.setFrame_(NSMakeRect(12, 121, inner_w, 16))
            self.start_button.setFrame_(NSMakeRect(32, 64, card_w - 64, 38))
            self.spinner.setFrame_(NSMakeRect(11, 75, 16, 16))

        self.track_title_label.setStringValue_(snap.track_title)
        self.track_artist_label.setStringValue_(snap.track_artist)

        self.start_button.setTitle_(snap.primary_button_title)
        self.start_button.setEnabled_(snap.primary_button_enabled)
        if snap.primary_button_spinning:
            self.spinner.startAnimation_(None)
        else:
            self.spinner.stopAnimation_(None)

        self.reroll_button.setEnabled_(snap.secondary_actions_enabled)
        self.like_button.setEnabled_(snap.secondary_actions_enabled)
        self.dislike_button.setEnabled_(snap.secondary_actions_enabled)

        self.today_label.setStringValue_(snap.today_telemetry_line)
        self.last_radio_label.setStringValue_(
            snap.last_radio_line or f"Ready for personalized {playlist_size}-track radio"
        )

        self.pause_button.setTitle_(snap.pause_button_title)
