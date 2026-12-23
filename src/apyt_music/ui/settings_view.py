"""In-Popover 3-Tab Settings View (General, Accounts & Keys, System & Blacklist)."""

from __future__ import annotations

from typing import Any, Sequence

from AppKit import (
    NSButton,
    NSButtonTypeSwitch,
    NSColor,
    NSScrollView,
    NSSecureTextField,
    NSSegmentedControl,
    NSSegmentSwitchTrackingSelectOne,
    NSSwitch,
    NSView,
)
from Foundation import NSMakeRect

from apyt_music.models import BlacklistEntry, ResumeMode
from apyt_music.ui.state import SettingsTab
from apyt_music.ui.widgets import (
    POPOVER_WIDTH,
    SETTINGS_HEIGHT,
    CardView,
    FlippedView,
    NSFontWeightBold,
    NSFontWeightMedium,
    NSFontWeightRegular,
    NSFontWeightSemibold,
    NSTextAlignmentCenter,
    NSTextAlignmentRight,
    make_button,
    make_divider,
    make_label,
    set_switch_state,
)


def _make_segmented(
    labels: Sequence[str],
    frame: tuple[float, float, float, float],
    *,
    target: Any,
    action: str,
) -> Any:
    x, y, w, h = frame
    seg = NSSegmentedControl.alloc().initWithFrame_(NSMakeRect(x, y, w, h))
    seg.setSegmentCount_(len(labels))
    seg.setTrackingMode_(NSSegmentSwitchTrackingSelectOne)
    seg_w = max(40.0, (w - 8.0) / len(labels))
    for idx, text in enumerate(labels):
        seg.setLabel_forSegment_(text, idx)
        seg.setWidth_forSegment_(seg_w, idx)
    seg.setTarget_(target)
    seg.setAction_(action)
    return seg


def _make_native_switch(
    frame: tuple[float, float, float, float],
    *,
    target: Any,
    action: str,
) -> Any:
    x, y, w, h = frame
    try:
        sw = NSSwitch.alloc().initWithFrame_(NSMakeRect(x, y, w, h))
    except Exception:
        sw = NSButton.alloc().initWithFrame_(NSMakeRect(x, y, w, h))
        sw.setButtonType_(NSButtonTypeSwitch)
        sw.setTitle_("")
    sw.setTarget_(target)
    sw.setAction_(action)
    return sw


def _badge_color(state_label: str) -> Any:
    lower = state_label.lower()
    if lower == "configured":
        return NSColor.systemGreenColor()
    if lower == "expired":
        return NSColor.systemRedColor()
    return NSColor.systemOrangeColor()


