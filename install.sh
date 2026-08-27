#!/usr/bin/env bash
set -euo pipefail

# Resolve paths once so the script works from any current directory.
project_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
app_dir="${XDG_DATA_HOME:-$HOME/.local/share}/nemo-folder-thumbnails"
extension_dir="${XDG_DATA_HOME:-$HOME/.local/share}/nemo-python/extensions"
bin_dir="$HOME/.local/bin"

# Fail before copying anything when Nemo cannot load Python extensions.
if ! compgen -G '/usr/lib/*/nemo/extensions-3.0/libnemo-python.so' >/dev/null; then
    echo 'Missing nemo-python. Install dependencies first:' >&2
    echo '  sudo apt install nemo-python python3-pil' >&2
    exit 1
fi

if ! /usr/bin/python3 -c 'import PIL, gi; gi.require_version("Nemo", "3.0")' 2>/dev/null; then
    echo 'Missing Python runtime dependencies. Run:' >&2
    echo '  sudo apt install python3-pil python3-gi gir1.2-nemo-3.0' >&2
    exit 1
fi

# Video previews use camera .THM sidecars when available and ffmpeg otherwise.
if ! command -v ffmpeg >/dev/null 2>&1; then
    echo 'Missing ffmpeg, which is required for video previews. Run:' >&2
    echo '  sudo apt install ffmpeg' >&2
    exit 1
fi

# PDF previews rasterize the first page with Poppler in the worker process.
if ! command -v pdftocairo >/dev/null 2>&1; then
    echo 'Missing pdftocairo, which is required for PDF previews. Run:' >&2
    echo '  sudo apt install poppler-utils' >&2
    exit 1
fi

# Keep the extension loader tiny; the importable package lives separately.
install -d "$app_dir/nemo_folder_thumbnails" "$extension_dir" "$bin_dir"
cp -a "$project_dir/src/nemo_folder_thumbnails/." "$app_dir/nemo_folder_thumbnails/"
install -m 0644 "$project_dir/extension/nemo-folder-thumbnails.py" "$extension_dir/nemo-folder-thumbnails.py"
install -m 0755 "$project_dir/bin/nemo-folder-thumbnails" "$bin_dir/nemo-folder-thumbnails"

echo "Installed Nemo Folder Thumbnails for $USER."
echo 'Restart Nemo to load it:'
echo '  nemo --quit'
echo '  nemo &'
