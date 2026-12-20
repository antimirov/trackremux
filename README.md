# TrackRemux

**TrackRemux** is a powerful Terminal User Interface (TUI) tool designed to help you clean up your video library. It allows you to interactively specify audio and subtitle tracks from your video files and remux them into clean, optimized containers without re-encoding the video stream.

*Vibe coded on a Friday evening out of necessity. "I'll just add one more thing" — every Saturday since.*

![Media Browser](docs/screenshots/media_browser.png)

> [!TIP]
> Check out the [CHANGELOG](CHANGELOG.md) to see what's new in the latest version!

## 🚀 Purpose

Modern media often comes with a bloat of unnecessary tracks - commentary audio, multiple languages you don't speak, or dozens of subtitle formats. **TrackRemux** simplifies the process of removing this clutter.

![Track selection](docs/screenshots/02_selection.png)

This not only saves significant disk space but also prevents the confusion and inconvenience of managing tracks in media players (like those on Smart TVs or mobile devices) where selecting the right audio or subtitle stream can be cumbersome or even impossible.

Instead of wrestling with complex `ffmpeg` command-line arguments for every single file, TrackRemux provides a visual interface to:
1.  **Scan** directories for video files.
2.  **Select** exactly which tracks you want to keep.
3.  **Remux** the file efficiently (Direct Stream Copy).

## ✨ Features

-   **Interactive TUI**: Built with `curses` for a fast, keyboard-centric workflow.
-   **Batch Processing**: Automatically detects and processes TV shows/series/collections sequentially.
    -   **Smart Detection**: Recognizes series patterns (S01E01, 1x01, Ep01) and groups by season.
    -   **Strict Structural Fingerprinting**: Safely groups files based on an identical layout of tracks, strictly enforcing matching track counts, languages, codecs, and channel layouts (e.g., separating WebDL AAC 2.0 files from Blu-Ray DTS-HD 5.1 files).
    -   **Unified Editing**: Edit one file, and automatically apply the same track selections and **logical reordering** (e.g., move Japanese audio to bottom) across the entire batch regardless of internal stream ID numbering.
    -   **Seamless Workflow**: Returning from a batch conversion automatically refreshes the selector view with updated metadata, allowing for a continuous "process next batch" rhythm.
-   **Rich Meta-data Explorer**:
    -   Displays file sizes, track counts, and audio languages at a glance.
    -   **Visual Status Indicators**: Instantly spot files that have already been converted (Green size) or are currently processing (Dim Yellow).
    -   **Folder Navigation**: Browse nested directory structures (`Enter` to open, `Esc` to go back).
-   **Deep Track Inspection**:
    -   **Track Reordering**: Move tracks up/down with `Shift+Arrow` keys to set their index in the final file.
    -   **External Tracks**: Automatically detects and integrates external audio/subtitle files (even in `Audio/` or `Subs/` subfolders).
    -   **Language Management**: Guesses 30+ language formats or supports manual setting via the `[L]` key.
    -   **Smart Language Inference**: Automatically recovers missing track languages from stream titles (e.g. "Russian") during scans—perfect for legacy AVI collections where language tags are often missing.
    -   **Metadata Persistence Bridge**: When you manually set a language for an AVI track, it's also saved into the stream title, ensuring the setting "sticks" and survives re-probes.
    -   **Donor Audio Track Import**: Press `[D]` to import fully synced, dubbed audio tracks directly from alternative movie releases sitting elsewhere in your library (Hybrid Remuxing). Built-in bulk `ebur128` deep analysis computes sub-millisecond sync offsets instantly without guesswork.
-   **Intelligent Output Management**:
    -   **Three Output Modes**: Choose between `[O]verwrite` (atomic in-place replacement), `[L]`ocal (save `converted_*` to CWD), or `[R]`emote (save `converted_*` next to source files).
    -   **Smart Batch Output**: Batch conversions automatically create a `converted_<directory>/` folder with original filenames preserved, instead of prefixing every file.
    -   **NAS-Safe Atomic Swaps**: Overwrites are safely processed in a hidden `.trackremux_staging/` directory and shifted via instantaneous atomic swaps to avoid media server race conditions, keeping original files safely in `.trackremux_trash/` for recovery.
    -   **Read-Only Detection**: Automatically warns when the source filesystem is read-only, preventing failed Overwrite/Remote saves.
