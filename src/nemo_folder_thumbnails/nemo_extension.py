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
import weakref
from collections import deque
from pathlib import Path
from typing import Any

import gi

gi.require_version("Nemo", "3.0")
gi.require_version("Gtk", "3.0")
from gi.repository import Gio, GLib, GObject, Gtk, Nemo  # noqa: E402

from .core import Config, ThumbnailOutcome, load_config, owns_icon, save_config_options
from .view_policy import NemoViewPolicy


LOGGER = logging.getLogger("nemo-folder-thumbnails")
PLUGIN_DESCRIPTION = "Show media previews on folders in Nemo's large icon view"

# Nemo can instantiate the interfaces implemented by this class separately.
# Keep location ownership and reload suppression shared so the InfoProvider can
# find windows registered by LocationWidgetProvider, including across a reload.
_LOCATION_WINDOWS: dict[str, dict[int, weakref.ReferenceType[Any]]] = {}
_RELOAD_SUPPRESS_UNTIL: dict[Path, float] = {}
_LAST_CHECKED: dict[Path, float] = {}
_SHARED_CONFIG: Config | None = None
_SHARED_CONFIG_REVISION = 0

if os.environ.get("NEMO_FOLDER_THUMBNAILS_DEBUG"):
    debug_handler = logging.StreamHandler()
    debug_handler.setFormatter(logging.Formatter("folder-thumbnails: %(message)s"))
    LOGGER.addHandler(debug_handler)
    LOGGER.setLevel(logging.DEBUG)


def _get_custom_icon(gio_file: Gio.File) -> str | None:
    """Read Nemo's custom-icon metadata without treating missing metadata as error."""

    try:
        info = gio_file.query_info(
            "metadata::custom-icon", Gio.FileQueryInfoFlags.NONE, None
        )
        return info.get_attribute_string("metadata::custom-icon")
    except GLib.Error:
        return None


def _set_custom_icon(gio_file: Gio.File, icon_uri: str | None) -> bool:
    """Set or unset GIO custom-icon metadata for one folder."""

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
        LOGGER.warning(
            "Could not update icon metadata for %s: %s", gio_file.get_uri(), error
        )
        return False


