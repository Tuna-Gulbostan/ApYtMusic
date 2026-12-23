"""Native NSPopover controller coordinating Main and Settings views with thread-safe updates."""

from __future__ import annotations

import logging
import threading
from pathlib import Path
from typing import Any

import objc
from AppKit import (
    NSAlert,
    NSAlertFirstButtonReturn,
    NSAlertStyleWarning,
    NSApplication,
    NSApplicationActivateAllWindows,
    NSApplicationActivateIgnoringOtherApps,
    NSBackingStoreBuffered,
    NSFloatingWindowLevel,
    NSPanel,
    NSPasteboard,
    NSPasteboardTypeString,
    NSPopover,
    NSPopoverBehaviorTransient,
    NSRectEdgeMinY,
    NSRunningApplication,
    NSScreen,
    NSViewController,
    NSVisualEffectBlendingModeBehindWindow,
    NSVisualEffectMaterialPopover,
    NSVisualEffectStateActive,
    NSVisualEffectView,
    NSWindowCollectionBehaviorFullScreenAuxiliary,
    NSWindowCollectionBehaviorMoveToActiveSpace,
    NSWindowStyleMaskClosable,
    NSWindowStyleMaskTitled,
    NSWindowStyleMaskUtilityWindow,
    NSWorkspace,
)
from Foundation import NSMakeRect, NSMakeSize, NSURL
from PyObjCTools import AppHelper

from apyt_music.engine import RadioEngine
from apyt_music.launchagent import (
    install_launchagent,
    is_launchagent_installed,
    uninstall_launchagent,
)
from apyt_music.models import AppStatus, ResumeMode, TrackInfo
from apyt_music.ui.main_view import MainPopoverView
from apyt_music.ui.settings_view import SettingsPopoverView
from apyt_music.ui.state import (
    CredentialManager,
    SettingsTab,
    build_main_view_snapshot,
)
from apyt_music.ui.widgets import POPOVER_HEIGHT, POPOVER_WIDTH, SETTINGS_HEIGHT, get_switch_state

logger = logging.getLogger(__name__)


def _activate_app() -> None:
    """Bring this accessory app's windows forward reliably across macOS 13–27."""
    try:
        NSRunningApplication.currentApplication().activateWithOptions_(
            NSApplicationActivateAllWindows | NSApplicationActivateIgnoringOtherApps
        )
    except Exception:
        pass
    try:
        app = NSApplication.sharedApplication()
        if hasattr(app, "activate"):
            app.activate()
        else:
            app.activateIgnoringOtherApps_(True)
    except Exception:
        pass


def _is_status_button_visible(button: Any) -> bool:
    """Return True if NSStatusBarButton has a laid-out, on-screen window not hidden behind a MacBook notch."""
    if button is None:
        return False
    try:
        win = button.window()
        if win is None or not win.isVisible():
            return False
        frame = win.frame()
        if frame.size.width <= 0 or frame.size.height <= 0:
            return False
        screen = win.screen() or NSScreen.mainScreen()
        if screen is not None and hasattr(screen, "auxiliaryTopRightArea"):
            aux = screen.auxiliaryTopRightArea()
            if aux.size.width > 0 and frame.origin.x < (aux.origin.x - 10.0):
                return False
        return True
    except Exception:
        return False


