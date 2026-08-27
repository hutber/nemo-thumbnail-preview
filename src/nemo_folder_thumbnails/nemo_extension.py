"""Nemo extension entry point and GLib-native worker orchestration.

Nemo embeds Python in its GTK/GLib process.  Image codecs and normal Python
subprocess waiting can conflict with that runtime, so all decoding happens in
isolated processes managed asynchronously by Gio.Subprocess.
"""

from __future__ import annotations

import json
import logging
import os
import time
from collections import deque
from pathlib import Path
from typing import Any

import gi

gi.require_version("Nemo", "3.0")
from gi.repository import Gio, GLib, GObject, Nemo  # noqa: E402

from .core import ThumbnailOutcome, load_config, owns_icon
from .view_policy import NemoViewPolicy


LOGGER = logging.getLogger("nemo-folder-thumbnails")
PLUGIN_DESCRIPTION = "Show image previews on folders in Nemo's large icon view"

if os.environ.get("NEMO_FOLDER_THUMBNAILS_DEBUG"):
    debug_handler = logging.StreamHandler()
    debug_handler.setFormatter(logging.Formatter("folder-thumbnails: %(message)s"))
    LOGGER.addHandler(debug_handler)
    LOGGER.setLevel(logging.DEBUG)


def _get_custom_icon(path: Path) -> str | None:
    """Read Nemo's custom-icon metadata without treating missing metadata as error."""

    try:
        info = Gio.File.new_for_path(str(path)).query_info(
            "metadata::custom-icon", Gio.FileQueryInfoFlags.NONE, None
        )
        return info.get_attribute_string("metadata::custom-icon")
    except GLib.Error:
        return None


def _set_custom_icon(path: Path, icon_uri: str | None) -> bool:
    """Set or unset GIO custom-icon metadata for one folder."""

    gio_file = Gio.File.new_for_path(str(path))
    try:
        if icon_uri:
            gio_file.set_attribute_string(
                "metadata::custom-icon",
                icon_uri,
                Gio.FileQueryInfoFlags.NONE,
                None,
            )
        else:
            gio_file.set_attribute(
                "metadata::custom-icon",
                Gio.FileAttributeType.INVALID,
                None,
                Gio.FileQueryInfoFlags.NONE,
                None,
            )
        return True
    except GLib.Error as error:
        LOGGER.warning("Could not update icon metadata for %s: %s", path, error)
        return False


