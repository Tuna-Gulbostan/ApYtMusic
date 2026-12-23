<div align="center">

<img src="docs/icon.png" alt="ApYtMusic Icon" width="92" height="92" />

# ApYtMusic

**YouTube Music's personalized radio algorithm inside native Apple Music — preserving Lossless (24-bit/48 kHz) audio & AutoMix.**

[![Tests](https://github.com/Tuna-Gulbostan/ApYtMusic/actions/workflows/tests.yml/badge.svg)](https://github.com/Tuna-Gulbostan/ApYtMusic/actions/workflows/tests.yml)
![Platform](https://img.shields.io/badge/macOS-13%2B%20(Apple%20Silicon)-000000?logo=apple&logoColor=white)
![Python](https://img.shields.io/badge/Python-3.11%2B-3776AB?logo=python&logoColor=white)
![Idle CPU](https://img.shields.io/badge/Idle%20CPU-~0.0%25-2ea44f)
![License](https://img.shields.io/badge/License-MIT-blue.svg)

<br />

<img src="docs/popover.png" alt="ApYtMusic Native Menu Bar Popover" width="320" />

</div>

---

## Why ApYtMusic?

Apple Music delivers **Lossless (24-bit/48 kHz ALAC)** audio quality and seamless **AutoMix** transitions, while YouTube Music excels at **personalized music discovery and radio queues**.

**ApYtMusic** is an ultra-lightweight, zero-polling macOS menu bar app (pure native `AppKit` via PyObjC — no Electron or WebView) that bridges the two:
- Reads the song you're playing in `Music.app` via native macOS notifications (`0%` polling).
- Fetches a **15- or 40-track** personalized radio queue from your own YouTube Music account.
- Matches every track in parallel against the official Apple Music catalog (preferring studio originals) and launches your `YTM Live Radio` playlist inside `Music.app` with **Smart Resume** and native **Lossless + AutoMix**.
- Feeds your real listening durations (`playback` + `watchtime`), **Likes**, and **Dislikes** back to YouTube Music so your algorithm keeps learning while you listen on Apple Music.

## Performance & Security at a Glance

| Metric / Capability | Design |
| --- | --- |
| **Idle CPU Usage** | **`~0.0%`** — zero polling loops; sleeps natively on `NSRunLoop` via `NSDistributedNotificationCenter` + `os.pipe()` |
| **Memory Footprint** | **`<50 MB`** physical RAM (pure native `AppKit`, lazy imports) |
| **Audio Quality** | Native `Music.app` **Lossless (24-bit/48 kHz)** & **AutoMix** untouched |
| **Credential Storage** | Native macOS **Keychain** (`Security.framework`, `com.apytmusic.credentials`) — zero plaintext tokens on disk |
| **Apple Bearer Token** | **Auto-refreshes** with single-flight locking whenever Apple rotates the web JWT (`401`) |
| **Caching** | Local SQLite (WAL mode) 30-day match cache + play history + permanent blacklist |

## How It Works

```mermaid
flowchart LR
    M["Apple Music (Music.app)"] -- "com.apple.Music.playerInfo<br/>(Zero Polling)" --> E["RadioEngine<br/>(NSRunLoop)"]
    E -- "1. Seed Track & Chained Radio<br/>(15 / 40 tracks)" --> Y["YouTube Music API<br/>(Keychain Auth)"]
    E -- "2. Parallel Catalog Match<br/>(5 workers + SQLite Cache)" --> A["Apple Music Web API<br/>(Auto Bearer Refresh)"]
    A -- "3. Update YTM Live Radio" --> M
    E -- "4. Smart Resume + AutoMix" --> M
    E -- "5. Net Watchtime, Like & Dislike" --> Y
```

## Highlights

- **Native `NSPopover` Menu Bar UI (Pure `AppKit`, Zero WebView/Electron):**
  - **Left-click `♫`** opens a compact frosted-glass native macOS popover (`NSVisualEffectMaterialPopover`, auto Light & Dark Mode) with a live status dot, now-playing hero card, prominent **`Start Radio`** pill button with inline progress spinner, quick **`↻ Re-roll`** / **`♥ Like`** / **`✕ Dislike`** buttons, and daily telemetry stats.
  - **Right-click `♫`** opens a minimal power-user context menu (`Start Radio`, `Pause / Resume`, `Open Log File`, `Quit ApYtMusic`).
  - **In-Popover 3-Tab Settings (`⚙`):**
    - **General:** Switch `Playlist Size` (`15` / `40` songs), `Resume Mode` (`Smart Resume` / `Start 0:00`), `Anti-Repetition Cooldown` (`Off` / `2 Days` / `5 Days`, default `Off`), `YTM History & Watchtime`, `Hot-Standby Preload (6s)`, and `Pause Engine`.
    - **Accounts (Zero-Terminal Renewal):** Paste YouTube Music request headers directly from your clipboard into macOS Keychain, update your masked Apple Music `media-user-token`, or auto-refresh the public Apple `Bearer` JWT—with live verification and **automatic `Auth Error` recovery**.
    - **System:** Toggle **Launch at Login**, manage or clear blocked tracks in the **Blacklist Manager**, and open logs or the config folder.
- **Fast & Reliable Playback:**
  - **`popoverWillShow_` Pre-Warming:** Starts resolving YTM radio + parallel Apple catalog IDs in memory the instant you click `♫` (without modifying Apple Music until you click **Start Radio**).
  - **Smart Resume:** Captures your playback position before switching to `YTM Live Radio` and resumes seamlessly once Lossless ALAC buffering starts.
  - **Optional Hot-Standby Mode (Default OFF):** Silently pre-loads the radio playlist after 6 seconds on a new track for sub-second startup.
- **Two-Way YouTube Music Algorithm Training:**
  - Tracks net listened seconds across `Playing` / `Paused` / `Stopped` transitions (excluding paused time) and sends authenticated `stats/playback` + `stats/watchtime` signals with a shared 16-char `cpn` for qualifying listens (`>= 30s` and `>= 50%` or `>= 120s`), backed by an offline retry queue (`pending_scrobbles`).
- **One-Click Dual Like & Permanent Blacklist:**
  - **Like (`⌃⌥⌘L`):** Likes on YouTube Music and loves on Apple Music simultaneously.
  - **Dislike (`⌃⌥⌘D`):** Sends `DISLIKE` to YouTube Music, permanently blocks the track in SQLite `blacklist`, and skips immediately in `Music.app`.
- **Native Signed `ApYtMusic.app` Bundle:**
  - `./scripts/build_app.sh` renders a multi-resolution `ApYtMusic.icns` via native `AppKit`/`CoreGraphics`, compiles an in-process embedded-Python `arm64` Mach-O executable (preserving native `MenuBarAgent`, Keychain, and macOS bundle identity), validates `Info.plist` (`LSUIElement=true`), and signs `dist/ApYtMusic.app`.

## Installation

### Option 1: Download Standalone App (Recommended — No Python Required)

Requires **macOS 13+** (Apple Silicon `arm64`).

1. Download **`ApYtMusic-v0.1.0-macos-arm64.zip`** from the [**Releases**](https://github.com/Tuna-Gulbostan/ApYtMusic/releases) page.
2. Unzip and drag **`ApYtMusic.app`** into your **`/Applications`** folder.
3. Because this is an open-source app without a paid Apple Developer notarization certificate, run once in Terminal to clear macOS's download quarantine flag:
   ```bash
   xattr -cr /Applications/ApYtMusic.app
   ```
4. Double-click **`/Applications/ApYtMusic.app`** — the **`♫`** icon will appear in your menu bar.

### Option 2: Build from Source

Requires **macOS 13+**, **Xcode Command Line Tools** (`clang`), and **Python 3.11+**.

```bash
git clone https://github.com/Tuna-Gulbostan/ApYtMusic.git
cd ApYtMusic

# 1. Create virtual environment and install ApYtMusic
python3 -m venv .venv
.venv/bin/pip install --upgrade pip setuptools wheel
.venv/bin/pip install -e ".[dev]"

# 2. Build and install /Applications/ApYtMusic.app (links to local .venv)
./scripts/build_app.sh --install

# Or build a 100% standalone portable release zip (bundles Python + all deps):
.venv/bin/pip install -e ".[release]"
./scripts/build_release.sh
```

## Credential Setup & In-App Key Renewal

You can configure or renew credentials **directly inside the popover UI** (**`♫ → ⚙ → Accounts`**) with zero terminal usage, or via `.venv/bin/apyt-music-setup`:

> **macOS Keychain Prompt:** On first access, macOS will ask for your macOS login password to allow `ApYtMusic` to read `com.apytmusic.credentials` in your Keychain. Click **"Always Allow"** so background Launch at Login works silently thereafter.

1. **YouTube Music (`ytm_browser_auth`):**
   - Open [music.youtube.com](https://music.youtube.com) (signed in) → **DevTools → Network** → filter `browse` (`POST`) → click any section to trigger a request → copy the full **Request Headers** (`Cmd+C`, including `Cookie` and `X-Goog-AuthUser`).
   - Open **`♫ → ⚙ → Accounts`** and click **"Paste Headers & Save"** (reads `NSPasteboard` directly—never truncated—saves to macOS Keychain, verifies live, and auto-resumes if paused on `Auth Error`).
2. **Apple Music (`apple_media_user_token` & `apple_bearer_token`):**
   - Open [music.apple.com](https://music.apple.com) (signed in) → **DevTools → Network** → select any request to `amp-api.music.apple.com` → copy the **`Media-User-Token`** header value.
   - Paste it into the masked field in **`Accounts`** and click **"Save"**.
   - The public **`Bearer`** token is fetched and rotated automatically whenever Apple expires it (`401`), or on demand via **"Refresh Bearer"**.

## Usage & Global Hotkeys

- **Launch:** Double-click **`/Applications/ApYtMusic.app`** (or run `.venv/bin/apyt-music`).
- **Dry-Run Mode:** Test the UI & listener safely without touching Keychain, APIs, or `Music.app`:
  ```bash
  .venv/bin/apyt-music --dry-run
  ```
- **Global Shortcuts** *(require macOS **System Settings → Privacy & Security → Accessibility** permission)*:
  - `Ctrl + Option + Cmd + R` — **Start Radio from Current Track**
  - `Ctrl + Option + Cmd + L` — **Like Track (YouTube Music + Apple Music)**
  - `Ctrl + Option + Cmd + D` — **Dislike, Blacklist & Skip**
- **Launch at Login:** Enable **`Launch at Login`** under **`♫ → ⚙ → System`** (or run `./scripts/install_launchagent.sh` / `./scripts/uninstall_launchagent.sh`).

## Troubleshooting & FAQ

- **macOS asks for a password for `"com.apytmusic.credentials"`:** Enter your **macOS login password** and click **"Always Allow"** (may appear 2–3 times on first run for separate YTM / Apple Keychain items).
- **Global shortcuts (`⌃⌥⌘R/L/D`) don't respond:** Grant Accessibility permission to `ApYtMusic.app` under **System Settings → Privacy & Security → Accessibility**.
- **Red `Auth Error` banner appears:** Click **"Fix →"** in the banner to jump straight to **`Accounts`**, refresh the expired token/headers, and ApYtMusic will verify and resume automatically.
- **Check logs:** Click **`♫ → ⚙ → System → Open Log`** (logs are written to `~/Library/Logs/ApYtMusic/apyt_music.log`).

## Development & Tests

```bash
.venv/bin/pytest -v
```

## Acknowledgements

This project relies on the following open-source libraries:

- [**ytmusicapi**](https://github.com/sigma67/ytmusicapi) by [@sigma67](https://github.com/sigma67) (MIT License) — Unofficial Python API for YouTube Music.
- [**PyObjC**](https://github.com/ronaldoussoren/pyobjc) (MIT License) — Python bridge to macOS AppKit/Foundation frameworks.
- [**Requests**](https://github.com/psf/requests) (Apache-2.0 License) — HTTP library for Python.

Full license texts for all direct and transitive third-party dependencies are included in [THIRD_PARTY_LICENSES.txt](THIRD_PARTY_LICENSES.txt).

## Disclaimer

- ApYtMusic is an independent, unofficial open-source project provided for personal and educational use and is **not** affiliated with, endorsed by, or connected to Apple Inc. or Google LLC / YouTube. All trademarks belong to their respective owners.
- ApYtMusic does **not** bypass DRM, download, rip, or redistribute any audio or media files; it only manages playlist metadata and triggers playback inside the user's own official macOS `Music.app` using the user's own active subscriptions.
- **No Warranty / Limitation of Liability:** This software is provided **"AS IS"**, without warranty of any kind. You are solely responsible for how you use this software, for keeping your own account credentials secure, and for complying with the Terms of Service of Apple Music and YouTube Music. The author accepts no responsibility or liability for any account restrictions, data loss, or damages resulting from the use or misuse of this software.

## License

This project is licensed under the [MIT License](LICENSE). Third-party dependency licenses are listed in [THIRD_PARTY_LICENSES.txt](THIRD_PARTY_LICENSES.txt).