class ApYtPopoverController(NSViewController):
    """AppKit view controller hosting the native NSPopover + floating NSPanel fallback."""

    def initWithEngine_logPath_(self, engine: RadioEngine, log_path: str):  # noqa: N802
        self = objc.super(ApYtPopoverController, self).initWithNibName_bundle_(None, None)
        if self is None:
            return None

        self._engine = engine
        self._log_path = Path(log_path)
        self._cred_mgr = CredentialManager(engine)
        self._is_open = False
        self._showing_settings = False
        self._main_ui: MainPopoverView | None = None
        self._settings_ui: SettingsPopoverView | None = None
        self._panel: Any = None

        self._popover = NSPopover.alloc().init()
        self._popover.setContentSize_(NSMakeSize(POPOVER_WIDTH, POPOVER_HEIGHT))
        self._popover.setBehavior_(NSPopoverBehaviorTransient)
        self._popover.setAnimates_(True)
        self._popover.setDelegate_(self)
        self._popover.setContentViewController_(self)

        # Subscribe to background engine updates (dispatched onto main thread only while open)
        self._engine.add_status_listener(self._on_engine_status_bg)
        self._engine.add_track_listener(self._on_engine_track_bg)
        return self

    @property
    def popover(self) -> Any:
        return self._popover

    @property
    def floating_panel(self) -> Any:
        return self._panel

    @property
    def is_shown(self) -> bool:
        panel_visible = bool(self._panel is not None and self._panel.isVisible())
        return bool(self._popover.isShown() or panel_visible)

    def loadView(self) -> None:  # noqa: N802
        effect_view = NSVisualEffectView.alloc().initWithFrame_(
            NSMakeRect(0, 0, POPOVER_WIDTH, POPOVER_HEIGHT)
        )
        effect_view.setMaterial_(NSVisualEffectMaterialPopover)
        effect_view.setBlendingMode_(NSVisualEffectBlendingModeBehindWindow)
        effect_view.setState_(NSVisualEffectStateActive)

        self._main_ui = MainPopoverView(self)
        effect_view.addSubview_(self._main_ui.root)
        self.setView_(effect_view)
        self._refresh_main_on_main_thread()

    def _ensure_settings_ui(self) -> SettingsPopoverView:
        if self._settings_ui is None:
            self._settings_ui = SettingsPopoverView(self)
            self._settings_ui.root.setHidden_(True)
            self.view().addSubview_(self._settings_ui.root)
        return self._settings_ui

    def _ensure_floating_panel(self) -> Any:
        if self._panel is None:
            style = (
                NSWindowStyleMaskTitled
                | NSWindowStyleMaskClosable
                | NSWindowStyleMaskUtilityWindow
            )
            panel = NSPanel.alloc().initWithContentRect_styleMask_backing_defer_(
                NSMakeRect(0, 0, POPOVER_WIDTH, POPOVER_HEIGHT),
                style,
                NSBackingStoreBuffered,
                False,
            )
            panel.setTitle_("ApYtMusic")
            panel.setFloatingPanel_(True)
            panel.setHidesOnDeactivate_(False)
            panel.setBecomesKeyOnlyIfNeeded_(False)
            panel.setLevel_(NSFloatingWindowLevel)
            panel.setReleasedWhenClosed_(False)
            panel.setCollectionBehavior_(
                NSWindowCollectionBehaviorMoveToActiveSpace
                | NSWindowCollectionBehaviorFullScreenAuxiliary
            )
            panel.setDelegate_(self)
            self._panel = panel
        return self._panel

    def _position_floating_panel(self, panel: Any) -> None:
        try:
            screen = NSScreen.mainScreen()
            if screen is None:
                screens = NSScreen.screens()
                screen = screens[0] if screens else None
            if screen is None:
                return
            vis = screen.visibleFrame()
            pframe = panel.frame()
            x = vis.origin.x + vis.size.width - pframe.size.width - 14.0
            y = vis.origin.y + vis.size.height - pframe.size.height - 14.0
            panel.setFrameOrigin_((x, y))
        except Exception:
            logger.debug("Could not position floating panel", exc_info=True)

    def _on_ui_opened(self) -> None:
        self._is_open = True
        self._engine.prewarm_current_track()
        self._engine.trigger_pending_scrobble_flush()
        self._refresh_active_view_on_main_thread()

    def showAsFloatingWindow(self) -> None:  # noqa: N802
        """Present the UI in a sleek floating NSPanel (reliable from Finder / behind notch)."""
        try:
            if self._popover.isShown():
                self._popover.close()
            self._popover.setContentViewController_(None)

            panel = self._ensure_floating_panel()
            cur_h = self._current_height()
            root = self.view()
            root.setFrame_(NSMakeRect(0, 0, POPOVER_WIDTH, cur_h))
            panel.setContentSize_(NSMakeSize(POPOVER_WIDTH, cur_h))
            panel.setContentView_(root)
            self._position_floating_panel(panel)

            self._on_ui_opened()
            _activate_app()
            panel.makeKeyAndOrderFront_(None)
            panel.orderFrontRegardless()
            logger.info("Presented ApYtMusic floating window (visible=%s)", bool(panel.isVisible()))
        except Exception:
            logger.exception("Failed to present ApYtMusic floating window")

    def closeFloatingWindow(self) -> None:  # noqa: N802
        if self._panel is not None:
            try:
                if self._panel.isVisible():
                    self._panel.orderOut_(None)
                self._panel.setContentView_(None)
            except Exception:
                logger.debug("Error closing floating window", exc_info=True)
        if not self._popover.isShown():
            self._is_open = False
            if self._main_ui is not None:
                self._main_ui.stop_animations()

    def showFromAppActivation_(self, button: Any) -> None:  # noqa: N802
        """Show the UI when launched or reopened from Finder/Applications.

        Prefers the native menu bar NSPopover anchored to ♫ whenever the status item is visible,
        and falls back to the floating NSPanel only if ♫ is hidden (e.g. behind the notch) or
        popover presentation fails.
        """
        if self._popover.isShown():
            _activate_app()
            return
        if self._panel is not None and self._panel.isVisible():
            _activate_app()
            self._panel.makeKeyAndOrderFront_(None)
            self._panel.orderFrontRegardless()
            return

        if _is_status_button_visible(button):
            try:
                if self._panel is not None:
                    self._panel.setContentView_(None)
                self._popover.setContentViewController_(self)
                _activate_app()
                self._popover.showRelativeToRect_ofView_preferredEdge_(
                    button.bounds(),
                    button,
                    NSRectEdgeMinY,
                )
                if self._popover.isShown():
                    logger.info("Presented ApYtMusic menu bar NSPopover (visible=True)")
                    return
                logger.info("Menu bar NSPopover did not stay shown; falling back to floating window.")
            except Exception as exc:
                logger.warning("Could not present menu bar NSPopover: %s", exc)
        else:
            logger.info("Status bar icon not visible on screen (possibly behind notch); opening floating window.")

        self.showAsFloatingWindow()

    def toggleRelativeToButton_(self, button: Any) -> None:  # noqa: N802
        if self._popover.isShown():
            self._popover.performClose_(button)
            return
        if self._panel is not None and self._panel.isVisible():
            self.closeFloatingWindow()
            return

        if _is_status_button_visible(button):
            try:
                if self._panel is not None:
                    self._panel.setContentView_(None)
                self._popover.setContentViewController_(self)
                _activate_app()
                self._popover.showRelativeToRect_ofView_preferredEdge_(
                    button.bounds(),
                    button,
                    NSRectEdgeMinY,
                )
                if self._popover.isShown():
                    return
                logger.info("NSPopover did not stay shown; falling back to floating window.")
            except Exception as exc:
                logger.warning("Could not present popover relative to status button: %s", exc)
        else:
            logger.info("Status bar icon not visible on screen (possibly behind notch); opening floating window.")

        self.showAsFloatingWindow()

    def closePopover(self) -> None:  # noqa: N802
        if self._popover.isShown():
            self._popover.performClose_(None)
        if self._panel is not None and self._panel.isVisible():
            self.closeFloatingWindow()

    # ------------------------------------------------------------------
    # NSPopoverDelegate & NSWindowDelegate Lifecycle (Zero Idle Timers When Closed)
    # ------------------------------------------------------------------
    def popoverWillShow_(self, _notification: Any) -> None:  # noqa: N802
        self._on_ui_opened()

    def popoverDidClose_(self, _notification: Any) -> None:  # noqa: N802
        if self._panel is None or not self._panel.isVisible():
            self._is_open = False
            if self._main_ui is not None:
                self._main_ui.stop_animations()

    def windowWillClose_(self, _notification: Any) -> None:  # noqa: N802
        if self._panel is not None:
            try:
                self._panel.setContentView_(None)
            except Exception:
                pass
        if not self._popover.isShown():
            self._is_open = False
            if self._main_ui is not None:
                self._main_ui.stop_animations()

    # ------------------------------------------------------------------
    # Thread-Safe Background Callbacks -> Main Cocoa Thread
    # ------------------------------------------------------------------
    def _on_engine_status_bg(self, _status: AppStatus, _detail: str) -> None:
        if self._is_open:
            AppHelper.callAfter(self._refresh_active_view_on_main_thread)

    def _on_engine_track_bg(self, _track: TrackInfo) -> None:
        if self._is_open:
            AppHelper.callAfter(self._refresh_active_view_on_main_thread)

    def _refresh_active_view_on_main_thread(self) -> None:
        self._refresh_main_on_main_thread()
        if self._showing_settings and self._settings_ui is not None:
            self._refresh_settings_on_main_thread()

    def _refresh_main_on_main_thread(self) -> None:
        if self._main_ui is None:
            return
        snap = build_main_view_snapshot(self._engine)
        self._main_ui.apply_snapshot(snap, self._engine.playlist_size)

    def _refresh_settings_on_main_thread(self) -> None:
        if self._settings_ui is None:
            return
        self._settings_ui.refresh_general(
            playlist_size=self._engine.playlist_size,
            resume_mode=self._engine.resume_mode,
            cooldown_days=self._engine.cooldown_days,
            scrobble_enabled=self._engine.scrobble_enabled,
            hot_standby_enabled=self._engine.hot_standby_enabled,
            paused=self._engine.paused,
        )
        self._settings_ui.refresh_accounts(self._cred_mgr.account_statuses())
        self._settings_ui.refresh_system(
            launch_at_login=is_launchagent_installed(),
            entries=self._engine.list_blacklist(),
        )

    def _current_height(self) -> float:
        return SETTINGS_HEIGHT if self._showing_settings else POPOVER_HEIGHT

    def _sync_container_size(self) -> None:
        height = self._current_height()
        size = NSMakeSize(POPOVER_WIDTH, height)
        if self.isViewLoaded():
            self.view().setFrame_(NSMakeRect(0, 0, POPOVER_WIDTH, height))
        self._popover.setContentSize_(size)
        if self._panel is not None and self._panel.isVisible():
            old_frame = self._panel.frame()
            top_y = old_frame.origin.y + old_frame.size.height
            self._panel.setContentSize_(size)
            new_frame = self._panel.frame()
            self._panel.setFrameOrigin_((old_frame.origin.x, top_y - new_frame.size.height))

    def _show_settings(self, tab: SettingsTab = SettingsTab.GENERAL) -> None:
        settings_ui = self._ensure_settings_ui()
        self._showing_settings = True
        self._sync_container_size()
        settings_ui.select_tab(tab)
        self._refresh_settings_on_main_thread()
        if self._main_ui is not None:
            self._main_ui.root.setHidden_(True)
        settings_ui.root.setHidden_(False)

    # ------------------------------------------------------------------
    # Main View Actions
    # ------------------------------------------------------------------
    @objc.IBAction
    def openSettingsClicked_(self, _sender: Any) -> None:  # noqa: N802
        self._show_settings(SettingsTab.GENERAL)

    @objc.IBAction
    def fixAuthClicked_(self, _sender: Any) -> None:  # noqa: N802
        self._show_settings(SettingsTab.ACCOUNTS)

    @objc.IBAction
    def backToMainClicked_(self, _sender: Any) -> None:  # noqa: N802
        self._showing_settings = False
        if self._settings_ui is not None:
            self._settings_ui.root.setHidden_(True)
        if self._main_ui is not None:
            self._main_ui.root.setHidden_(False)
        self._sync_container_size()
        self._refresh_main_on_main_thread()

    @objc.IBAction
    def startRadioClicked_(self, _sender: Any) -> None:  # noqa: N802
        self._engine.start_radio_from_current_track()
        self._refresh_main_on_main_thread()

    @objc.IBAction
    def refreshRadioClicked_(self, _sender: Any) -> None:  # noqa: N802
        self._engine.refresh_radio()
        self._refresh_main_on_main_thread()

    @objc.IBAction
    def likeTrackClicked_(self, _sender: Any) -> None:  # noqa: N802
        self._engine.like_current_track()

    @objc.IBAction
    def dislikeTrackClicked_(self, _sender: Any) -> None:  # noqa: N802
        self._engine.dislike_and_skip_current_track()
        if self._showing_settings:
            self._refresh_settings_on_main_thread()

    @objc.IBAction
    def togglePauseClicked_(self, _sender: Any) -> None:  # noqa: N802
        self._engine.toggle_paused()
        self._refresh_active_view_on_main_thread()

    @objc.IBAction
    def quitClicked_(self, _sender: Any) -> None:  # noqa: N802
        NSApplication.sharedApplication().terminate_(None)

    # ------------------------------------------------------------------
    # Settings View Actions — Tab 1 (General)
    # ------------------------------------------------------------------
    @objc.IBAction
    def settingsTabChanged_(self, sender: Any) -> None:  # noqa: N802
        if self._settings_ui is None:
            return
        idx = int(sender.selectedSegment())
        tab = SettingsTab(idx) if idx in (0, 1, 2) else SettingsTab.GENERAL
        self._settings_ui.select_tab(tab)
        self._refresh_settings_on_main_thread()

    @objc.IBAction
    def playlistSizeChanged_(self, sender: Any) -> None:  # noqa: N802
        size = 15 if int(sender.selectedSegment()) == 0 else 40
        self._engine.set_playlist_size(size)
        self._refresh_active_view_on_main_thread()

    @objc.IBAction
    def resumeModeChanged_(self, sender: Any) -> None:  # noqa: N802
        mode = (
            ResumeMode.SMART_SEEK
            if int(sender.selectedSegment()) == 0
            else ResumeMode.PAUSE_AND_START_FRESH
        )
        self._engine.set_resume_mode(mode)

    @objc.IBAction
    def cooldownChanged_(self, sender: Any) -> None:  # noqa: N802
        days = {0: 0, 1: 2, 2: 5}.get(int(sender.selectedSegment()), 0)
        self._engine.set_cooldown_days(days)

    @objc.IBAction
    def scrobbleSwitchChanged_(self, sender: Any) -> None:  # noqa: N802
        self._engine.set_scrobble_enabled(get_switch_state(sender))
        self._refresh_main_on_main_thread()

    @objc.IBAction
    def standbySwitchChanged_(self, sender: Any) -> None:  # noqa: N802
        self._engine.set_hot_standby(get_switch_state(sender))
        self._refresh_main_on_main_thread()

    @objc.IBAction
    def pauseSwitchChanged_(self, sender: Any) -> None:  # noqa: N802
        self._engine.set_paused(get_switch_state(sender))
        self._refresh_active_view_on_main_thread()

    # ------------------------------------------------------------------
    # Settings View Actions — Tab 2 (Accounts & Keys)
    # ------------------------------------------------------------------
    @objc.IBAction
    def pasteYtmHeadersClicked_(self, _sender: Any) -> None:  # noqa: N802
        settings_ui = self._ensure_settings_ui()
        pb = NSPasteboard.generalPasteboard()
        raw_clip = str(pb.stringForType_(NSPasteboardTypeString) or "")
        settings_ui.set_ytm_feedback("Saving & verifying with YouTube Music…", busy=True)

        def _worker() -> None:
            ok, msg = self._cred_mgr.save_and_verify_ytm_clipboard(raw_clip)

            def _finish() -> None:
                settings_ui.set_ytm_feedback(msg, ok=ok, busy=False)
                self._refresh_active_view_on_main_thread()

            AppHelper.callAfter(_finish)

        threading.Thread(target=_worker, name="apyt-ytm-verify", daemon=True).start()

    @objc.IBAction
    def saveAppleTokenClicked_(self, _sender: Any) -> None:  # noqa: N802
        settings_ui = self._ensure_settings_ui()
        user_token = str(settings_ui.apple_token_field.stringValue() or "")
        settings_ui.set_apple_feedback("Saving & verifying with Apple Music…", busy=True)

        def _worker() -> None:
            ok, msg = self._cred_mgr.save_and_verify_apple_user_token(user_token)

            def _finish() -> None:
                if ok:
                    settings_ui.apple_token_field.setStringValue_("")
                settings_ui.set_apple_feedback(msg, ok=ok, busy=False)
                self._refresh_active_view_on_main_thread()

            AppHelper.callAfter(_finish)

        threading.Thread(target=_worker, name="apyt-apple-verify", daemon=True).start()

    @objc.IBAction
    def refreshAppleBearerClicked_(self, _sender: Any) -> None:  # noqa: N802
        settings_ui = self._ensure_settings_ui()
        settings_ui.set_apple_feedback("Fetching fresh Bearer JWT from music.apple.com…", busy=True)

        def _worker() -> None:
            ok, msg = self._cred_mgr.auto_refresh_apple_bearer()

            def _finish() -> None:
                settings_ui.set_apple_feedback(msg, ok=ok, busy=False)
                self._refresh_active_view_on_main_thread()

            AppHelper.callAfter(_finish)

        threading.Thread(target=_worker, name="apyt-bearer-refresh", daemon=True).start()

    # ------------------------------------------------------------------
    # Settings View Actions — Tab 3 (System & Blacklist)
    # ------------------------------------------------------------------
    @objc.IBAction
    def launchAtLoginChanged_(self, sender: Any) -> None:  # noqa: N802
        enable = get_switch_state(sender)
        try:
            if enable:
                install_launchagent()
            else:
                uninstall_launchagent()
        except Exception as exc:
            logger.error("Failed toggling Launch at Login: %s", exc)
        self._refresh_settings_on_main_thread()

    @objc.IBAction
    def removeBlacklistItemClicked_(self, sender: Any) -> None:  # noqa: N802
        entry_id = int(sender.tag())
        self._engine.remove_blacklist_entry(entry_id)
        self._refresh_settings_on_main_thread()

    @objc.IBAction
    def clearBlacklistClicked_(self, _sender: Any) -> None:  # noqa: N802
        alert = NSAlert.alloc().init()
        alert.setAlertStyle_(NSAlertStyleWarning)
        alert.setMessageText_("Clear All Blocked Tracks?")
        alert.setInformativeText_(
            "Previously disliked tracks will be allowed to appear in future radio sessions again."
        )
        alert.addButtonWithTitle_("Clear All")
        alert.addButtonWithTitle_("Cancel")
        if int(alert.runModal()) == int(NSAlertFirstButtonReturn):
            self._engine.clear_blacklist()
            self._refresh_settings_on_main_thread()

    @objc.IBAction
    def openLogClicked_(self, _sender: Any) -> None:  # noqa: N802
        self._log_path.parent.mkdir(parents=True, exist_ok=True)
        if not self._log_path.exists():
            self._log_path.touch()
        url = NSURL.fileURLWithPath_(str(self._log_path))
        NSWorkspace.sharedWorkspace().openURL_(url)

    @objc.IBAction
    def openConfigFolderClicked_(self, _sender: Any) -> None:  # noqa: N802
        cfg_dir = self._engine.config.config_dir
        cfg_dir.mkdir(parents=True, exist_ok=True)
        url = NSURL.fileURLWithPath_(str(cfg_dir))
        NSWorkspace.sharedWorkspace().openURL_(url)