class FolderThumbnailExtension(
    GObject.GObject,
    Nemo.InfoProvider,
    Nemo.NameAndDescProvider,
):
    """Provide generated folder covers for directories Nemo currently displays."""

    def __init__(self) -> None:
        """Load settings and initialize a bounded asynchronous process queue."""

        super().__init__()
        try:
            self._config = load_config()
        except (OSError, ValueError) as error:
            LOGGER.warning("Using default configuration: %s", error)
            from .core import Config

            self._config = Config()
        self._policy = NemoViewPolicy(self._config.minimum_zoom_level)
        self._pending: set[Path] = set()
        self._queue: deque[tuple[Path, str]] = deque()
        self._running: dict[Path, tuple[Gio.Subprocess, int]] = {}
        self._last_checked: dict[Path, float] = {}

    def get_name_and_desc(self):
        """Expose a human-readable entry in Nemo Preferences > Plugins."""

        return [f"nemo-folder-thumbnails:::{PLUGIN_DESCRIPTION}"]

    def update_file_info(self, file_info: Any) -> None:
        """React to a directory becoming visible in the current Nemo listing."""

        if not file_info.is_directory() or file_info.is_gone():
            return
        location = file_info.get_location()
        path_string = location.get_path() if location else None
        if not path_string:
            return

        folder = Path(path_string)
        parent = folder.parent
        state = self._policy.state_for(parent)
        current_icon = _get_custom_icon(folder)

        if not state.active:
            LOGGER.debug("inactive view for %s: %s", folder, state)
            if owns_icon(current_icon, self._config.cache_dir):
                if _set_custom_icon(folder, None):
                    self._refresh_file_info(file_info.get_uri())
            return

        # A user-selected custom icon always wins over this extension.
        if current_icon and not owns_icon(current_icon, self._config.cache_dir):
            LOGGER.debug("preserving manual icon for %s", folder)
            return

        now = time.monotonic()
        if now - self._last_checked.get(folder, 0.0) < 2.0:
            return
        if folder in self._pending:
            return
        self._pending.add(folder)
        self._last_checked[folder] = now
        LOGGER.debug("queued %s", folder)

        self._queue.append((folder, file_info.get_uri()))
        self._start_workers()

    def _start_workers(self) -> None:
        """Fill available worker slots without blocking Nemo's GTK main loop."""

        while self._queue and len(self._running) < self._config.workers:
            folder, uri = self._queue.popleft()
            if not self._policy.state_for(folder.parent).active:
                self._pending.discard(folder)
                continue
            try:
                process = self._spawn_worker(folder)
            except GLib.Error as error:
                LOGGER.warning("Could not start thumbnail worker for %s: %s", folder, error)
                self._pending.discard(folder)
                continue

            timeout_source = GLib.timeout_add_seconds(
                120, self._worker_timeout, folder, process
            )
            self._running[folder] = (process, timeout_source)
            process.communicate_utf8_async(
                None,
                None,
                self._worker_finished,
                (folder, uri),
            )

    @staticmethod
    def _spawn_worker(folder: Path) -> Gio.Subprocess:
        """Launch the pure-Python renderer with the installed package on PYTHONPATH."""

        package_root = Path(__file__).resolve().parent.parent
        existing_python_path = os.environ.get("PYTHONPATH")
        python_path = (
            f"{package_root}{os.pathsep}{existing_python_path}"
            if existing_python_path
            else str(package_root)
        )
        launcher = Gio.SubprocessLauncher.new(
            Gio.SubprocessFlags.STDOUT_PIPE | Gio.SubprocessFlags.STDERR_PIPE
        )
        launcher.setenv("PYTHONPATH", python_path, True)
        return launcher.spawnv(
            [
                "/usr/bin/python3",
                "-m",
                "nemo_folder_thumbnails.worker",
                str(folder),
            ]
        )

    @staticmethod
    def _parse_worker_output(stdout: str) -> ThumbnailOutcome:
        """Validate the worker's small JSON protocol before touching metadata."""

        try:
            payload = json.loads(stdout)
            icon_value = payload.get("icon_path")
            return ThumbnailOutcome(
                icon_path=Path(icon_value) if icon_value else None,
                rendered=bool(payload["rendered"]),
                source_count=int(payload["source_count"]),
                reason=str(payload["reason"]),
            )
        except (KeyError, TypeError, ValueError, json.JSONDecodeError) as error:
            raise RuntimeError(
                f"thumbnail worker returned invalid data: {stdout!r}"
            ) from error

    def _worker_finished(
        self,
        process: Gio.Subprocess,
        async_result: Gio.AsyncResult,
        context: tuple[Path, str],
    ) -> None:
        """Handle worker completion on GLib's main loop and start the next job."""

        folder, uri = context
        running = self._running.pop(folder, None)
        if running and running[1]:
            GLib.source_remove(running[1])
        try:
            _communicated, stdout, stderr = process.communicate_utf8_finish(async_result)
            if not process.get_successful():
                details = (stderr or "").strip() or (stdout or "").strip()
                raise RuntimeError(
                    f"thumbnail worker exited with {process.get_exit_status()}: {details}"
                )
            outcome = self._parse_worker_output(stdout or "")
            LOGGER.debug("worker completed %s: %s", folder, outcome)
            self._apply_outcome(folder, uri, outcome)
        except Exception as error:
            LOGGER.exception("Thumbnail generation failed for %s: %s", folder, error)
            self._pending.discard(folder)
        finally:
            self._start_workers()

    def _worker_timeout(self, folder: Path, process: Gio.Subprocess) -> bool:
        """Stop a codec or network read that has occupied a slot for two minutes."""

        if folder in self._running:
            LOGGER.warning("Thumbnail worker timed out for %s", folder)
            self._running[folder] = (process, 0)
            process.force_exit()
        return GLib.SOURCE_REMOVE

    def _apply_outcome(
        self, folder: Path, uri: str, outcome: ThumbnailOutcome
    ) -> bool:
        """Safely apply a worker result if the folder still qualifies for a cover."""

        self._pending.discard(folder)
        self._last_checked[folder] = time.monotonic()

        current_icon = _get_custom_icon(folder)
        current_is_ours = owns_icon(current_icon, self._config.cache_dir)
        if current_icon and not current_is_ours:
            LOGGER.debug("manual icon appeared while processing %s", folder)
            return GLib.SOURCE_REMOVE

        # Re-check after background work in case the user changed view meanwhile.
        if not self._policy.state_for(folder.parent).active:
            LOGGER.debug("view became inactive before applying %s", folder)
            if current_is_ours and _set_custom_icon(folder, None):
                self._refresh_file_info(uri)
            return GLib.SOURCE_REMOVE

        desired_uri = outcome.icon_path.resolve().as_uri() if outcome.icon_path else None
        if desired_uri == current_icon:
            LOGGER.debug("icon already current for %s", folder)
            return GLib.SOURCE_REMOVE
        if desired_uri or current_is_ours:
            if _set_custom_icon(folder, desired_uri):
                LOGGER.debug("applied %s to %s", desired_uri, folder)
                self._refresh_file_info(uri)
        return GLib.SOURCE_REMOVE

    @staticmethod
    def _refresh_file_info(uri: str) -> None:
        """Ask Nemo to repaint an icon after its GIO metadata changes."""

        try:
            current = Nemo.FileInfo.lookup_for_uri(uri)
            if current:
                current.invalidate_extension_info()
        except Exception:
            LOGGER.debug("Nemo no longer has file info for %s", uri)
