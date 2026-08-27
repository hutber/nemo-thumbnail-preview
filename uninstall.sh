#!/usr/bin/env bash
set -euo pipefail

app_dir="${XDG_DATA_HOME:-$HOME/.local/share}/nemo-folder-thumbnails"
extension_file="${XDG_DATA_HOME:-$HOME/.local/share}/nemo-python/extensions/nemo-folder-thumbnails.py"
cli_file="$HOME/.local/bin/nemo-folder-thumbnails"

# Clear metadata first.  Manual custom icons are protected by ownership checks.
if [[ -x "$cli_file" ]]; then
    "$cli_file" clear-known || true
fi

# Remove only the exact files and directory created by install.sh.
rm -f -- "$extension_file" "$cli_file"
if [[ -d "$app_dir" ]]; then
    rm -r -- "$app_dir"
fi

echo 'Uninstalled Nemo Folder Thumbnails.'
echo 'The image cache was retained so unavailable drives do not get broken icon references.'
echo 'Restart Nemo with: nemo --quit'
