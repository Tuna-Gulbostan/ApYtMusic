"""Standalone PyInstaller entry point for the portable ApYtMusic.app bundle."""

from __future__ import annotations

import sys

from apyt_music.cli import main

if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
