# Nemo Folder Thumbnails

<img width="563" height="695" alt="Screenshot from 2026-08-27 12-45-55" src="https://github.com/user-attachments/assets/bc5f51d2-2b0b-4cd2-a6ed-10fe60e3be78" />

Automatically show image, video, and PDF previews on folder icons in [Nemo](https://github.com/linuxmint/nemo), the Cinnamon file manager.

The extension works only in Nemo's large icon views. It leaves list, compact, and small-icon views untouched, preserves manually selected custom icons, supports mounted NAS folders, and performs media decoding outside Nemo so the file manager remains responsive.

## Features

- Generates a folder-shaped cover containing up to four media previews.
- Uses camera `.THM` sidecars or extracts representative video frames with `ffmpeg`.
- Marks every video tile with a high-contrast play badge.
- Renders the first page of PDFs with Poppler and marks each with a red `PDF` badge.
- Prefers media named `cover`, `folder`, `front`, `poster`, `preview`, or `thumbnail`.
- Can use media from one child-folder level when a folder has no direct media.
- Runs only for folders currently presented by Nemo.
- Activates only at the configured icon-view zoom level.
- Uses two isolated, asynchronous worker processes by default.
- Rechecks visible folders on each new qualifying view.
- Reloads the containing Nemo view only when the queue detects changed covers.
- Caches generated PNGs and automatically detects relevant changes.
- Never replaces a manually chosen custom icon.
- Supports remote SFTP and other GVfs folders through an opt-in toggle.
- Includes a diagnostics and maintenance CLI.

### View behavior

| Nemo view | Generated cover |
| --- | --- |
| Icon view, large/larger/largest | Shown |
| Icon view, standard or smaller | Hidden |
| List view | Hidden |
| Compact view | Hidden |

When a cover is hidden, its cached PNG is retained. Returning to a qualifying icon view restores it without rendering the image again.

## Requirements

- Linux with Nemo 3.x or newer
- `nemo-python`
- Python 3
- PyGObject with the Nemo 3.0 introspection bindings
- Pillow
- FFmpeg for videos without camera-generated thumbnails
- Poppler (`pdftocairo`) for first-page PDF previews

The extension has been tested with Nemo 6.4.5, nemo-python 6.4.0, Python 3.13, Pillow 11.3, FFmpeg 7.1.1, and Poppler 25.03.

## Installation

### 1. Install system dependencies

Ubuntu, Linux Mint, and Debian-based distributions:

```bash
sudo apt install nemo-python python3-pil python3-gi gir1.2-nemo-3.0 ffmpeg poppler-utils
```

Package names vary on other distributions. Install their equivalents for Nemo's Python extension loader, PyGObject, Pillow, FFmpeg, and Poppler.

### 2. Download the repository

Clone your GitHub repository or download and extract its ZIP archive:

```bash
git clone https://github.com/YOUR-USERNAME/nemo-folder-thumbnails.git
cd nemo-folder-thumbnails
```

Replace `YOUR-USERNAME` after publishing the repository.

### 3. Install for the current user

```bash
./install.sh
```

The installer writes only to the current user's directories:

- Runtime package: `${XDG_DATA_HOME:-~/.local/share}/nemo-folder-thumbnails`
- Nemo loader: `${XDG_DATA_HOME:-~/.local/share}/nemo-python/extensions`
- CLI: `~/.local/bin/nemo-folder-thumbnails`

Ensure `~/.local/bin` is present in `PATH` if you want to use the CLI by name.

### 4. Restart Nemo

```bash
nemo --quit
nemo >/dev/null 2>&1 &
```

Open **Nemo Preferences → Plugins**. The extension should appear under **Extensions** as `nemo-folder-thumbnails`. It is not a Nemo Action or Script, so it will not appear in those lists.

Verify the installation:

```bash
nemo-folder-thumbnails doctor
```

## Usage

There is no context-menu command needed to trigger generation. Open a containing folder in Nemo and select icon view at `large`, `larger`, or `largest` zoom. Covers are generated for the folders in that listing.

Right-click the background of any Nemo window, or right-click one folder, and open **Folder Thumbnail Options** to change either user-facing setting:

- **Generate on remote folders** is **Off** by default. Turn it on to scan SFTP and other remote GVfs locations already connected in Nemo.
- **Use child media for empty folders** is **On** by default. When enabled, a folder with no direct media can use media from its children; direct media is never mixed with child media.

Changing either option is saved immediately and reloads the current Nemo view. The settings are global, not specific to the folder where the menu was opened.

The first visit may take several seconds on a NAS or in a folder with many entries. Each later visit rechecks the visible folders, but normally produces fast cache hits. When a queue detects one or more changed covers, the extension reloads each affected Nemo window once after the queue drains. An unchanged queue does not reload the view.

A folder remains generic when it has no decodable image, supported video, or PDF within the configured search depth. Other document and application files are not used as cover sources.

## Media selection

The following filename stems are treated as explicit covers, in priority order:

```text
cover, folder, front, poster, preview, thumbnail
```

For example, `cover.jpg`, `Folder.PNG`, or `poster.mp4` is used alone. Without a named cover, the extension selects up to four recent camera-style filenames and adds representative fallbacks. Hidden files and symbolic links are ignored.

Candidate filename extensions include:

```text
avif bmp gif heic heif jpe jpeg jfif jpg jxl png tif tiff webp
```

Actual decoding support depends on the codecs enabled in the installed Pillow build. Unreadable or unsupported images are skipped.

Supported video filename extensions include:

```text
3g2 3gp avi flv m2ts m4v mkv mov mp4 mpeg mpg mts ogv ts webm wmv
```

When a video has a same-stem `.THM` file, such as `GX010001.MP4` and `GX010001.THM`, the camera thumbnail is used immediately. Otherwise FFmpeg seeks to five seconds and extracts a scaled frame. Very short clips fall back to a frame near the beginning. Every video tile receives a play badge so it remains distinguishable from a photo in mixed montages. Unreadable videos are skipped.

The supported PDF filename extension is `.pdf`.

PDF files use the first page as their preview. Poppler renders only that page at a bounded resolution in the isolated worker process. A red `PDF` badge distinguishes documents in mixed montages. Password-protected, malformed, or unreadable PDFs are skipped.

## Configuration

The defaults work without a configuration file. To customize them:

```bash
mkdir -p "${XDG_CONFIG_HOME:-$HOME/.config}/nemo-folder-thumbnails"
cp config.example.json "${XDG_CONFIG_HOME:-$HOME/.config}/nemo-folder-thumbnails/config.json"
```

| Setting | Default | Description |
| --- | ---: | --- |
| `icon_size` | `512` | Width and height of generated PNGs. |
| `max_images` | `4` | Maximum images in one montage. |
| `max_scan_entries` | `5000` | Maximum directory entries inspected for one visible folder. |
| `recursive_depth` | `1` | Child levels searched when child-media fallback is enabled; `0` means direct files only. |
| `allow_remote_folders` | `false` | Generate covers on SFTP and other non-native GVfs folders. Also togglable inside Nemo. |
| `use_child_folder_media` | `true` | For a folder without direct media, fall back to media in child folders. Also togglable inside Nemo. |
| `minimum_zoom_level` | `4` | Smallest Nemo icon zoom that enables covers. |
| `workers` | `2` | Maximum simultaneous renderer processes. |
| `video_seek_seconds` | `5.0` | Preferred timestamp for FFmpeg frame extraction. |
| `video_timeout_seconds` | `30` | Per-attempt FFmpeg timeout. |
| `pdf_timeout_seconds` | `30` | First-page Poppler rendering timeout. |
| `extensions` | built-in list | Candidate image extensions, including the leading dots. |
| `video_extensions` | built-in list | Candidate video extensions, including the leading dots. |
| `pdf_extensions` | `.pdf` | Candidate PDF extensions, including the leading dot. |
| `cover_names` | built-in list | Filename stems treated as explicit covers. |
| `cache_dir` | XDG cache path | Optional custom cache location. |

Nemo zoom levels are:

| Value | Nemo name |
| ---: | --- |
| `0` | smallest |
| `1` | smaller |
| `2` | small |
| `3` | standard |
| `4` | large |
| `5` | larger |
| `6` | largest |

Restart Nemo after changing the configuration. Set `minimum_zoom_level` to `6` if covers should appear only at the largest zoom.

An alternate configuration can be selected with `NEMO_FOLDER_THUMBNAILS_CONFIG=/path/to/config.json` before starting Nemo.

## Command-line tools

```bash
# Check dependencies
nemo-folder-thumbnails doctor

# Explain whether the current containing-folder view enables covers
nemo-folder-thumbnails view-state "/path/to/containing folder"

# Generate a cover without applying it
nemo-folder-thumbnails generate "/path/to/photo folder"

# Generate and apply a cover
nemo-folder-thumbnails generate --apply "/path/to/photo folder"

# Replace a manual custom icon explicitly
nemo-folder-thumbnails generate --apply --force "/path/to/photo folder"

# Clear a plugin-owned icon without touching manual icons
nemo-folder-thumbnails clear "/path/to/photo folder"

# Remove cache entries for folders that no longer exist
nemo-folder-thumbnails prune
```

## How it works

```text
Nemo shows a folder
        │
        ▼
InfoProvider checks containing-folder view and zoom
        │
        ▼
Gio.Subprocess runs a bounded worker outside Nemo
        │
        ├── scans for candidate images, videos, and PDFs
        ├── checks the JSON cache fingerprint
        └── renders a transparent PNG when stale
        │
        ▼
Extension sets metadata::custom-icon and refreshes Nemo
```

Refreshes are batched rather than emitted for every icon. A short drain debounce lets Nemo finish enumerating the current listing. If any worker rendered, added, or removed a cover, one `NemoWindow::reload` action repaints the containing folder after the queue drains. A queue made entirely of unchanged cache hits does not reload Nemo. A ten-second suppression window prevents an extension-triggered reload from starting an identical queue again; genuine navigation into the folder clears that guard and always starts a fresh check.

Nemo embeds Python in its GTK/GLib process. Pillow image decoding, FFmpeg frame extraction, and Poppler PDF rendering are deliberately isolated in `/usr/bin/python3` child processes. Those processes are launched and reaped through `Gio.Subprocess`, so neither decoding nor process waiting blocks Nemo's main loop.

The cache lives at `${XDG_CACHE_HOME:-~/.cache}/nemo-folder-thumbnails`. Every PNG has a JSON sidecar containing directory mtimes, candidate image size/mtime information, render settings, and the source folder. Cache files are replaced atomically so Nemo cannot observe a half-written image.

No files are written inside photo folders. Only GIO's `metadata::custom-icon` value is changed, and only plugin-owned values are removed automatically.

## Troubleshooting

### The extension is missing from Nemo Preferences

Run:

```bash
nemo-folder-thumbnails doctor
```

Confirm that `nemo-python` is installed, run `./install.sh` again, and fully restart Nemo. Python extension code cannot be reloaded inside an already running Nemo process.

### The extension is enabled, but a folder remains generic

Check that:

- The containing folder is in icon view at or above `minimum_zoom_level`.
- A supported, decodable image, video, or PDF exists within `recursive_depth`.
- FFmpeg is installed when a video has no matching `.THM` sidecar.
- Poppler's `pdftocairo` is installed for PDF previews.
- The folder does not already have a manual custom icon.
- The mounted drive is readable.

Inspect the view decision:

```bash
nemo-folder-thumbnails view-state "/path/to/containing folder"
```

### Debug logging

Start Nemo from a terminal with debug logging enabled:

```bash
nemo --quit
NEMO_FOLDER_THUMBNAILS_DEBUG=1 nemo
```

The terminal will show folders entering the queue, worker results, view-policy decisions, and metadata updates.

### Covers take time on a network share

Remote folders are skipped unless **Folder Thumbnail Options → Generate on remote folders** is enabled. When enabled, entry scans and source reads still depend on the mounted filesystem. Reduce `max_scan_entries` or `recursive_depth` for very large or slow shares. Once generated, unchanged folders use local cached PNGs.

## Development

Run the test suite from the repository root:

```bash
PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=src \
  /usr/bin/python3 -m unittest discover -s tests -v
```

After changing extension code:

```bash
./install.sh
nemo --quit
nemo >/dev/null 2>&1 &
```

Repository layout:

```text
bin/                         maintenance CLI
extension/                   tiny nemo-python loader
src/nemo_folder_thumbnails/  extension, worker, renderer, cache, and view policy
tests/                       unit tests
config.example.json          documented configuration starting point
install.sh                   per-user installer
uninstall.sh                 metadata-aware uninstaller
```

Contributions are welcome. Please keep filesystem scanning bounded, preserve manually selected icons, avoid doing media work on Nemo's main thread, and include tests for behavior changes.

## Uninstall

From the repository checkout:

```bash
./uninstall.sh
nemo --quit
```

The uninstaller first clears plugin-owned icons for reachable folders, then removes the loader, runtime package, and CLI. It retains the thumbnail cache because folders on a disconnected drive cannot have their metadata cleared safely. Delete the cache manually only after confirming that no folder still refers to it.

## Privacy

All scanning and rendering happens locally. The extension makes no network requests. Images, videos, and PDFs on a network share are read only through the share already mounted by the user.

## License

[MIT](LICENSE)
