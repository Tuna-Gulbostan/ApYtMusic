"""Native macOS status bar host with left-click NSPopover and right-click context menu."""

from __future__ import annotations

import fcntl
import gc
import logging
import os
import signal
import sys
from pathlib import Path
from typing import Any

from apyt_music.config import DEFAULT_LOG_FILE
from apyt_music.engine import RadioEngine
from apyt_music.models import AppStatus

logger = logging.getLogger(__name__)

MUSIC_NOTIFICATION_NAME = "com.apple.Music.playerInfo"
SHOW_POPOVER_NOTIFICATION_NAME = "com.apytmusic.app.showPopover"

_STATUS_BADGE_MAP = {
    AppStatus.IDLE: "♫",
    AppStatus.PREWARMING: "♫·",
    AppStatus.UPDATING: "♫↻",
    AppStatus.READY_STANDBY: "♫✓",
    AppStatus.PAUSED: "♫❚❚",
    AppStatus.AUTH_ERROR: "♫⚠",
}


def _nsdict_to_python(user_info: Any) -> dict[str, Any]:
    """Safely extract plain Python primitives from a PyObjC NSDictionary."""
    if not user_info:
        return {}
    result: dict[str, Any] = {}
    for key in ("Player State", "Name", "Artist", "Album", "Total Time"):
        try:
            val = user_info.get(key)
        except Exception:
            val = None
        if val is None:
            continue
        if key == "Total Time":
            try:
                result[key] = int(val)
            except (TypeError, ValueError):
                result[key] = 0
        else:
            result[key] = str(val)
    return result


def _acquire_single_instance_lock(lock_path: Path) -> int | None:
    """Acquire a non-blocking exclusive flock; return fd if primary instance, or None if already running."""
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        os.ftruncate(fd, 0)
        os.write(fd, f"{os.getpid()}\n".encode("ascii"))
        return fd
    except BlockingIOError:
        os.close(fd)
        return None


def _notify_existing_instance_to_show_popover() -> None:
    """Ask the already-running ApYtMusic instance to pop open its NSPopover."""
    from Foundation import NSDistributedNotificationCenter, NSDate, NSRunLoop

    center = NSDistributedNotificationCenter.defaultCenter()
    center.postNotificationName_object_userInfo_deliverImmediately_(
        SHOW_POPOVER_NOTIFICATION_NAME,
        None,
        None,
        True,
    )
    NSRunLoop.currentRunLoop().runUntilDate_(NSDate.dateWithTimeIntervalSinceNow_(0.05))