class FolderThumbnailExtension(
    GObject.GObject,
    Nemo.InfoProvider,
    Nemo.LocationWidgetProvider,
    Nemo.MenuProvider,
    Nemo.NameAndDescProvider,
):
    """Provide generated folder covers for directories Nemo currently displays."""

    def __init__(self) -> None:
        """Load settings and initialize a bounded asynchronous process queue."""

        super().__init__()
        global _SHARED_CONFIG, _SHARED_CONFIG_REVISION
        try:
            loaded_config = load_config()
        except (OSError, ValueError) as error:
            LOGGER.warning("Using default configuration: %s", error)
            loaded_config = Config()
        if _SHARED_CONFIG is None:
            _SHARED_CONFIG = loaded_config
        elif _SHARED_CONFIG != loaded_config:
            _SHARED_CONFIG = loaded_config
            _SHARED_CONFIG_REVISION += 1
        self._config = _SHARED_CONFIG
        self._config_revision = _SHARED_CONFIG_REVISION
        self._policy = NemoViewPolicy(self._config.minimum_zoom_level)
        self._pending: set[Path] = set()
        self._queue: deque[tuple[Path, str, int]] = deque()
        self._running: dict[Path, tuple[Gio.Subprocess, int]] = {}
        self._last_checked = _LAST_CHECKED
        self._batch_folders: set[Path] = set()
        self._dirty_parents: set[Path] = set()
        self._suppress_until = _RELOAD_SUPPRESS_UNTIL
        self._drain_source: int | None = None
        self._location_windows = _LOCATION_WINDOWS

    def get_name_and_desc(self):
        """Expose a human-readable entry in Nemo Preferences > Plugins."""

        return [f"nemo-folder-thumbnails:::{PLUGIN_DESCRIPTION}"]

    def get_background_items(self, window: Any, _current_folder: Any):
        """Add persistent thumbnail options to Nemo's background menu."""

        return (self._options_menu(window),)

    def get_file_items(self, window: Any, files: list[Any]):
        """Make the same options available when one folder is selected."""

        if len(files) != 1 or not files[0].is_directory():
            return None
        return (self._options_menu(window),)

    def _options_menu(self, window: Any) -> Nemo.MenuItem:
        """Build a submenu whose labels make each global toggle state explicit."""

        self._sync_shared_config()
        submenu = Nemo.Menu()
        options = (
            (
                "allow_remote_folders",
                "Generate on remote folders",
                "Allow thumbnail scans over SFTP and other remote mounts",
            ),
            (
                "use_child_folder_media",
                "Use child media for empty folders",
                "Use media from child folders only when a parent has none",
            ),
        )
        for option, label, tip in options:
            enabled = getattr(self._config, option)
            item = Nemo.MenuItem(
                name=f"NemoFolderThumbnails::{option}",
                label=f"{label}: {'On' if enabled else 'Off'}",
                tip=tip,
                icon="object-select-symbolic" if enabled else "",
            )
            item.connect("activate", self._toggle_option, option, window)
            submenu.append_item(item)

        top_item = Nemo.MenuItem(
            name="NemoFolderThumbnails::options",
            label="Folder Thumbnail Options",
            tip="Configure automatic folder-cover thumbnails",
            icon="folder-pictures-symbolic",
        )
        top_item.set_submenu(submenu)
        return top_item

    def _toggle_option(
        self, _item: Nemo.MenuItem, option: str, window: Any
    ) -> None:
        """Persist one option and immediately re-evaluate the visible listing."""

        global _SHARED_CONFIG, _SHARED_CONFIG_REVISION
        self._sync_shared_config()
        try:
            updated_config = save_config_options(
                {option: not getattr(self._config, option)}
            )
        except (OSError, ValueError) as error:
            LOGGER.warning("Could not save thumbnail option %s: %s", option, error)
            self._show_settings_error(window, error)
            return

        _SHARED_CONFIG = updated_config
        _SHARED_CONFIG_REVISION += 1
        self._sync_shared_config()
        self._last_checked.clear()
        self._suppress_until.clear()
        self.emit_items_updated_signal()
        try:
            window.emit("reload")
        except (AttributeError, TypeError, RuntimeError) as error:
            LOGGER.warning("Could not refresh Nemo after changing options: %s", error)

    @staticmethod
    def _show_settings_error(window: Any, error: Exception) -> None:
        """Show persistence errors because a failed menu toggle is otherwise silent."""

        dialog = Gtk.MessageDialog(
            transient_for=window if isinstance(window, Gtk.Window) else None,
            flags=Gtk.DialogFlags.DESTROY_WITH_PARENT,
            message_type=Gtk.MessageType.ERROR,
            buttons=Gtk.ButtonsType.CLOSE,
            text="Could not save folder thumbnail options",
        )
        dialog.format_secondary_text(str(error))
        dialog.connect("response", lambda current, _response: current.destroy())
        dialog.show()

    def _sync_shared_config(self) -> None:
        """Adopt menu changes even if Nemo created separate provider objects."""

        if (
            _SHARED_CONFIG is None
            or self._config_revision == _SHARED_CONFIG_REVISION
        ):
            return
        old_minimum_zoom = self._config.minimum_zoom_level
        self._config = _SHARED_CONFIG
        self._config_revision = _SHARED_CONFIG_REVISION
        if self._config.minimum_zoom_level != old_minimum_zoom:
            self._policy = NemoViewPolicy(self._config.minimum_zoom_level)

        # Queued jobs have not started and can be replaced immediately. Running
        # jobs carry their config revision and are ignored when they complete.
        for folder, _uri, _revision in self._queue:
            self._pending.discard(folder)
            self._batch_folders.discard(folder)
        self._queue.clear()

    def get_widget(self, uri: str, window: Any):
        """Remember which Nemo window owns a location without showing UI.

        LocationWidgetProvider is the public extension API that supplies the
        window instance.  The hidden box is only a lifecycle token: destroying
        it unregisters the window/location association automatically.
        """

        location_uri = Gio.File.new_for_uri(uri).get_uri()
        location_path = Gio.File.new_for_uri(location_uri).get_path()
        if location_path:
            viewed_folder = Path(location_path)
            # A real navigation starts a fresh check, even if it happens during
            # the short guard used for our own automatic reload.  Nemo does not
            # recreate location widgets when a window merely emits "reload".
            self._suppress_until.pop(viewed_folder, None)
            for checked_folder in tuple(self._last_checked):
                if checked_folder.parent == viewed_folder:
                    self._last_checked.pop(checked_folder, None)
        widget = Gtk.Box.new(Gtk.Orientation.HORIZONTAL, 0)
        widget.set_no_show_all(True)
        token = id(widget)
        self._location_windows.setdefault(location_uri, {})[token] = weakref.ref(
            window
        )
        widget.connect(
            "destroy", self._location_widget_destroyed, location_uri, token
        )
        LOGGER.debug("registered Nemo view for %s", location_uri)
        return widget

    def _location_widget_destroyed(
        self, _widget: Gtk.Widget, location_uri: str, token: int
    ) -> None:
        """Drop a window association when Nemo closes or navigates its slot."""

        windows = self._location_windows.get(location_uri)
        if not windows:
            return
        windows.pop(token, None)
        if not windows:
            self._location_windows.pop(location_uri, None)

    def update_file_info(self, file_info: Any) -> None:
        """React to a directory becoming visible in the current Nemo listing."""

        if not file_info.is_directory() or file_info.is_gone():
            return
        self._sync_shared_config()
        location = file_info.get_location()
        if not location:
            return
        current_icon = _get_custom_icon(location)
        if not location.is_native() and not self._config.allow_remote_folders:
            LOGGER.debug("remote thumbnails disabled for %s", location.get_uri())
            if owns_icon(current_icon, self._config.cache_dir):
                if _set_custom_icon(location, None):
                    self._refresh_file_info(file_info.get_uri())
            return
        path_string = location.get_path() if location else None
        if not path_string:
            return

        folder = Path(path_string)
        parent = folder.parent
        state = self._policy.state_for(parent)

        if not state.active:
            LOGGER.debug("inactive view for %s: %s", folder, state)
            if owns_icon(current_icon, self._config.cache_dir):
                if _set_custom_icon(location, None):
                    self._refresh_file_info(file_info.get_uri())
            return

        # A user-selected custom icon always wins over this extension.
        if current_icon and not owns_icon(current_icon, self._config.cache_dir):
            LOGGER.debug("preserving manual icon for %s", folder)
            return

        now = time.monotonic()
        if now < self._suppress_until.get(parent, 0.0):
            return
        self._suppress_until.pop(parent, None)
        if now - self._last_checked.get(folder, 0.0) < 2.0:
            return
        if folder in self._pending:
            return
        self._pending.add(folder)
        self._batch_folders.add(folder)
        self._last_checked[folder] = now
        LOGGER.debug("queued %s", folder)

        if self._drain_source:
            GLib.source_remove(self._drain_source)
            self._drain_source = None
        self._queue.append((folder, file_info.get_uri(), self._config_revision))
        self._start_workers()

    def _start_workers(self) -> None:
        """Fill available worker slots without blocking Nemo's GTK main loop."""

        while self._queue and len(self._running) < self._config.workers:
            folder, uri, config_revision = self._queue.popleft()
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
                (folder, uri, config_revision),
            )
        self._schedule_drained_refresh()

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
        context: tuple[Path, str, int],
    ) -> None:
        """Handle worker completion on GLib's main loop and start the next job."""

        folder, uri, config_revision = context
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
            if config_revision != _SHARED_CONFIG_REVISION:
                LOGGER.debug("discarding stale worker result for %s", folder)
                self._pending.discard(folder)
                self._batch_folders.discard(folder)
                self._last_checked.pop(folder, None)
                self._refresh_file_info(uri)
                return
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

        target = Gio.File.new_for_uri(uri)
        current_icon = _get_custom_icon(target)
        current_is_ours = owns_icon(current_icon, self._config.cache_dir)
        if current_icon and not current_is_ours:
            LOGGER.debug("manual icon appeared while processing %s", folder)
            return GLib.SOURCE_REMOVE

        # Re-check after background work in case the user changed view meanwhile.
        if not self._policy.state_for(folder.parent).active:
            LOGGER.debug("view became inactive before applying %s", folder)
            if current_is_ours and _set_custom_icon(target, None):
                self._dirty_parents.add(folder.parent)
            return GLib.SOURCE_REMOVE

        desired_uri = outcome.icon_path.resolve().as_uri() if outcome.icon_path else None
        if desired_uri == current_icon:
            if outcome.rendered:
                # Cache files keep a stable URI, even when a changed source
                # causes their PNG contents to be atomically replaced.  Nemo
                # therefore needs one view reload to discard its image cache.
                LOGGER.debug("thumbnail content changed for %s", folder)
                self._dirty_parents.add(folder.parent)
            else:
                LOGGER.debug("icon already current for %s", folder)
            return GLib.SOURCE_REMOVE
        if desired_uri or current_is_ours:
            if _set_custom_icon(target, desired_uri):
                LOGGER.debug("applied %s to %s", desired_uri, folder)
                self._dirty_parents.add(folder.parent)
        return GLib.SOURCE_REMOVE

    def _schedule_drained_refresh(self) -> None:
        """Debounce queue completion so Nemo can finish enumerating the view."""

        if self._queue or self._running or self._drain_source:
            return
        self._drain_source = GLib.timeout_add(350, self._finish_drained_batch)

    def _finish_drained_batch(self) -> bool:
        """Reload each changed containing folder once after all workers finish."""

        self._drain_source = None
        if self._queue or self._running:
            self._schedule_drained_refresh()
            return GLib.SOURCE_REMOVE

        now = time.monotonic()
        for folder in self._batch_folders:
            self._last_checked[folder] = now
        self._batch_folders.clear()

        dirty_parents = set(self._dirty_parents)
        self._dirty_parents.clear()
        for parent in dirty_parents:
            # A forced reload calls update_file_info again.  Suppression keeps
            # that repaint from starting an identical cache-hit batch.
            self._suppress_until[parent] = now + 10.0
        self._force_folder_refresh(dirty_parents)
        return GLib.SOURCE_REMOVE

    def _force_folder_refresh(self, parents: set[Path]) -> None:
        """Emit NemoWindow's public reload action once per affected window."""

        if not parents:
            return

        windows: dict[int, Any] = {}
        for parent in parents:
            uri = Gio.File.new_for_path(str(parent)).get_uri()
            for token, window_reference in list(
                self._location_windows.get(uri, {}).items()
            ):
                window = window_reference()
                if window is None:
                    self._location_windows[uri].pop(token, None)
                else:
                    windows[id(window)] = window

        # The location provider normally supplies the exact window.  Falling
        # back to active Nemo toplevels also handles extensions loaded while a
        # location was already open.
        if not windows:
            for window in Gtk.Window.list_toplevels():
                if window.__gtype__.name == "NemoWindow" and window.is_active():
                    windows[id(window)] = window

        for window in windows.values():
            try:
                LOGGER.debug("forcing Nemo refresh after queue drain")
                window.emit("reload")
            except (TypeError, RuntimeError) as error:
                LOGGER.warning("Could not refresh Nemo window: %s", error)

    @staticmethod
    def _refresh_file_info(uri: str) -> None:
        """Ask Nemo to repaint an icon after its GIO metadata changes."""

        try:
            current = Nemo.FileInfo.lookup_for_uri(uri)
            if current:
                current.invalidate_extension_info()
        except Exception:
            LOGGER.debug("Nemo no longer has file info for %s", uri)