-   **Intelligent HD Audio Fallbacks (THD/DTS → EAC3/AC3)**:
    -   Automatically transcode high-bitrate incompatible formats (DTS-HD MA, TrueHD, DTS) down to universally compatible `EAC3 5.1` (1024kbps) or `AC3 640k` via the `[C]` hotkey.
    -   Features a robust encoding safety net: if your version of `ffmpeg` encounters layout limitations (e.g. failing to encode 7.1 to EAC3), it automatically catches the failure and falls back to the next-best conversion format without breaking the batch.
    -   Features dynamic `THD`, `DTS`, or `PCM` badges directly inside the Explorer file list, including `DTS>AC3` etc. tracking conditionally encoded streams.
    -   Added `[D]` hotkey to explicitly filter media list views exclusively to files with high-definition audio formats (TrueHD, DTS, PCM).
-   **Smart Configurations & Profiles**:
    -   Build and utilize default setting profiles (`keep_langs`, `discard_langs`, `ac3` preference overrides).
    -   Interactive profile editor overlay via `[P]` — Enter to edit fields, cursor navigation, Enter to confirm and auto-save, Escape to discard changes.
    -   Profiles can be intelligently evaluated and interactively applied with `[A]` across matches to dramatically accelerate repetitive multi-file adjustments.
-   **Safe Conversion**:
    -   Uses `ffmpeg` for robust processing.
    -   Identifies edited assets automatically tracking changes reliably even across format shifts with its own `.mkv` metadata tag system: `trackremux_id`.
    -   Real-time accurate progress tracking based on frame ratios rather than arbitrary byte streams, complete with dynamically recalculated size reduction estimates during audio transcoding.

## 📸 Visual Walkthrough

### 1. Launch & Directory Scan
Scan any folder to instantly see track counts and sizes.
![Launch](docs/screenshots/01_launch.png)

### 2. Intelligent Track Selection
Pick exactly what you need. Audio previews help distinguish between different dubs or commentaries.
![Selecting Tracks](docs/screenshots/02_selection.png)

### 3. External Tracks & Language Editing
TrackRemux finds external subtitle/audio files automatically. You can also manually correct missing language tags.
![External Tracks](docs/screenshots/03_external_tracks.png)

### 4. Fast, Lossless Conversion
Watch the progress in real-time as ffmpeg remuxes your file at disk-IO speeds.
![Converting](docs/screenshots/04_conversion.png)

### 5. Background Task Queue
Press `[S]ave` to instantly queue files. The background worker remuxes them sequentially while you continue browsing and queuing more content. Press `[V]` to monitor the queue and view detailed stats for each task. The queue is fully **multi-instance safe** and supports auto-recovery—if your SSH session drops or your Mac restarts, simply open TrackRemux again and it will instantly adopt and resume any abandoned tasks.
![Background Queue](docs/screenshots/05_queue.png)

### 6. Successful Completion
Final sizes and success messages are displayed directly in the TUI upon completion.
![Result](docs/screenshots/06_completion.png)

### 7. Efficient Storage
Remuxing is lossless and fast. You can see the significant size savings in your directory listing without any quality loss.
![Result Difference](docs/screenshots/07_storage.png)

## 🛠️ Prerequisites