def run_menubar_app(
    engine: RadioEngine,
    *,
    log_file: Path = DEFAULT_LOG_FILE,
    headless: bool = False,
    show_popover_on_launch: bool = False,
) -> int:
    """Launch the zero-polling NSRunLoop / NSStatusBar + NSPopover application on macOS."""
    if sys.platform != "darwin":
        raise RuntimeError("ApYtMusic menu bar app requires macOS (darwin).")

    # Single-instance guard (skipped in dry-run/headless test runs so isolated tests never collide)
    instance_lock_fd: int | None = None
    if not headless and not engine._dry_run:
        lock_file = log_file.parent / "apyt_music.instance.lock"
        instance_lock_fd = _acquire_single_instance_lock(lock_file)
        if instance_lock_fd is None:
            logger.info("ApYtMusic is already running; signaling existing instance to open popover.")
            _notify_existing_instance_to_show_popover()
            engine.shutdown()
            return 0

    import objc
    from AppKit import (
        NSApplication,
        NSApplicationActivationPolicyAccessory,
        NSEvent,
        NSEventMaskKeyDown,
        NSEventMaskLeftMouseUp,
        NSEventMaskRightMouseUp,
        NSEventModifierFlagCommand,
        NSEventModifierFlagControl,
        NSEventModifierFlagOption,
        NSEventTypeRightMouseDown,
        NSEventTypeRightMouseUp,
        NSMenu,
        NSMenuItem,
        NSStatusBar,
        NSVariableStatusItemLength,
        NSWorkspace,
    )
    from Foundation import (
        NSDate,
        NSDistributedNotificationCenter,
        NSFileHandle,
        NSFileHandleReadCompletionNotification,
        NSNotificationCenter,
        NSObject,
        NSRunLoop,
        NSURL,
    )

    # Zero-polling signal pipe so SIGINT/SIGTERM wakes NSRunLoop immediately without timers.
    sig_read_fd, sig_write_fd = os.pipe()
    for fd in (sig_read_fd, sig_write_fd):
        flags = fcntl.fcntl(fd, fcntl.F_GETFL)
        fcntl.fcntl(fd, fcntl.F_SETFL, flags | os.O_NONBLOCK)

    prev_wakeup_fd = signal.set_wakeup_fd(sig_write_fd, warn_on_full_buffer=False)

    def _noop_signal_handler(_signum: int, _frame: Any) -> None:
        pass

    signal.signal(signal.SIGINT, _noop_signal_handler)
    signal.signal(signal.SIGTERM, _noop_signal_handler)

    class ApYtAppDelegate(NSObject):
        """Cocoa app delegate hosting NSStatusItem, lazy NSPopover, and Music.app observer."""

        def initWithEngine_logPath_headless_(self, eng: RadioEngine, log_path: str, is_headless: bool):  # noqa: N802
            self = objc.super(ApYtAppDelegate, self).init()
            if self is None:
                return None
            self._engine = eng
            self._log_path = log_path
            self._headless = bool(is_headless)
            self._status_item = None
            self._popover_ctrl = None
            self._context_menu = None
            self._ctx_pause_item = None
            self._hotkey_monitor = None
            self._sig_handle = None
            return self

        def setupObservers(self) -> None:  # noqa: N802
            dist_center = NSDistributedNotificationCenter.defaultCenter()
            dist_center.addObserver_selector_name_object_(
                self,
                "handleMusicNotification:",
                MUSIC_NOTIFICATION_NAME,
                None,
            )
            dist_center.addObserver_selector_name_object_(
                self,
                "handleShowPopoverNotification:",
                SHOW_POPOVER_NOTIFICATION_NAME,
                None,
            )

            self._sig_handle = NSFileHandle.alloc().initWithFileDescriptor_closeOnDealloc_(
                sig_read_fd, True
            )
            NSNotificationCenter.defaultCenter().addObserver_selector_name_object_(
                self,
                "handleSignalWakeup:",
                NSFileHandleReadCompletionNotification,
                self._sig_handle,
            )
            self._sig_handle.readInBackgroundAndNotify()

            logger.info("Subscribed to %s via NSDistributedNotificationCenter", MUSIC_NOTIFICATION_NAME)

        def setupStatusBar(self) -> None:  # noqa: N802
            if self._headless:
                return

            status_bar = NSStatusBar.systemStatusBar()
            self._status_item = status_bar.statusItemWithLength_(NSVariableStatusItemLength)
            button = self._status_item.button()
            if button is not None:
                button.setTarget_(self)
                button.setAction_("statusItemClicked:")
                button.sendActionOn_(NSEventMaskLeftMouseUp | NSEventMaskRightMouseUp)

            # Minimal power-user fallback context menu on Right-Click
            ctx = NSMenu.alloc().init()
            ctx.setAutoenablesItems_(False)

            start_item = NSMenuItem.alloc().initWithTitle_action_keyEquivalent_(
                "Start Radio", "startRadioClicked:", ""
            )
            start_item.setTarget_(self)
            ctx.addItem_(start_item)

            self._ctx_pause_item = NSMenuItem.alloc().initWithTitle_action_keyEquivalent_(
                "Pause", "togglePauseClicked:", ""
            )
            self._ctx_pause_item.setTarget_(self)
            ctx.addItem_(self._ctx_pause_item)

            ctx.addItem_(NSMenuItem.separatorItem())

            open_log_item = NSMenuItem.alloc().initWithTitle_action_keyEquivalent_(
                "Open Log File", "openLogClicked:", ""
            )
            open_log_item.setTarget_(self)
            ctx.addItem_(open_log_item)

            quit_item = NSMenuItem.alloc().initWithTitle_action_keyEquivalent_(
                "Quit ApYtMusic", "quitClicked:", ""
            )
            quit_item.setTarget_(self)
            ctx.addItem_(quit_item)

            self._context_menu = ctx
            self._refreshStatusButton()

            if self._engine.config.hotkey_enabled:
                self._registerGlobalHotkey()

        def _ensurePopoverController(self) -> Any:  # noqa: N802
            if self._popover_ctrl is None:
                from apyt_music.ui.popover import ApYtPopoverController

                self._popover_ctrl = ApYtPopoverController.alloc().initWithEngine_logPath_(
                    self._engine,
                    self._log_path,
                )
            return self._popover_ctrl

        def _registerGlobalHotkey(self) -> None:  # noqa: N802
            """Register Ctrl+Option+Cmd + R/L/D global hotkeys (requires Accessibility permission)."""
            target_mods = (
                NSEventModifierFlagCommand
                | NSEventModifierFlagOption
                | NSEventModifierFlagControl
            )

            def _on_key(event: Any) -> None:
                try:
                    mods = int(event.modifierFlags()) & target_mods
                    if mods != target_mods:
                        return
                    chars = str(event.charactersIgnoringModifiers() or "").lower()
                    if chars == "r":
                        logger.info("Global hotkey Ctrl+Option+Cmd+R triggered (Start Radio)")
                        self._engine.start_radio_from_current_track()
                    elif chars == "l":
                        logger.info("Global hotkey Ctrl+Option+Cmd+L triggered (Dual Like)")
                        self._engine.like_current_track()
                    elif chars == "d":
                        logger.info("Global hotkey Ctrl+Option+Cmd+D triggered (Dislike & Skip)")
                        self._engine.dislike_and_skip_current_track()
                except Exception:
                    logger.debug("Global hotkey callback error", exc_info=True)

            try:
                self._hotkey_monitor = NSEvent.addGlobalMonitorForEventsMatchingMask_handler_(
                    NSEventMaskKeyDown, _on_key
                )
            except Exception as exc:
                logger.debug("Global hotkey registration unavailable: %s", exc)

        def applicationDidFinishLaunching_(self, _notification: Any) -> None:  # noqa: N802
            self.setupObservers()
            self.setupStatusBar()
            gc.collect()
            logger.info(
                "ApYtMusic ready (playlist_size=%d, resume_mode=%s, scrobble=%s, cooldown=%dd, hot_standby=%s, headless=%s)",
                self._engine.playlist_size,
                self._engine.resume_mode.value,
                self._engine.scrobble_enabled,
                self._engine.cooldown_days,
                self._engine.hot_standby_enabled,
                self._headless,
            )
            if show_popover_on_launch and not self._headless:
                self.performSelector_withObject_afterDelay_("showPopoverExplicitly:", None, 0.30)

        def applicationShouldHandleReopen_hasVisibleWindows_(self, _sender: Any, has_visible: bool) -> bool:  # noqa: N802
            """Handle Finder/Applications double-click or `open ApYtMusic.app` while already running."""
            logger.info(
                "Received macOS reopen event (hasVisibleWindows=%s); presenting UI.",
                bool(has_visible),
            )
            self.showPopoverExplicitly_(None)
            return True

        def applicationWillTerminate_(self, _notification: Any) -> None:  # noqa: N802
            self._cleanup()

        def _cleanup(self) -> None:
            if self._popover_ctrl is not None:
                try:
                    self._popover_ctrl.closePopover()
                except Exception:
                    pass
            try:
                NSDistributedNotificationCenter.defaultCenter().removeObserver_(self)
                NSNotificationCenter.defaultCenter().removeObserver_(self)
            except Exception:
                pass
            if self._hotkey_monitor is not None:
                try:
                    NSEvent.removeMonitor_(self._hotkey_monitor)
                except Exception:
                    pass
                self._hotkey_monitor = None
            try:
                self._engine.shutdown()
            except Exception:
                logger.exception("Error shutting down engine")
            try:
                signal.set_wakeup_fd(prev_wakeup_fd)
            except Exception:
                pass
            try:
                os.close(sig_write_fd)
            except OSError:
                pass
            if instance_lock_fd is not None:
                try:
                    fcntl.flock(instance_lock_fd, fcntl.LOCK_UN)
                    os.close(instance_lock_fd)
                except OSError:
                    pass

        @objc.IBAction
        def statusItemClicked_(self, sender: Any) -> None:  # noqa: N802
            if self._status_item is None:
                return
            button = self._status_item.button()
            if button is None:
                return

            event = NSApplication.sharedApplication().currentEvent()
            is_right_click = False
            if event is not None:
                ev_type = int(event.type())
                mods = int(event.modifierFlags())
                if ev_type in (int(NSEventTypeRightMouseUp), int(NSEventTypeRightMouseDown)) or (
                    mods & int(NSEventModifierFlagControl)
                ):
                    is_right_click = True

            if is_right_click:
                if self._popover_ctrl is not None:
                    self._popover_ctrl.closePopover()
                if self._ctx_pause_item is not None:
                    self._ctx_pause_item.setTitle_(
                        "Resume" if self._engine.paused else "Pause"
                    )
                if self._context_menu is not None and event is not None:
                    NSMenu.popUpContextMenu_withEvent_forView_(
                        self._context_menu,
                        event,
                        button,
                    )
                return

            ctrl = self._ensurePopoverController()
            ctrl.toggleRelativeToButton_(sender or button)

        @objc.IBAction
        def handleMusicNotification_(self, notification: Any) -> None:  # noqa: N802
            payload = _nsdict_to_python(notification.userInfo())
            self._engine.handle_player_notification(payload)

        @objc.IBAction
        def handleShowPopoverNotification_(self, _notification: Any) -> None:  # noqa: N802
            logger.info("Received show-UI IPC notification from second launch.")
            self.showPopoverExplicitly_(None)

        @objc.IBAction
        def showPopoverExplicitly_(self, _sender: Any) -> None:  # noqa: N802
            if self._headless:
                return
            try:
                button = self._status_item.button() if self._status_item is not None else None
                ctrl = self._ensurePopoverController()
                ctrl.showFromAppActivation_(button)
            except Exception:
                logger.exception("Error showing ApYtMusic UI")

        @objc.IBAction
        def handleSignalWakeup_(self, _notification: Any) -> None:  # noqa: N802
            logger.info("Received termination signal; shutting down cleanly.")
            if self._headless:
                self._cleanup()
                sys.exit(0)
            NSApplication.sharedApplication().terminate_(None)

        @objc.IBAction
        def refreshUI_(self, _sender: Any) -> None:  # noqa: N802
            self._refreshStatusButton()

        def _refreshStatusButton(self) -> None:  # noqa: N802
            if self._headless or self._status_item is None:
                return
            status = self._engine.status
            detail = self._engine.status_detail
            button = self._status_item.button()
            if button is not None:
                button.setTitle_(_STATUS_BADGE_MAP.get(status, "♫"))
                button.setToolTip_(
                    f"ApYtMusic — {status.value}" + (f" ({detail})" if detail else "")
                )

        @objc.IBAction
        def startRadioClicked_(self, _sender: Any) -> None:  # noqa: N802
            self._engine.start_radio_from_current_track()

        @objc.IBAction
        def togglePauseClicked_(self, _sender: Any) -> None:  # noqa: N802
            self._engine.toggle_paused()
            self._refreshStatusButton()

        @objc.IBAction
        def openLogClicked_(self, _sender: Any) -> None:  # noqa: N802
            path = Path(self._log_path)
            path.parent.mkdir(parents=True, exist_ok=True)
            if not path.exists():
                path.touch()
            url = NSURL.fileURLWithPath_(str(path))
            NSWorkspace.sharedWorkspace().openURL_(url)

        @objc.IBAction
        def quitClicked_(self, _sender: Any) -> None:  # noqa: N802
            NSApplication.sharedApplication().terminate_(None)

    delegate = ApYtAppDelegate.alloc().initWithEngine_logPath_headless_(
        engine, str(log_file), headless
    )

    def _on_status(_status: AppStatus, _detail: str) -> None:
        delegate.performSelectorOnMainThread_withObject_waitUntilDone_("refreshUI:", None, False)

    engine.add_status_listener(_on_status)

    if headless:
        delegate.setupObservers()
        logger.info("ApYtMusic headless NSRunLoop sleeping natively (zero polling).")
        try:
            NSRunLoop.currentRunLoop().runUntilDate_(NSDate.distantFuture())
        except SystemExit:
            pass
        finally:
            delegate._cleanup()
        return 0

    app = NSApplication.sharedApplication()
    app.setActivationPolicy_(NSApplicationActivationPolicyAccessory)
    app.setDelegate_(delegate)
    app.run()
    return 0
