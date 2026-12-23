#!/usr/bin/env python3
"""Interactive setup wizard entrypoint for ApYtMusic credentials."""

from __future__ import annotations

import sys
from pathlib import Path

# Allow running directly without installing package editable first
_SRC = Path(__file__).resolve().parent / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from apyt_music.setup_wizard import main

if __name__ == "__main__":
    raise SystemExit(main())
