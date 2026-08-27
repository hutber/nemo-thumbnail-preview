"""Resolve whether a containing folder is in Nemo's large icon view.

Nemo stores per-folder view choices as GIO metadata and may inherit them from
ancestors.  Keeping that resolution here makes the policy testable separately
from the extension lifecycle.
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any


ICON_VIEW_IDS = {
    "icon-view",
    "icon_view",
    "OAFIID:Nemo_File_Manager_Icon_View",
}


@dataclass(frozen=True)
class ViewState:
    """Resolved view name, numeric zoom, and the final enable/disable decision."""

    view: str
    zoom_level: int
    active: bool


def parse_zoom(value: Any, fallback: int) -> int:
    """Normalize Nemo's symbolic or metadata-string zoom into the range 0..6."""

    names = {
        "smallest": 0,
        "smaller": 1,
        "small": 2,
        "standard": 3,
        "large": 4,
        "larger": 5,
        "largest": 6,
    }
    if value is None:
        return fallback
    if isinstance(value, str) and value.casefold() in names:
        return names[value.casefold()]
    try:
        return min(6, max(0, int(value)))
    except (TypeError, ValueError):
        return fallback


def resolve_view_state(
    metadata_chain: list[dict[str, Any]],
    *,
    default_view: str,
    default_zoom: int,
    ignore_view_metadata: bool,
    inherit_folder_view: bool,
    minimum_zoom_level: int,
) -> ViewState:
    """Apply Nemo's metadata, inheritance, and global-default precedence rules."""

    view = default_view
    zoom = default_zoom

    if not ignore_view_metadata and metadata_chain:
        direct = metadata_chain[0]
        if direct.get("view"):
            view = str(direct["view"])
        elif inherit_folder_view:
            for metadata in metadata_chain[1:]:
                if metadata.get("view"):
                    view = str(metadata["view"])
                    break

        if direct.get("icon_zoom") is not None:
            zoom = parse_zoom(direct["icon_zoom"], default_zoom)
        elif inherit_folder_view:
            for metadata in metadata_chain[1:]:
                if metadata.get("icon_zoom") is not None:
                    zoom = parse_zoom(metadata["icon_zoom"], default_zoom)
                    break

    active = view in ICON_VIEW_IDS and zoom >= minimum_zoom_level
    return ViewState(view=view, zoom_level=zoom, active=active)


class NemoViewPolicy:
    """Resolve Nemo's current folder view from GSettings and folder metadata."""

    def __init__(self, minimum_zoom_level: int, ttl_seconds: float = 0.25):
        from gi.repository import Gio

        self._Gio = Gio
        self._minimum_zoom_level = minimum_zoom_level
        self._ttl_seconds = ttl_seconds
        self._cache: dict[Path, tuple[float, ViewState]] = {}
        self._preferences = Gio.Settings.new("org.nemo.preferences")
        self._icon_preferences = Gio.Settings.new("org.nemo.icon-view")
        self._preferences.connect("changed", self._settings_changed)
        self._icon_preferences.connect("changed", self._settings_changed)

    def _settings_changed(self, *_args: Any) -> None:
        """Invalidate decisions immediately when a Nemo preference changes."""

        self._cache.clear()

    def state_for(self, folder: Path) -> ViewState:
        """Return the current view decision, briefly caching repeated lookups."""

        now = time.monotonic()
        cached = self._cache.get(folder)
        if cached and now - cached[0] <= self._ttl_seconds:
            return cached[1]

        ignore_metadata = self._preferences.get_boolean("ignore-view-metadata")
        inherit = self._preferences.get_boolean("inherit-folder-viewer")
        default_view = self._preferences.get_string("default-folder-viewer")
        default_zoom = self._icon_preferences.get_enum("default-zoom-level")
        metadata_chain = [] if ignore_metadata else self._metadata_chain(folder, inherit)
        state = resolve_view_state(
            metadata_chain,
            default_view=default_view,
            default_zoom=default_zoom,
            ignore_view_metadata=ignore_metadata,
            inherit_folder_view=inherit,
            minimum_zoom_level=self._minimum_zoom_level,
        )
        self._cache[folder] = (now, state)
        return state

    def _metadata_chain(self, folder: Path, include_ancestors: bool) -> list[dict[str, Any]]:
        """Read view metadata from the folder and optionally each ancestor."""

        chain: list[dict[str, Any]] = []
        current = folder
        while True:
            try:
                info = self._Gio.File.new_for_path(str(current)).query_info(
                    "metadata::nemo-default-view,metadata::nemo-icon-view-zoom-level",
                    self._Gio.FileQueryInfoFlags.NONE,
                    None,
                )
                chain.append(
                    {
                        "view": info.get_attribute_string("metadata::nemo-default-view"),
                        "icon_zoom": info.get_attribute_string(
                            "metadata::nemo-icon-view-zoom-level"
                        ),
                    }
                )
            except Exception:
                chain.append({})

            if not include_ancestors or current.parent == current:
                break
            current = current.parent
        return chain
