"""Native macOS notification helper for credential expiration and alerts."""

from __future__ import annotations

import logging
import subprocess
import sys

logger = logging.getLogger(__name__)


def _send_via_usernotifications(title: str, subtitle: str, body: str) -> bool:
    """Attempt native UNUserNotificationCenter delivery (requires a bundled app ID)."""
    if sys.platform != "darwin":
        return False
    try:
        from Foundation import NSBundle
        import UserNotifications as UN

        bundle_id = NSBundle.mainBundle().bundleIdentifier()
        if not bundle_id:
            return False

        center = UN.UNUserNotificationCenter.currentNotificationCenter()
        content = UN.UNMutableNotificationContent.alloc().init()
        content.setTitle_(title)
        if subtitle:
            content.setSubtitle_(subtitle)
        content.setBody_(body)
        content.setSound_(UN.UNNotificationSound.defaultSound())

        request = UN.UNNotificationRequest.requestWithIdentifier_content_trigger_(
            f"apyt-music-{abs(hash((title, subtitle, body)))}",
            content,
            None,
        )
        center.addNotificationRequest_withCompletionHandler_(request, None)
        return True
    except Exception as exc:
        logger.debug("UNUserNotificationCenter unavailable, falling back: %s", exc)
        return False


def _send_via_osascript(title: str, subtitle: str, body: str) -> bool:
    """Deliver a native macOS notification via osascript without shell injection."""
    if sys.platform != "darwin":
        return False
    script = (
        "on run argv\n"
        "  set msgBody to item 1 of argv\n"
        "  set msgTitle to item 2 of argv\n"
        "  set msgSubtitle to item 3 of argv\n"
        "  display notification msgBody with title msgTitle subtitle msgSubtitle\n"
        "end run"
    )
    try:
        proc = subprocess.run(
            ["osascript", "-e", script, body, title, subtitle],
            capture_output=True,
            text=True,
            timeout=5.0,
            check=False,
        )
        return proc.returncode == 0
    except Exception as exc:
        logger.warning("Failed to deliver osascript notification: %s", exc)
        return False


def send_notification(title: str, subtitle: str, body: str) -> bool:
    """Send a native macOS notification using UNUserNotificationCenter or osascript fallback."""
    if _send_via_usernotifications(title, subtitle, body):
        return True
    return _send_via_osascript(title, subtitle, body)
