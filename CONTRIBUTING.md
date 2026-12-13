# Contributing to Meetings Countdown Pro

Thanks for your interest in contributing! This guide covers everything you need to get a development environment running, build the macOS app bundle, and submit changes.

## Prerequisites

- **macOS 13+** (Ventura or later)
- **Python 3.14+** from the [python.org macOS installer](https://www.python.org/downloads/macos/) (recommended). Homebrew Python works for development, but `brew upgrade` can silently break virtual environments, and **release builds must use python.org Python** (see [Building the macOS App Bundle](#building-the-macos-app-bundle)). Do not use the system Python shipped with Xcode Command Line Tools (3.9, EOL).
- **Xcode Command Line Tools** (for `codesign` and `iconutil`):
  ```bash
  xcode-select --install
  ```
- **Git**

## Getting Started

```bash
git clone https://github.com/elarsson1/meetings-countdown-pro.git
cd meetings-countdown-pro
python3 -m venv venv
source venv/bin/activate
pip install -r requirements.txt
```

### Running the App

```bash
python -m meetings_countdown_pro
```

Or equivalently:

```bash
python main.py
```

On first launch, macOS will prompt for calendar access. Grant it — the app reads calendar events via EventKit to schedule countdowns.

## Project Structure

```
meetings-countdown-pro/
├── main.py                        # Entry point
├── requirements.txt               # Pinned dependencies
├── MeetingsCountdownPro.spec      # PyInstaller build spec
├── meetings_countdown_pro/        # Main package
│   ├── __init__.py
│   ├── __main__.py                # python -m support
│   ├── app.py                     # QApplication, menu bar, polling loop
│   ├── about_window.py            # About dialog, update check
│   ├── calendar_service.py        # EventKit integration (pyobjc)
│   ├── countdown_window.py        # Countdown window UI + animations
│   ├── audio_player.py            # QMediaPlayer wrapper, audio sync
│   ├── meeting.py                 # Meeting data model
│   ├── settings.py                # Settings model, load/save
│   ├── settings_window.py         # Settings UI (General, Calendars, Audio, AI)
│   ├── favicon_cache.py           # Async favicon fetching + disk cache
│   ├── notification_state.py      # Dedup state (notified.json)
│   ├── agent_launcher.py          # AI Integration: terminal launch
│   ├── rex_launcher.py            # AI Integration: Rex session/tab launch
│   └── assets/                    # SVG icons (includes icon.svg for About dialog)
├── assets/                        # App icon (SVG source + .icns)
├── tests/                         # Automated test suite (pytest + pytest-qt)
├── mockups/                       # HTML/CSS design mockups
├── SPEC.md                        # Product specification
└── TESTING.md                     # Test plan (automated + manual)
```

## Logging and Debugging

### Debug Mode

Run with `--debug` to enable verbose logging:

```bash
python -m meetings_countdown_pro --debug
```

This sets the log level to `DEBUG` (default is `INFO`). Log output goes to stderr in the format:

```
2026-03-28 14:30:00,123 [meetings_countdown_pro.app] DEBUG: Polling for upcoming meetings (mode=countdown_and_music)
```

### What Gets Logged

| Module | What it logs |
|---|---|
| `about_window.py` | Update check requests and results |
| `app.py` | Calendar access status, poll results, meeting scheduling, countdown triggers, back-to-back decisions, launch agent install/remove |
| `calendar_service.py` | EventKit queries, attendee parsing, meeting filtering |
| `audio_player.py` | Audio load/play/stop, device selection, sync timing |
| `agent_launcher.py` | AI integration command assembly, terminal launch |
| `rex_launcher.py` | Rex CLI path, session lookup/creation, tab open/close, bring-to-front failures |
| `settings_window.py` | Settings save/load issues |

### Tick / Audio Sync Diagnostics

With `--debug`, every countdown also writes timing diagnostics to `~/.config/meetings-countdown-pro/sync.log` (rotating, about 1 MB × 3), tagged `[sync]`. The fields are defined at the top of `meetings_countdown_pro/sync_diagnostics.py`. The useful ones:

- `late` — how long after its due time a tick fired.
- `shift` — how far the ticks were moved to follow the measured audio lag.
- `audio_err` / `beat_err` — how far the music is behind the meeting-anchored schedule, and how far each tick lands from its beat after allowing for the clock offset, according to the player's position (excludes output-device latency).
- `main thread stall` — the event loop went that long without servicing timers.
- `summary` — one line per countdown: catch-ups, worst lateness, stalls, beat error mean and spread.

Without `--debug` only a one-line "Audio lag … visual ticks shifted by …" message and any catch-up warnings are logged.

## Building the macOS App Bundle

### Use python.org Python

Release builds **must** use a venv created from the [python.org macOS installer](https://www.python.org/downloads/macos/), not Homebrew. PyInstaller bundles the interpreter you build with, and Homebrew's Python is compiled for the OS it was built on (e.g. macOS 27), so the resulting app won't launch on older macOS versions. The python.org build targets macOS 11 on Apple Silicon (10.15 for its Intel slice), below the app's macOS 13 minimum (set by Qt 6.11).

The spec file enforces this: the build fails if the interpreter, or the installed Qt, targets a newer macOS than `MIN_MACOS` in `MeetingsCountdownPro.spec`. Qt raises its minimum in minor releases (Qt 6.12 requires macOS 14.4), which is why `requirements.txt` caps PyQt6 below 6.12. To check a venv yourself (python.org prints `10.15`; Homebrew prints the host macOS version, e.g. `27`):

```bash
python -c "import sysconfig; print(sysconfig.get_config_var('MACOSX_DEPLOYMENT_TARGET'))"
```

If you need a fresh release venv:

```bash
/Library/Frameworks/Python.framework/Versions/3.15/bin/python3 -m venv venv
source venv/bin/activate
pip install -r requirements-dev.txt pyinstaller
```

### Install PyInstaller

```bash
pip install pyinstaller
```

### Build

```bash
pyinstaller MeetingsCountdownPro.spec --noconfirm
```

This produces `dist/Meetings Countdown Pro.app` (~100 MB). The spec file handles:

- Bundling the Python interpreter and all dependencies
- Including SVG assets
- Setting the app icon, bundle identifier (`com.axeltech.meetings-countdown-pro`), and Info.plist metadata
- Configuring `LSUIElement` (menu-bar app, no Dock icon)
- Adding calendar permission descriptions for macOS privacy prompts

### Ad-Hoc Code Signing

The app must be signed to run on macOS (especially Apple Silicon). Ad-hoc signing is free and requires no Apple Developer account:

```bash
codesign --force --deep -s - "dist/Meetings Countdown Pro.app"
```

Verify the signature:

```bash
codesign --verify --deep --strict "dist/Meetings Countdown Pro.app"
```

### Regenerating the App Icon

If you modify `assets/icon.svg`, regenerate the `.icns` file:

```bash
python3 -c "
import os, subprocess, sys
from PyQt6.QtWidgets import QApplication
from PyQt6.QtSvg import QSvgRenderer
from PyQt6.QtGui import QImage, QPainter
from PyQt6.QtCore import Qt, QSize

app = QApplication(sys.argv)
renderer = QSvgRenderer('assets/icon.svg')
iconset = 'assets/AppIcon.iconset'
sizes = {
    'icon_16x16.png': 16, 'icon_16x16@2x.png': 32,
    'icon_32x32.png': 32, 'icon_32x32@2x.png': 64,
    'icon_128x128.png': 128, 'icon_128x128@2x.png': 256,
    'icon_256x256.png': 256, 'icon_256x256@2x.png': 512,
    'icon_512x512.png': 512, 'icon_512x512@2x.png': 1024,
}
for name, size in sizes.items():
    img = QImage(QSize(size, size), QImage.Format.Format_ARGB32_Premultiplied)
    img.fill(Qt.GlobalColor.transparent)
    p = QPainter(img)
    p.setRenderHint(QPainter.RenderHint.Antialiasing)
    p.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
    renderer.render(p)
    p.end()
    img.save(os.path.join(iconset, name))
subprocess.run(['iconutil', '-c', 'icns', iconset, '-o', 'assets/AppIcon.icns'], check=True)
print('Done')
"
```

### Full Build + Sign (One-Liner)

```bash
pyinstaller MeetingsCountdownPro.spec --noconfirm && codesign --force --deep -s - "dist/Meetings Countdown Pro.app"
```

## Testing

The project has an automated test suite (389 tests) and a manual test checklist. See [TESTING.md](./TESTING.md) for full details.

### Running Automated Tests

```bash
pip install -r requirements-dev.txt   # first time only
pytest -v
```

Tests cover business logic, event filters, audio sync math, countdown window state, and the App controller. They run in ~1 second with no external dependencies.

### Test Expectations for Changes

Any change to the codebase should include the corresponding test updates:

- **Add or update automated tests** to cover the logic you changed. If you add a new feature with testable business logic, write tests for it. If you fix a bug, add a test that would have caught it.
- **All automated tests must pass** before submitting a PR. Run `pytest -v` and confirm 0 failures.
- **Update the manual checklist** in TESTING.md if your change adds new behavior that can only be verified manually (visual appearance, audio playback, macOS system integration, etc.).
- **Verify related manual tests** before submitting. If your change touches audio playback, run through the audio section of the manual checklist. If it touches the countdown window, visually verify it with Test Countdown in Settings. You don't need to re-run the entire manual checklist — just the sections relevant to your change.

## Submitting Changes

1. Fork the repository and create a feature branch from `main`.
2. Make your changes. Try to keep commits focused and well-described.
3. Test your changes:
   - Run `pytest -v` and confirm all automated tests pass.
   - Run the app and verify the feature or fix works.
   - Use Test Countdown and Quick Test in Settings to exercise the countdown flow.
   - Verify any manual test items from [TESTING.md](./TESTING.md) that relate to your change.
   - If you changed packaging or assets, do a full build and verify the `.app` launches.
4. Open a pull request against `main` with a clear description of what changed and why.

## Version Metadata

All release-visible strings are centralized in `meetings_countdown_pro/__init__.py`:

```python
__version__ = "1.0.0"
__app_name__ = "Meetings Countdown Pro"
__author__ = "Axel Larsson"
__author_email__ = "axel@axeltech.com"
__copyright_years__ = "2025–2026"
__license__ = "MIT"
__tagline__ = "Start every meeting like you're about to announce election results."
__repo_url__ = "https://github.com/elarsson1/meetings-countdown-pro"
```

These are used by the About dialog, the PyInstaller spec (bundle version, Info.plist), and the update check feature. To bump the version for a release, update `__version__` in this single file — the spec and About dialog pick it up automatically.

## Publishing a Release

1. **Update the version** in `meetings_countdown_pro/__init__.py`. Follow [semver](https://semver.org/): bump major for breaking changes, minor for new features, patch for bug fixes.

2. **Update `__copyright_years__`** if the release crosses into a new calendar year.

3. **Run the test suite** and confirm all tests pass:
   ```bash
   pytest -v
   ```

4. **Build and sign the app bundle:**
   ```bash
   pyinstaller MeetingsCountdownPro.spec --noconfirm && codesign --force --deep -s - "dist/Meetings Countdown Pro.app"
   ```

5. **Verify the build** — launch the `.app` from `dist/`, open About, and confirm the version string is correct. Then confirm nothing in the bundle requires a newer macOS than the stated minimum (the highest value printed should be `13.0` or lower):
   ```bash
   find "dist/Meetings Countdown Pro.app" -type f \( -perm +111 -o -name '*.so' -o -name '*.dylib' \) \
     -exec vtool -show-build {} \; 2>/dev/null | awk '/minos/{print $2}' | sort -V | tail -1
   ```

6. **Zip the app bundle** for distribution:
   ```bash
   cd dist && zip -yr "Meetings-Countdown-Pro-macOS-arm64.zip" "Meetings Countdown Pro.app" && cd ..
   ```
   The release asset is always named `Meetings-Countdown-Pro-macOS-arm64.zip` — the same name for every version (the release tag carries the version). Do not zip to a name with spaces: GitHub silently replaces spaces with dots on upload (e.g. `Meetings.Countdown.Pro.zip`).

7. **Write the release notes.** Start with a `## What's new` section describing the changes, then a `---` divider, then the `## Installation` section copied verbatim from the previous release, so every release carries the install and Gatekeeper bypass steps. Copy it with:
   ```bash
   gh release view v<PREVIOUS_VERSION> --json body -q .body | sed -n '/^## Installation/,$p'
   ```
   Check that the download step in the copied section names the asset from step 6.

8. **Create the GitHub release:**
   ```bash
   gh release create v<VERSION> "dist/Meetings-Countdown-Pro-macOS-arm64.zip" \
     --title "v<VERSION>" \
     --notes-file release-notes.md
   ```
   Replace `<VERSION>` with the version string (e.g., `1.0.0`). Tag with a `v` prefix (e.g., `v1.0.0`) — the update checker strips the `v` when comparing versions.

9. **Verify the update check** — open the About dialog in a previous version and click "Check for Updates" to confirm it detects the new release.

## Configuration Files

The app stores user configuration in `~/.config/meetings-countdown-pro/`. During development you may want to reset settings by removing this directory:

```bash
rm -rf ~/.config/meetings-countdown-pro/
```

## Key References

- [SPEC.md](./SPEC.md) — full product specification
- [TESTING.md](./TESTING.md) — test plan (automated + manual)
- [mockups/](./mockups/) — HTML/CSS design mockups for all UI states