class SettingsPopoverView:
    """Constructs and updates the compact 3-tab Settings view inside the popover."""

    def __init__(self, target: Any) -> None:
        self._target = target
        self.root = NSView.alloc().initWithFrame_(NSMakeRect(0, 0, POPOVER_WIDTH, SETTINGS_HEIGHT))

        card_w = POPOVER_WIDTH - 24.0  # 266pt
        inner_w = card_w - 24.0        # 242pt

        # --------------------------------------------------------------
        # Header Bar + 3-Tab Switcher
        # --------------------------------------------------------------
        self.back_button = make_button(
            "← Back",
            (12, SETTINGS_HEIGHT - 34, 66, 24),
            target=target,
            action="backToMainClicked:",
            bordered=True,
            font_size=11.0,
        )
        self.root.addSubview_(self.back_button)

        self.header_label = make_label(
            "Settings",
            (84, SETTINGS_HEIGHT - 32, POPOVER_WIDTH - 168, 20),
            size=13.5,
            weight=NSFontWeightBold,
            align=NSTextAlignmentCenter,
        )
        self.root.addSubview_(self.header_label)

        self.tab_control = _make_segmented(
            ("General", "Accounts", "System"),
            (12, SETTINGS_HEIGHT - 68, card_w, 26),
            target=target,
            action="settingsTabChanged:",
        )
        self.tab_control.setSelectedSegment_(0)
        self.root.addSubview_(self.tab_control)

        tab_h = SETTINGS_HEIGHT - 76.0  # 356pt
        self.general_tab = NSView.alloc().initWithFrame_(NSMakeRect(0, 0, POPOVER_WIDTH, tab_h))
        self.accounts_tab = NSView.alloc().initWithFrame_(NSMakeRect(0, 0, POPOVER_WIDTH, tab_h))
        self.system_tab = NSView.alloc().initWithFrame_(NSMakeRect(0, 0, POPOVER_WIDTH, tab_h))

        self._build_general_tab(target, card_w, inner_w)
        self._build_accounts_tab(target, card_w, inner_w)
        self._build_system_tab(target, card_w, inner_w)

        self.root.addSubview_(self.general_tab)
        self.root.addSubview_(self.accounts_tab)
        self.root.addSubview_(self.system_tab)
        self.select_tab(SettingsTab.GENERAL)

    # ------------------------------------------------------------------
    # Tab 1: General (Radio & Telemetry)
    # ------------------------------------------------------------------
    def _build_general_tab(self, target: Any, card_w: float, inner_w: float) -> None:
        radio_card = CardView.alloc().initWithFrame_tint_(
            NSMakeRect(12, 162, card_w, 188),
            "default",
        )
        radio_card.addSubview_(
            make_label("Playlist Size", (12, 160, 180, 16), size=11.0, weight=NSFontWeightSemibold)
        )
        self.size_seg = _make_segmented(
            ("15 Songs", "40 Songs"),
            (12, 130, inner_w, 24),
            target=target,
            action="playlistSizeChanged:",
        )
        radio_card.addSubview_(self.size_seg)

        radio_card.addSubview_(
            make_label("Resume Mode", (12, 102, 180, 16), size=11.0, weight=NSFontWeightSemibold)
        )
        self.resume_seg = _make_segmented(
            ("Smart Resume", "Start 0:00"),
            (12, 72, inner_w, 24),
            target=target,
            action="resumeModeChanged:",
        )
        radio_card.addSubview_(self.resume_seg)

        radio_card.addSubview_(
            make_label(
                "Anti-Repetition Cooldown",
                (12, 44, 210, 16),
                size=11.0,
                weight=NSFontWeightSemibold,
            )
        )
        self.cooldown_seg = _make_segmented(
            ("Off", "2 Days", "5 Days"),
            (12, 14, inner_w, 24),
            target=target,
            action="cooldownChanged:",
        )
        radio_card.addSubview_(self.cooldown_seg)
        self.general_tab.addSubview_(radio_card)

        toggle_card = CardView.alloc().initWithFrame_tint_(
            NSMakeRect(12, 14, card_w, 138),
            "default",
        )
        switch_x = card_w - 54.0
        toggle_card.addSubview_(
            make_label(
                "YTM History & Watchtime",
                (12, 104, switch_x - 16, 18),
                size=11.5,
                weight=NSFontWeightMedium,
            )
        )
        self.scrobble_switch = _make_native_switch(
            (switch_x, 102, 42, 22),
            target=target,
            action="scrobbleSwitchChanged:",
        )
        toggle_card.addSubview_(self.scrobble_switch)

        toggle_card.addSubview_(make_divider((12, 92, inner_w, 1)))

        toggle_card.addSubview_(
            make_label(
                "Hot-Standby Preload (6s)",
                (12, 60, switch_x - 16, 18),
                size=11.5,
                weight=NSFontWeightMedium,
            )
        )
        self.standby_switch = _make_native_switch(
            (switch_x, 58, 42, 22),
            target=target,
            action="standbySwitchChanged:",
        )
        toggle_card.addSubview_(self.standby_switch)

        toggle_card.addSubview_(make_divider((12, 48, inner_w, 1)))

        toggle_card.addSubview_(
            make_label(
                "Pause Engine",
                (12, 16, switch_x - 16, 18),
                size=11.5,
                weight=NSFontWeightMedium,
            )
        )
        self.pause_switch = _make_native_switch(
            (switch_x, 14, 42, 22),
            target=target,
            action="pauseSwitchChanged:",
        )
        toggle_card.addSubview_(self.pause_switch)

        self.general_tab.addSubview_(toggle_card)

    # ------------------------------------------------------------------
    # Tab 2: Accounts & Keys (Zero-Terminal Keychain Management)
    # ------------------------------------------------------------------
    def _build_accounts_tab(self, target: Any, card_w: float, inner_w: float) -> None:
        ytm_card = CardView.alloc().initWithFrame_tint_(
            NSMakeRect(12, 206, card_w, 144),
            "default",
        )
        ytm_card.addSubview_(
            make_label("YouTube Music", (12, 116, 138, 18), size=12.0, weight=NSFontWeightBold)
        )
        self.ytm_badge = make_label(
            "Missing",
            (card_w - 112, 116, 100, 18),
            size=10.5,
            weight=NSFontWeightSemibold,
            align=NSTextAlignmentRight,
        )
        ytm_card.addSubview_(self.ytm_badge)

        ytm_card.addSubview_(
            make_label(
                "Copy Request Headers from music.youtube.com (/browse), then click below:",
                (12, 80, inner_w, 30),
                size=10.0,
                color=NSColor.secondaryLabelColor(),
                wrap=True,
            )
        )
        self.paste_ytm_button = make_button(
            "Paste Headers & Save",
            (12, 44, inner_w, 28),
            target=target,
            action="pasteYtmHeadersClicked:",
            tooltip="Reads clipboard directly into macOS Keychain and verifies live",
            font_size=11.0,
            weight=NSFontWeightSemibold,
        )
        ytm_card.addSubview_(self.paste_ytm_button)

        self.ytm_feedback_label = make_label(
            "Stored securely in macOS Keychain",
            (12, 10, inner_w, 28),
            size=10.0,
            color=NSColor.tertiaryLabelColor(),
            wrap=True,
        )
        ytm_card.addSubview_(self.ytm_feedback_label)
        self.accounts_tab.addSubview_(ytm_card)

        apple_card = CardView.alloc().initWithFrame_tint_(
            NSMakeRect(12, 14, card_w, 184),
            "default",
        )
        apple_card.addSubview_(
            make_label("Apple Music", (12, 156, 138, 18), size=12.0, weight=NSFontWeightBold)
        )
        self.apple_user_badge = make_label(
            "Missing",
            (card_w - 112, 156, 100, 18),
            size=10.5,
            weight=NSFontWeightSemibold,
            align=NSTextAlignmentRight,
        )
        apple_card.addSubview_(self.apple_user_badge)

        self.apple_token_field = NSSecureTextField.alloc().initWithFrame_(
            NSMakeRect(12, 120, card_w - 104, 24)
        )
        self.apple_token_field.setPlaceholderString_("Paste media-user-token…")
        apple_card.addSubview_(self.apple_token_field)

        self.save_apple_button = make_button(
            "Save",
            (card_w - 86, 118, 74, 28),
            target=target,
            action="saveAppleTokenClicked:",
            tooltip="Save Media-User-Token to Keychain and verify",
            font_size=11.0,
            weight=NSFontWeightSemibold,
        )
        apple_card.addSubview_(self.save_apple_button)

        apple_card.addSubview_(make_divider((12, 106, inner_w, 1)))

        self.apple_bearer_label = make_label(
            "Bearer: Auto-Fetch Ready",
            (12, 74, card_w - 122, 18),
            size=10.5,
            color=NSColor.secondaryLabelColor(),
        )
        apple_card.addSubview_(self.apple_bearer_label)

        self.refresh_bearer_button = make_button(
            "Refresh Bearer",
            (card_w - 108, 70, 96, 26),
            target=target,
            action="refreshAppleBearerClicked:",
            tooltip="Fetch current public Bearer JWT from music.apple.com",
            font_size=10.0,
        )
        apple_card.addSubview_(self.refresh_bearer_button)

        self.apple_feedback_label = make_label(
            "Bearer token refreshes automatically on 401.",
            (12, 10, inner_w, 52),
            size=10.0,
            color=NSColor.tertiaryLabelColor(),
            wrap=True,
        )
        apple_card.addSubview_(self.apple_feedback_label)
        self.accounts_tab.addSubview_(apple_card)

    # ------------------------------------------------------------------
    # Tab 3: System & Blacklist
    # ------------------------------------------------------------------
    def _build_system_tab(self, target: Any, card_w: float, _inner_w: float) -> None:
        switch_x = card_w - 54.0
        login_card = CardView.alloc().initWithFrame_tint_(
            NSMakeRect(12, 302, card_w, 48),
            "default",
        )
        login_card.addSubview_(
            make_label(
                "Launch at Login",
                (12, 15, switch_x - 16, 18),
                size=11.5,
                weight=NSFontWeightMedium,
            )
        )
        self.login_switch = _make_native_switch(
            (switch_x, 13, 42, 22),
            target=target,
            action="launchAtLoginChanged:",
        )
        login_card.addSubview_(self.login_switch)
        self.system_tab.addSubview_(login_card)

        bl_card = CardView.alloc().initWithFrame_tint_(
            NSMakeRect(12, 48, card_w, 244),
            "default",
        )
        self.bl_header_label = make_label(
            "Blocked Tracks (0)",
            (12, 214, card_w - 94, 18),
            size=11.5,
            weight=NSFontWeightBold,
        )
        bl_card.addSubview_(self.bl_header_label)

        self.clear_bl_button = make_button(
            "Clear All",
            (card_w - 82, 210, 70, 24),
            target=target,
            action="clearBlacklistClicked:",
            tooltip="Clear all blocked tracks",
            font_size=10.0,
        )
        bl_card.addSubview_(self.clear_bl_button)

        self.bl_scroll = NSScrollView.alloc().initWithFrame_(
            NSMakeRect(8, 8, card_w - 16, 196)
        )
        self.bl_scroll.setHasVerticalScroller_(True)
        self.bl_scroll.setDrawsBackground_(False)
        bl_card.addSubview_(self.bl_scroll)
        self.system_tab.addSubview_(bl_card)

        # Bottom utility buttons (3 evenly spaced buttons across 266pt)
        btn_w = 84.0
        self.open_log_btn = make_button(
            "Open Log",
            (12, 12, btn_w, 26),
            target=target,
            action="openLogClicked:",
            font_size=10.5,
        )
        self.system_tab.addSubview_(self.open_log_btn)

        self.open_cfg_btn = make_button(
            "Config Dir",
            (12 + btn_w + 7, 12, btn_w, 26),
            target=target,
            action="openConfigFolderClicked:",
            font_size=10.5,
        )
        self.system_tab.addSubview_(self.open_cfg_btn)

        self.sys_quit_btn = make_button(
            "Quit App",
            (12 + (btn_w + 7) * 2, 12, btn_w, 26),
            target=target,
            action="quitClicked:",
            font_size=10.5,
        )
        self.system_tab.addSubview_(self.sys_quit_btn)

    # ------------------------------------------------------------------
    # State Synchronization
    # ------------------------------------------------------------------
    def select_tab(self, tab: SettingsTab) -> None:
        self.tab_control.setSelectedSegment_(int(tab))
        self.general_tab.setHidden_(tab != SettingsTab.GENERAL)
        self.accounts_tab.setHidden_(tab != SettingsTab.ACCOUNTS)
        self.system_tab.setHidden_(tab != SettingsTab.SYSTEM)

    def refresh_general(
        self,
        *,
        playlist_size: int,
        resume_mode: ResumeMode,
        cooldown_days: int,
        scrobble_enabled: bool,
        hot_standby_enabled: bool,
        paused: bool,
    ) -> None:
        self.size_seg.setSelectedSegment_(0 if playlist_size == 15 else 1)
        self.resume_seg.setSelectedSegment_(
            0 if resume_mode == ResumeMode.SMART_SEEK else 1
        )
        cd_idx = {0: 0, 2: 1, 5: 2}.get(cooldown_days, 0)
        self.cooldown_seg.setSelectedSegment_(cd_idx)

        set_switch_state(self.scrobble_switch, scrobble_enabled)
        set_switch_state(self.standby_switch, hot_standby_enabled)
        set_switch_state(self.pause_switch, paused)

    def refresh_accounts(self, statuses: dict[str, str]) -> None:
        ytm_st = statuses.get("ytm", "Missing")
        self.ytm_badge.setStringValue_(ytm_st)
        self.ytm_badge.setTextColor_(_badge_color(ytm_st))

        apple_st = statuses.get("apple_user", "Missing")
        self.apple_user_badge.setStringValue_(apple_st)
        self.apple_user_badge.setTextColor_(_badge_color(apple_st))

        bearer_st = statuses.get("apple_bearer", "Auto-Fetch Ready")
        self.apple_bearer_label.setStringValue_(f"Bearer: {bearer_st}")

    def set_ytm_feedback(self, text: str, *, ok: bool | None = None, busy: bool = False) -> None:
        self.ytm_feedback_label.setStringValue_(text)
        if ok is True:
            self.ytm_feedback_label.setTextColor_(NSColor.systemGreenColor())
        elif ok is False:
            self.ytm_feedback_label.setTextColor_(NSColor.systemRedColor())
        else:
            self.ytm_feedback_label.setTextColor_(NSColor.secondaryLabelColor())
        self.paste_ytm_button.setEnabled_(not busy)

    def set_apple_feedback(self, text: str, *, ok: bool | None = None, busy: bool = False) -> None:
        self.apple_feedback_label.setStringValue_(text)
        if ok is True:
            self.apple_feedback_label.setTextColor_(NSColor.systemGreenColor())
        elif ok is False:
            self.apple_feedback_label.setTextColor_(NSColor.systemRedColor())
        else:
            self.apple_feedback_label.setTextColor_(NSColor.secondaryLabelColor())
        self.save_apple_button.setEnabled_(not busy)
        self.refresh_bearer_button.setEnabled_(not busy)

    def refresh_system(self, *, launch_at_login: bool, entries: Sequence[BlacklistEntry]) -> None:
        set_switch_state(self.login_switch, launch_at_login)
        self.bl_header_label.setStringValue_(f"Blocked Tracks ({len(entries)})")
        self.clear_bl_button.setEnabled_(bool(entries))

        row_h = 28.0
        content_w = POPOVER_WIDTH - 56.0
        doc_h = max(192.0, len(entries) * row_h + 6.0)
        doc_view = FlippedView.alloc().initWithFrame_(NSMakeRect(0, 0, content_w, doc_h))

        if not entries:
            empty_lbl = make_label(
                "No blocked tracks.",
                (8, 76, content_w - 16, 20),
                size=11.0,
                color=NSColor.tertiaryLabelColor(),
                align=NSTextAlignmentCenter,
            )
            doc_view.addSubview_(empty_lbl)
        else:
            for idx, entry in enumerate(entries):
                y = idx * row_h + 2.0
                lbl = make_label(
                    entry.display_label(),
                    (4, y + 5.0, content_w - 66.0, 18.0),
                    size=10.5,
                    weight=NSFontWeightRegular,
                )
                doc_view.addSubview_(lbl)

                rm_btn = make_button(
                    "Remove",
                    (content_w - 58.0, y + 2.0, 54.0, 22.0),
                    target=self._target,
                    action="removeBlacklistItemClicked:",
                    font_size=10.0,
                )
                rm_btn.setTag_(int(entry.id))
                doc_view.addSubview_(rm_btn)

        self.bl_scroll.setDocumentView_(doc_view)