-   **Python 3.10+**
-   **FFmpeg** must be installed and accessible in your system PATH.
    -   macOS: `brew install ffmpeg`
    -   Linux: `sudo apt install ffmpeg` (or your distro's equivalent)
    -   Windows: `winget install Gyan.FFmpeg` (or `choco install ffmpeg`)
-   **Windows only:** Python does not ship `curses` on Windows, so the TUI
    needs the `windows-curses` package (the non-interactive CLI subcommands
    work without it):
    ```powershell
    pip install windows-curses
    ```
    Run the TUI in Windows Terminal for correct Unicode/mouse handling.

## 📦 Installation & Setup

### Option 1: Install as a Global Tool (Recommended)
The easiest way to use TrackRemux is to install it globally using `uv`:
```bash
uv tool install trackremux
```
Once installed, you can simply run `trackremux` from any directory.

### Option 2: Running from Source
If you prefer to run it directly from the repository:

1.  **Clone the repository**:
    ```bash
    git clone https://github.com/antimirov/trackremux.git
    cd trackremux
    ```

2.  **Run using the wrapper**:
    ```bash
    python3 trackremux.py /path/to/media
    ```

3.  **Run as a module**:
    ```bash
    python3 -m trackremux /path/to/media
    ```

4.  **Using `uv` (for development)**:
    ```bash
    uv sync
    uv run trackremux /path/to/media
    ```

## 🖥️ Usage

You can point TrackRemux to a directory (Explorer Mode) or a specific video file (Editor Mode).

### Explorer Mode (Directory)
Browse and process your entire library:
```bash
trackremux /path/to/your/movies
```

### Single File Mode
Jump straight into the track editor for a specific file:
```bash
trackremux "My Movie.mkv"
```

### Non-Interactive CLI Mode (Scripts & AI Agents)
When invoked without a TTY (e.g. piped or run by an AI agent), `trackremux` prints a warning to `stderr`, displays CLI help, and exits with status `2` instead of launching `curses`. Run `trackremux --cli` or any subcommand directly (all subcommands support `--json` / `--format json`):

```bash
# Scan, filter, and sort a folder by audio size (DTS/DTS-HD only)
trackremux scan /path/to/movies --sort audio_size --filter dts --json

# Filter all HD audio codecs (TrueHD, PCM, DTS, FLAC) and sort by audio track count
trackremux scan /path/to/movies --sort tracks --filter hd --recursive

# Inspect streams (including sibling external tracks)
trackremux inspect "My Movie.mkv" --include-external --json

# Edit, reorder, retag languages/titles, condition HD audio, or dry-run
trackremux remux "My Movie.mkv" --keep 1,2 --order 0,2,1 --set-lang 2=rus --convert-audio --dry-run --json

# Batch template remux across a directory
trackremux remux /path/to/show --batch --apply-profile --mode remote --dry-run

# Detect batches, discover/align donor tracks, manage profiles & queue, clean up
trackremux batches /path/to/show --json
trackremux donor "My Movie.mkv" /path/to/library --analyze --json
trackremux profile show --json
trackremux profile set --keep-langs eng,rus --prefer-ac3-over-hd true
trackremux queue list --json
trackremux queue move <task_id> up --json
trackremux queue run
trackremux cleanup /path/to/library --json
```

#### AI Agent Skill (`SKILL.md`)
The agent skill is bundled directly in the package (and stored canonically at [`skills/trackremux/SKILL.md`](skills/trackremux/SKILL.md)), so it works immediately after `pip install` or `uv tool install`:

```bash
# Print the bundled SKILL.md (or pass --json)
trackremux skill

# Install into a supported agent's skills directory
trackremux skill --install hermes   # ~/.hermes/skills/trackremux/SKILL.md
trackremux skill --install agents   # ./.agents/skills/trackremux/SKILL.md
trackremux skill --install gemini   # ~/.gemini/config/skills/trackremux/SKILL.md
trackremux skill --install claude   # ~/.claude/skills/trackremux/SKILL.md

# Or install to a custom directory
trackremux skill --dir /path/to/skills
```

---

## ⌨️ Keyboard Controls

### File Explorer
| Key | Action |
| :--- | :--- |
| **↑ / ↓** | Navigate file list |
| **PgUp / PgDn** | Scroll pages |
| **Enter** | Open selected file in Editor |
| **B** | Open Batch Selector (when batches detected) |
| **D** | Toggle Filter: All / HD Audio only |
| **M** | Toggle Mouse Support |
| **V** | Open Background Task Queue |
| **R** | Force re-scan current directory |
| **N / S / T / A** | Sort by **N**ame, **S**ize, **T**racks, **A**udio Size |
| **Q / Esc** | Quit Application |
| **Ctrl+C** | Force Quit instantly |

### Track Editor
| Key | Action |
| :--- | :--- |
| **Space** | Toggle Track (Keep/Discard) |
| **Enter** | Preview Track (Audio only) |
| **← / →** | Seek in preview |
| **↑ / ↓** | Navigate Tracks |
| **Shift+↑ / ↓** | Move selected track UP / DOWN |
| **L** | Set Language (manual edit) |
| **C** | Toggle HD Audio conditioning (THD/DTS → EAC3/AC3) |
| **P** | Open Profile editor (keep/discard languages, AC3 preference) |
| **A** | Apply saved profile to current file |
| **M** | Toggle Mouse Support |
| **S** | Save — Select output mode ([O]verwrite / [L]ocal / [R]emote) and enqueue |
| **Esc / Q** | Back to Explorer |

### Queue View
| Key | Action |
| :--- | :--- |
| **↑ / ↓** | Navigate queued jobs |
| **Shift+↑ / ↓** | Move selected pending job earlier / later in the queue |
| **PgUp / PgDn** | Scroll pages |
| **Space** | Stop / Resume background queue worker (stopping cancels ffmpeg; the file restarts from 0% on resume) |
| **D** | Delete selected non-running job (asks to confirm) |
| **C** | Clear completed and failed jobs (asks to confirm) |
| **?** | Show Help |
| **Esc / Q** | Back to previous screen |

## 🗺️ Roadmap

See [ROADMAP.md](ROADMAP.md) for the full feature roadmap. Highlights:

- ✅ **Batch Processing** — Completed in v0.6.0
- ✅ **In-Place Saving** — Overwrite / Local / Remote output modes — Completed in v0.7.0
- ✅ **Audio Conditioning** — Flatten DTS-HD / TrueHD to AC3 for universal playback — Completed in v0.7.0
- ✅ **Smart Defaults** — Auto-select tracks based on language config profiles — Completed in v0.7.0
- ✅ **Hybrid Remuxing** — Donor Track Import with automatic `ebur128` sync detection — Completed in v0.9.0
- ⚡ **Track Metadata** — Edit titles, set default/forced disposition flags
- 🔤 **Subtitle Sync** — Shift subtitle tracks ±N ms directly in the TUI before muxing
- 🏥 **Library Health Checks** — Detect corrupted bitstreams across large libraries
- 🧊 **Dry Run / Export** — Generate `.sh` scripts for remote NAS execution

## 🚀 CI/CD & Releases

Releases are automated via GitHub Actions using `uv`:

- **CI** ([`.github/workflows/ci.yml`](.github/workflows/ci.yml)): Runs on pushes to all branches (`**`), all pull requests, and manual `workflow_dispatch`, verifying compilation (`compileall`), linting (`ruff` + `flake8`), type checking (`ty` + `mypy`), unit tests, CLI startup (`--version`, `--cli`), `uv build`, and isolated wheel installation.
- **Release** ([`.github/workflows/release.yml`](.github/workflows/release.yml)): Triggers on `v*` tag pushes (or manual `workflow_dispatch`), verifies that the tag matches `pyproject.toml`, builds the wheel and sdist with `uv build`, publishes to PyPI with `uv publish` (using `UV_PUBLISH_USERNAME` and `UV_PUBLISH_PASSWORD` repository secrets), and creates/updates the GitHub Release with `CHANGELOG.md` notes and `dist/*` artifacts.

To cut a new release:
1. Bump `version` in `pyproject.toml`, run `uv lock`, and add the release section to `CHANGELOG.md`.
2. Commit the changes, tag the release, and push:
   ```bash
   git tag vX.Y.Z && git push origin main vX.Y.Z
   ```

## 📝 License

MIT License. See [LICENSE](LICENSE) for more details.