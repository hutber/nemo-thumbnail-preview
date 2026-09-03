"""Pure thumbnail discovery, rendering, and cache management.

This module intentionally has no Nemo or GTK imports.  It is executed by the
standalone worker process, can be exercised by the CLI, and is straightforward
to unit test without running a file manager.
"""

from __future__ import annotations

import hashlib
import io
import json
import math
import os
import re
import shutil
import subprocess
import tempfile
from collections import deque
from dataclasses import dataclass, fields, replace
from pathlib import Path
from typing import Any, Iterable
from urllib.parse import unquote, urlparse


CACHE_FORMAT_VERSION = 4

DEFAULT_IMAGE_EXTENSIONS = (
    ".avif",
    ".bmp",
    ".gif",
    ".heic",
    ".heif",
    ".jpe",
    ".jpeg",
    ".jfif",
    ".jpg",
    ".jxl",
    ".png",
    ".tif",
    ".tiff",
    ".webp",
)

DEFAULT_VIDEO_EXTENSIONS = (
    ".3g2",
    ".3gp",
    ".avi",
    ".flv",
    ".m2ts",
    ".m4v",
    ".mkv",
    ".mov",
    ".mp4",
    ".mpeg",
    ".mpg",
    ".mts",
    ".ogv",
    ".ts",
    ".webm",
    ".wmv",
)

DEFAULT_PDF_EXTENSIONS = (".pdf",)

# GoPro and several other cameras place a small JPEG beside each video using
# the same filename stem and a .THM extension.
VIDEO_THUMBNAIL_EXTENSIONS = frozenset({".thm"})

DEFAULT_COVER_NAMES = (
    "cover",
    "folder",
    "front",
    "poster",
    "preview",
    "thumbnail",
)


@dataclass(frozen=True)
class Config:
    """Validated runtime settings shared by the extension, CLI, and worker."""

    icon_size: int = 512
    max_images: int = 4
    max_scan_entries: int = 5000
    recursive_depth: int = 1
    allow_remote_folders: bool = False
    use_child_folder_media: bool = True
    minimum_zoom_level: int = 4
    workers: int = 2
    video_seek_seconds: float = 5.0
    video_timeout_seconds: int = 30
    pdf_timeout_seconds: int = 30
    extensions: tuple[str, ...] = DEFAULT_IMAGE_EXTENSIONS
    video_extensions: tuple[str, ...] = DEFAULT_VIDEO_EXTENSIONS
    pdf_extensions: tuple[str, ...] = DEFAULT_PDF_EXTENSIONS
    cover_names: tuple[str, ...] = DEFAULT_COVER_NAMES
    cache_dir: Path = Path(
        os.environ.get("XDG_CACHE_HOME", str(Path.home() / ".cache"))
    ) / "nemo-folder-thumbnails"

    @classmethod
    def from_mapping(cls, values: dict[str, Any]) -> "Config":
        """Build a configuration while ignoring unknown forward-compatible keys."""

        allowed = {field.name for field in fields(cls)}
        clean = {key: value for key, value in values.items() if key in allowed}

        for key in (
            "icon_size",
            "max_images",
            "max_scan_entries",
            "workers",
            "video_timeout_seconds",
            "pdf_timeout_seconds",
        ):
            if key in clean:
                clean[key] = max(1, int(clean[key]))

        if "minimum_zoom_level" in clean:
            clean["minimum_zoom_level"] = min(6, max(0, int(clean["minimum_zoom_level"])))
        if "recursive_depth" in clean:
            clean["recursive_depth"] = min(5, max(0, int(clean["recursive_depth"])))
        for key in ("allow_remote_folders", "use_child_folder_media"):
            if key in clean and not isinstance(clean[key], bool):
                raise ValueError(f"{key} must be true or false")
        if "video_seek_seconds" in clean:
            clean["video_seek_seconds"] = max(0.0, float(clean["video_seek_seconds"]))
        for key in ("extensions", "video_extensions", "pdf_extensions"):
            if key in clean:
                clean[key] = tuple(
                    value.lower()
                    if str(value).startswith(".")
                    else f".{str(value).lower()}"
                    for value in clean[key]
                )
        if "cover_names" in clean:
            clean["cover_names"] = tuple(str(value).casefold() for value in clean["cover_names"])
        if "cache_dir" in clean:
            clean["cache_dir"] = Path(clean["cache_dir"]).expanduser()

        return cls(**clean)


@dataclass(frozen=True)
class MediaCandidate:
    """A possible image, video, or PDF and its cache-invalidation metadata."""

    path: Path
    size: int
    mtime_ns: int
    media_type: str = "image"
    named_cover: bool = False
    preview_path: Path | None = None
    preview_size: int | None = None
    preview_mtime_ns: int | None = None

    def fingerprint(self, folder: Path) -> dict[str, Any]:
        """Return a stable, JSON-serializable identity relative to *folder*."""

        try:
            name = str(self.path.relative_to(folder))
        except ValueError:
            name = str(self.path)
        value = {
            "name": name,
            "size": self.size,
            "mtime_ns": self.mtime_ns,
            "media_type": self.media_type,
            "named_cover": self.named_cover,
        }
        if self.preview_path:
            try:
                preview_name = str(self.preview_path.relative_to(folder))
            except ValueError:
                preview_name = str(self.preview_path)
            value["preview"] = {
                "name": preview_name,
                "size": self.preview_size,
                "mtime_ns": self.preview_mtime_ns,
            }
        return value


@dataclass(frozen=True)
class ThumbnailOutcome:
    """Result returned to the Nemo process after a worker checks one folder."""

    icon_path: Path | None
    rendered: bool
    source_count: int
    reason: str


def default_config_path() -> Path:
    """Return the XDG-compliant user configuration path."""

    config_home = Path(
        os.environ.get("XDG_CONFIG_HOME", str(Path.home() / ".config"))
    )
    return config_home / "nemo-folder-thumbnails" / "config.json"


def load_config(path: Path | None = None) -> Config:
    """Load JSON configuration, falling back to defaults when no file exists."""

    configured_path = os.environ.get("NEMO_FOLDER_THUMBNAILS_CONFIG")
    config_path = Path(configured_path).expanduser() if configured_path else (path or default_config_path())
    if not config_path.exists():
        return Config()
    with config_path.open("r", encoding="utf-8") as handle:
        values = json.load(handle)
    if not isinstance(values, dict):
        raise ValueError(f"Configuration must be a JSON object: {config_path}")
    return Config.from_mapping(values)


def save_config_options(
    options: dict[str, bool], path: Path | None = None
) -> Config:
    """Persist user-facing boolean options without replacing other settings."""

    supported = {"allow_remote_folders", "use_child_folder_media"}
    unknown = set(options) - supported
    if unknown:
        raise ValueError(f"Unsupported option(s): {', '.join(sorted(unknown))}")
    if any(not isinstance(value, bool) for value in options.values()):
        raise ValueError("Configuration options must be true or false")

    configured_path = os.environ.get("NEMO_FOLDER_THUMBNAILS_CONFIG")
    config_path = (
        Path(configured_path).expanduser()
        if configured_path
        else (path or default_config_path())
    )
    values: dict[str, Any] = {}
    if config_path.exists():
        with config_path.open("r", encoding="utf-8") as handle:
            loaded = json.load(handle)
        if not isinstance(loaded, dict):
            raise ValueError(f"Configuration must be a JSON object: {config_path}")
        values.update(loaded)
    values.update(options)

    # Validate the merged file before replacing the user's configuration.
    config = Config.from_mapping(values)
    _atomic_write_json(config_path, values)
    return config


def cache_key(folder: Path) -> str:
    """Create a filesystem-safe cache key without exposing the source path."""

    normalized = os.path.normcase(os.path.abspath(os.fspath(folder)))
    return hashlib.sha256(os.fsencode(normalized)).hexdigest()


def cache_paths(folder: Path, config: Config) -> tuple[Path, Path]:
    """Return the PNG and JSON sidecar locations for a folder."""

    stem = f"folder-{cache_key(folder)}"
    return config.cache_dir / f"{stem}.png", config.cache_dir / f"{stem}.json"


def owns_icon(icon_uri: str | None, cache_dir: Path) -> bool:
    """Check whether an icon belongs to this plugin's cache.

    This guard is important: metadata cleanup must never remove a custom icon
    that the user selected through Nemo's Properties dialog.
    """

    if not icon_uri:
        return False
    parsed = urlparse(icon_uri)
    if parsed.scheme not in ("", "file"):
        return False
    icon_path = Path(unquote(parsed.path if parsed.scheme else icon_uri)).expanduser()
    try:
        icon_path.resolve(strict=False).relative_to(cache_dir.resolve(strict=False))
    except ValueError:
        return False
    return icon_path.name.startswith("folder-") and icon_path.suffix == ".png"


def _natural_key(value: str) -> tuple[Any, ...]:
    return tuple(
        int(part) if part.isdigit() else part.casefold()
        for part in re.split(r"(\d+)", value)
    )


def _capture_date_key(path: Path) -> tuple[int, tuple[Any, ...]]:
    # Camera filenames commonly contain YYYYMMDD or YYYYMMDD_HHMMSS.
    match = re.search(r"(?<!\d)((?:19|20)\d{6})(?:[^\d]?(\d{6}))?(?!\d)", path.stem)
    stamp = int("".join(part for part in match.groups() if part)) if match else 0
    return stamp, _natural_key(path.name)


def _representative_candidates(
    entries: list[MediaCandidate], count: int
) -> list[MediaCandidate]:
    """Choose recent media plus fallbacks spread through the collection."""

    if len(entries) <= count:
        return entries

    # Prefer the most recent capture names. Add evenly spaced fallbacks so a
    # corrupt media file cannot prevent a useful cover from being generated.
    ordered = sorted(
        entries,
        key=lambda item: (_capture_date_key(item.path), item.mtime_ns),
        reverse=True,
    )
    primary_count = min(max(4, count // 2), len(ordered))
    chosen = ordered[:primary_count]
    remaining = ordered[primary_count:]
    slots = count - len(chosen)
    if slots > 0 and remaining:
        if slots == 1:
            indices = [len(remaining) // 2]
        else:
            indices = [
                round(index * (len(remaining) - 1) / (slots - 1))
                for index in range(slots)
            ]
        chosen.extend(remaining[index] for index in indices)
    return chosen[:count]


def discover_media(
    folder: Path, config: Config
) -> tuple[list[MediaCandidate], list[dict[str, Any]]]:
    """Find bounded-depth media candidates and directory cache fingerprints.

    Direct media always belongs to the folder itself.  When configured, child
    media is used only as a fallback for folders with no direct media.  The
    breadth-first queue, depth, and entry caps keep large trees bounded.
    """

    allowed_images = frozenset(extension.casefold() for extension in config.extensions)
    allowed_videos = frozenset(
        extension.casefold() for extension in config.video_extensions
    )
    allowed_pdfs = frozenset(
        extension.casefold() for extension in config.pdf_extensions
    )
    cover_order = {name.casefold(): index for index, name in enumerate(config.cover_names)}
    entries: list[MediaCandidate] = []
    video_thumbnails: dict[tuple[Path, str], tuple[Path, int, int]] = {}
    directory_states: list[dict[str, Any]] = []
    directories: deque[tuple[Path, int]] = deque([(folder, 0)])
    scanned_entries = 0
    media_depth: int | None = None

    while directories and scanned_entries < config.max_scan_entries:
        current, depth = directories.popleft()
        if media_depth is not None and depth > media_depth:
            continue
        try:
            directory_stat = current.stat()
            with os.scandir(current) as iterator:
                children = sorted(iterator, key=lambda child: _natural_key(child.name))
        except OSError:
            if depth == 0:
                raise
            continue

        try:
            relative_directory = str(current.relative_to(folder)) or "."
        except ValueError:
            relative_directory = str(current)
        directory_states.append(
            {"name": relative_directory, "mtime_ns": directory_stat.st_mtime_ns}
        )

        child_directories: list[Path] = []
        entries_before_directory = len(entries)
        for entry in children:
            if scanned_entries >= config.max_scan_entries:
                break
            scanned_entries += 1
            if entry.name.startswith("."):
                continue
            try:
                if entry.is_dir(follow_symlinks=False):
                    if depth < config.recursive_depth:
                        child_directories.append(Path(entry.path))
                    continue
                if not entry.is_file(follow_symlinks=False):
                    continue
                path = Path(entry.path)
                suffix = path.suffix.casefold()
                if suffix not in (
                    allowed_images
                    | allowed_videos
                    | allowed_pdfs
                    | VIDEO_THUMBNAIL_EXTENSIONS
                ):
                    continue
                stat_result = entry.stat(follow_symlinks=False)
            except OSError:
                continue

            if suffix in VIDEO_THUMBNAIL_EXTENSIONS:
                video_thumbnails[(path.parent, path.stem.casefold())] = (
                    path,
                    stat_result.st_size,
                    stat_result.st_mtime_ns,
                )
                continue
            if suffix in allowed_videos:
                media_type = "video"
            elif suffix in allowed_pdfs:
                media_type = "pdf"
            else:
                media_type = "image"
            entries.append(
                MediaCandidate(
                    path=path,
                    size=stat_result.st_size,
                    mtime_ns=stat_result.st_mtime_ns,
                    media_type=media_type,
                    named_cover=path.stem.casefold() in cover_order,
                )
            )

        # Child folders are a fallback, not additional montage sources.  Once
        # any supported media exists at a level, do not descend beneath it.
        found_media_here = len(entries) > entries_before_directory
        if found_media_here and media_depth is None:
            media_depth = depth
        if (
            config.use_child_folder_media
            and not found_media_here
            and media_depth is None
            and depth < config.recursive_depth
        ):
            directories.extend((child, depth + 1) for child in child_directories)

    # Attach camera-generated preview files to their videos without adding a
    # duplicate montage tile for the .THM file itself.
    entries = [
        replace(
            item,
            preview_path=video_thumbnails[(item.path.parent, item.path.stem.casefold())][0],
            preview_size=video_thumbnails[(item.path.parent, item.path.stem.casefold())][1],
            preview_mtime_ns=video_thumbnails[
                (item.path.parent, item.path.stem.casefold())
            ][2],
        )
        if item.media_type == "video"
        and (item.path.parent, item.path.stem.casefold()) in video_thumbnails
        else item
        for item in entries
    ]

    named = sorted(
        (item for item in entries if item.named_cover),
        key=lambda item: (cover_order[item.path.stem.casefold()], _natural_key(item.path.name)),
    )
    ordinary = [item for item in entries if not item.named_cover]
    candidate_limit = max(config.max_images * 3, 12)
    fallbacks = _representative_candidates(ordinary, max(0, candidate_limit - len(named)))
    return (named + fallbacks)[:candidate_limit], directory_states


def _load_image(path: Path, maximum_edge: int):
    """Decode, orient, and downsample an image before it consumes much memory."""

    from PIL import Image, ImageOps

    with Image.open(path) as image:
        image.seek(0)
        # JPEG draft mode avoids decoding multi-megapixel camera photos at full
        # resolution when Nemo only needs a 512px icon.
        image.draft("RGB", (maximum_edge, maximum_edge))
        oriented = ImageOps.exif_transpose(image)
        oriented.thumbnail((maximum_edge, maximum_edge), Image.Resampling.LANCZOS)
        return oriented.convert("RGBA")


def _load_video_frame(path: Path, maximum_edge: int, config: Config):
    """Extract a scaled representative frame with ffmpeg.

    Input seeking happens before decoding, which is important for multi-gigabyte
    videos on network mounts.  A near-start fallback handles very short clips.
    """

    from PIL import Image

    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        raise OSError("ffmpeg is required to extract video frames")

    seek_points = [config.video_seek_seconds]
    if config.video_seek_seconds > 0.25:
        seek_points.append(0.25)
    last_error = "ffmpeg produced no frame"

    for seek_seconds in seek_points:
        command = [
            ffmpeg,
            "-nostdin",
            "-v",
            "error",
            "-ss",
            str(seek_seconds),
            "-i",
            str(path),
            "-map",
            "0:v:0",
            "-frames:v",
            "1",
            "-vf",
            (
                f"scale={maximum_edge}:{maximum_edge}:"
                "force_original_aspect_ratio=decrease"
            ),
            "-f",
            "image2pipe",
            "-vcodec",
            "png",
            "pipe:1",
        ]
        try:
            completed = subprocess.run(
                command,
                check=False,
                capture_output=True,
                timeout=config.video_timeout_seconds,
            )
        except subprocess.TimeoutExpired as error:
            last_error = f"ffmpeg timed out after {config.video_timeout_seconds}s"
            continue

        if completed.returncode == 0 and completed.stdout:
            try:
                with Image.open(io.BytesIO(completed.stdout)) as frame:
                    return frame.convert("RGBA")
            except OSError as error:
                last_error = str(error)
                continue
        last_error = completed.stderr.decode("utf-8", errors="replace").strip()

    raise OSError(last_error or "ffmpeg could not extract a video frame")


def _load_pdf_page(path: Path, maximum_edge: int, config: Config):
    """Rasterize the first PDF page with Poppler in the isolated worker.

    ``pdftocairo`` writes the PNG to stdout, avoiding temporary page files.
    Limiting both the page range and output dimensions keeps large documents
    bounded, while the timeout protects worker slots from malformed PDFs or
    slow network reads.
    """

    from PIL import Image

    pdftocairo = shutil.which("pdftocairo")
    if not pdftocairo:
        raise OSError("pdftocairo is required to render PDF previews")

    command = [
        pdftocairo,
        "-q",
        "-png",
        "-singlefile",
        "-f",
        "1",
        "-l",
        "1",
        "-scale-to",
        str(maximum_edge),
        str(path),
        "-",
    ]
    try:
        completed = subprocess.run(
            command,
            check=False,
            capture_output=True,
            timeout=config.pdf_timeout_seconds,
        )
    except subprocess.TimeoutExpired as error:
        raise OSError(
            f"pdftocairo timed out after {config.pdf_timeout_seconds}s"
        ) from error

    if completed.returncode != 0 or not completed.stdout:
        details = completed.stderr.decode("utf-8", errors="replace").strip()
        raise OSError(details or "pdftocairo produced no first-page preview")

    try:
        with Image.open(io.BytesIO(completed.stdout)) as page:
            return page.convert("RGBA")
    except OSError as error:
        raise OSError("pdftocairo returned an invalid PNG") from error


def _load_media(candidate: MediaCandidate, maximum_edge: int, config: Config):
    """Load an image, video frame, camera sidecar, or first PDF page."""

    if candidate.preview_path:
        try:
            return _load_image(candidate.preview_path, maximum_edge)
        except (OSError, ValueError):
            # A corrupt sidecar should not prevent ffmpeg from trying the video.
            pass
    if candidate.media_type == "video":
        return _load_video_frame(candidate.path, maximum_edge, config)
    if candidate.media_type == "pdf":
        return _load_pdf_page(candidate.path, maximum_edge, config)
    return _load_image(candidate.path, maximum_edge)


def _fit_image(image, size: tuple[int, int]):
    """Crop an image to fill a montage cell without changing its aspect ratio."""

    from PIL import Image, ImageOps

    return ImageOps.fit(
        image,
        size,
        method=Image.Resampling.LANCZOS,
        centering=(0.5, 0.5),
    )


def _draw_video_badge(image, bounds: tuple[int, int, int, int]) -> None:
    """Overlay a translucent play badge inside one montage tile."""

    from PIL import Image, ImageDraw

    left, top, right, bottom = bounds
    tile_width = right - left
    tile_height = bottom - top
    diameter = max(22, min(tile_width, tile_height) // 4)
    margin = max(4, min(tile_width, tile_height) // 30)
    badge_right = right - margin
    badge_bottom = bottom - margin
    badge_left = badge_right - diameter
    badge_top = badge_bottom - diameter

    # Draw on a separate layer so the translucent black circle blends with the
    # frame instead of replacing its alpha channel.
    layer = Image.new("RGBA", image.size, (0, 0, 0, 0))
    draw = ImageDraw.Draw(layer)
    outline_width = max(2, diameter // 24)
    draw.ellipse(
        (badge_left, badge_top, badge_right, badge_bottom),
        fill=(0, 0, 0, 165),
        outline=(255, 255, 255, 235),
        width=outline_width,
    )

    center_x = (badge_left + badge_right) / 2
    center_y = (badge_top + badge_bottom) / 2
    triangle_half_height = diameter * 0.23
    triangle_left = center_x - diameter * 0.10
    triangle_right = center_x + diameter * 0.19
    draw.polygon(
        [
            (round(triangle_left), round(center_y - triangle_half_height)),
            (round(triangle_left), round(center_y + triangle_half_height)),
            (round(triangle_right), round(center_y)),
        ],
        fill=(255, 255, 255, 245),
    )
    image.alpha_composite(layer)


def _draw_pdf_badge(image, bounds: tuple[int, int, int, int]) -> None:
    """Overlay a compact red PDF label inside one montage tile."""

    from PIL import Image, ImageDraw, ImageFont

    left, top, right, bottom = bounds
    tile_width = right - left
    tile_height = bottom - top
    margin = max(4, min(tile_width, tile_height) // 30)
    badge_height = max(20, min(tile_width, tile_height) // 7)
    badge_width = max(38, round(badge_height * 1.9))
    badge_right = right - margin
    badge_bottom = bottom - margin
    badge_left = badge_right - badge_width
    badge_top = badge_bottom - badge_height

    layer = Image.new("RGBA", image.size, (0, 0, 0, 0))
    draw = ImageDraw.Draw(layer)
    outline_width = max(1, badge_height // 14)
    draw.rounded_rectangle(
        (badge_left, badge_top, badge_right, badge_bottom),
        radius=max(3, badge_height // 5),
        fill=(194, 35, 45, 235),
        outline=(255, 255, 255, 245),
        width=outline_width,
    )

    # Pillow releases before 10.1 do not accept a size for the default font.
    try:
        font = ImageFont.load_default(size=max(10, round(badge_height * 0.55)))
    except TypeError:
        font = ImageFont.load_default()
    label = "PDF"
    label_box = draw.textbbox((0, 0), label, font=font, stroke_width=1)
    label_width = label_box[2] - label_box[0]
    label_height = label_box[3] - label_box[1]
    label_x = badge_left + (badge_width - label_width) / 2
    label_y = badge_top + (badge_height - label_height) / 2 - label_box[1]
    draw.text(
        (round(label_x), round(label_y)),
        label,
        font=font,
        fill=(255, 255, 255, 255),
        stroke_width=1,
        stroke_fill=(120, 10, 18, 255),
    )
    image.alpha_composite(layer)


def _make_montage(media: list[tuple[Any, str]], width: int, height: int):
    """Arrange decoded media and mark video and PDF tiles by media type."""

    from PIL import Image, ImageDraw

    montage = Image.new("RGBA", (width, height), (26, 31, 40, 255))
    count = len(media)
    if count == 1:
        source, media_type = media[0]
        montage.alpha_composite(_fit_image(source, (width, height)))
        if media_type == "video":
            _draw_video_badge(montage, (0, 0, width, height))
        elif media_type == "pdf":
            _draw_pdf_badge(montage, (0, 0, width, height))
        return montage

    columns = 2
    rows = math.ceil(count / columns)
    gap = max(4, width // 100)
    cell_width = (width - gap) // columns
    cell_height = (height - gap * (rows - 1)) // rows
    draw = ImageDraw.Draw(montage)
    draw.rectangle((0, 0, width, height), fill=(28, 34, 45, 255))

    for index, (source, media_type) in enumerate(media):
        row, column = divmod(index, columns)
        left = column * (cell_width + gap)
        top = row * (cell_height + gap)
        right = width if column == columns - 1 else left + cell_width
        bottom = height if row == rows - 1 else top + cell_height
        montage.alpha_composite(
            _fit_image(source, (right - left, bottom - top)), (left, top)
        )
        if media_type == "video":
            _draw_video_badge(montage, (left, top, right, bottom))
        elif media_type == "pdf":
            _draw_pdf_badge(montage, (left, top, right, bottom))
    return montage


def render_folder_icon(
    candidates: Iterable[MediaCandidate], output_path: Path, config: Config
) -> list[Path]:
    """Render a transparent folder-shaped PNG and return sources actually used.

    A specially named cover is used on its own.  Otherwise corrupt/unsupported
    files are skipped until enough valid previews exist for the montage.
    """

    from PIL import Image, ImageDraw, ImageFilter

    candidate_list = list(candidates)
    loaded: list[tuple[MediaCandidate, Any]] = []

    named_candidates = [candidate for candidate in candidate_list if candidate.named_cover]
    for candidate in named_candidates:
        try:
            loaded = [
                (candidate, _load_media(candidate, config.icon_size * 2, config))
            ]
            break
        except (OSError, ValueError):
            continue

    if not loaded:
        for candidate in candidate_list:
            if candidate.named_cover:
                continue
            try:
                loaded.append(
                    (candidate, _load_media(candidate, config.icon_size * 2, config))
                )
            except (OSError, ValueError):
                continue
            if len(loaded) >= config.max_images:
                break

    if not loaded:
        return []

    size = config.icon_size
    scale = size / 512
    canvas = Image.new("RGBA", (size, size), (0, 0, 0, 0))

    def box(values: tuple[int, int, int, int]) -> tuple[int, int, int, int]:
        return tuple(round(value * scale) for value in values)  # type: ignore[return-value]

    # A soft shadow and blue folder back keep the result recognizable as a
    # directory, while the front panel is devoted to the media previews.
    silhouette = Image.new("L", (size, size), 0)
    shape = ImageDraw.Draw(silhouette)
    shape.rounded_rectangle(box((24, 76, 488, 474)), radius=round(48 * scale), fill=255)
    shape.rounded_rectangle(box((24, 42, 224, 202)), radius=round(44 * scale), fill=255)
    shape.polygon(
        [
            (round(164 * scale), round(42 * scale)),
            (round(212 * scale), round(42 * scale)),
            (round(260 * scale), round(100 * scale)),
            (round(164 * scale), round(156 * scale)),
        ],
        fill=255,
    )
    shadow = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    shadow.putalpha(silhouette.filter(ImageFilter.GaussianBlur(max(1, round(12 * scale)))))
    black = Image.new("RGBA", (size, size), (0, 0, 0, 90))
    black.putalpha(shadow.getchannel("A").point(lambda alpha: alpha * 90 // 255))
    canvas.alpha_composite(black, (0, round(8 * scale)))

    back = Image.new("RGBA", (size, size), (47, 126, 201, 255))
    back.putalpha(silhouette)
    canvas.alpha_composite(back)

    frame_rect = box((38, 142, 474, 466))
    frame_mask = Image.new("L", (size, size), 0)
    ImageDraw.Draw(frame_mask).rounded_rectangle(
        frame_rect, radius=round(38 * scale), fill=255
    )
    frame = Image.new("RGBA", (size, size), (107, 172, 224, 255))
    frame.putalpha(frame_mask)
    canvas.alpha_composite(frame)

    preview_rect = box((49, 155, 463, 451))
    preview_width = preview_rect[2] - preview_rect[0]
    preview_height = preview_rect[3] - preview_rect[1]
    montage = _make_montage(
        [
            (media_image, candidate.media_type)
            for candidate, media_image in loaded
        ],
        preview_width,
        preview_height,
    )
    preview_mask = Image.new("L", (preview_width, preview_height), 0)
    ImageDraw.Draw(preview_mask).rounded_rectangle(
        (0, 0, preview_width, preview_height), radius=round(28 * scale), fill=255
    )
    montage.putalpha(preview_mask)
    canvas.alpha_composite(montage, (preview_rect[0], preview_rect[1]))

    # A subtle bottom lip reads well even when Nemo scales the icon down.
    lip = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    ImageDraw.Draw(lip).rounded_rectangle(
        box((38, 426, 474, 466)),
        radius=round(20 * scale),
        fill=(66, 139, 203, 90),
    )
    canvas.alpha_composite(lip)

    output_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    canvas.save(output_path, format="PNG", optimize=True)
    return [candidate.path for candidate, _ in loaded]


def _read_state(path: Path) -> dict[str, Any] | None:
    """Read a cache sidecar; a malformed sidecar behaves like a cache miss."""

    try:
        with path.open("r", encoding="utf-8") as handle:
            value = json.load(handle)
        return value if isinstance(value, dict) else None
    except (OSError, ValueError, json.JSONDecodeError):
        return None


def _atomic_write_json(path: Path, value: dict[str, Any]) -> None:
    """Replace a sidecar atomically so interrupted workers cannot corrupt it."""

    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    descriptor, temporary_name = tempfile.mkstemp(
        prefix=f".{path.name}.", suffix=".tmp", dir=path.parent
    )
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            json.dump(value, handle, ensure_ascii=False, indent=2, sort_keys=True)
            handle.write("\n")
        os.replace(temporary_name, path)
    finally:
        try:
            os.unlink(temporary_name)
        except FileNotFoundError:
            pass


def _remove_cache_files(icon_path: Path, state_path: Path) -> None:
    """Remove only the known cache pair for one source folder."""

    for path in (icon_path, state_path):
        try:
            path.unlink()
        except FileNotFoundError:
            pass


def ensure_folder_thumbnail(folder: Path, config: Config) -> ThumbnailOutcome:
    """Return a fresh cached icon, rendering it only when its fingerprint changed."""

    folder = folder.expanduser().absolute()
    icon_path, state_path = cache_paths(folder, config)
    try:
        candidates, directory_states = discover_media(folder, config)
    except OSError as error:
        return ThumbnailOutcome(None, False, 0, f"unreadable: {error}")

    # Directory mtimes detect additions/removals; candidate size and mtimes
    # detect edits to the actual media used to build a cover.
    fingerprint = {
        "format": CACHE_FORMAT_VERSION,
        "folder": str(folder),
        "directories": directory_states,
        "icon_size": config.icon_size,
        "max_images": config.max_images,
        "recursive_depth": config.recursive_depth,
        "use_child_folder_media": config.use_child_folder_media,
        "candidates": [candidate.fingerprint(folder) for candidate in candidates],
    }

    if not candidates:
        _remove_cache_files(icon_path, state_path)
        return ThumbnailOutcome(None, False, 0, "no-images")

    previous_state = _read_state(state_path)
    if icon_path.is_file() and previous_state and previous_state.get("fingerprint") == fingerprint:
        return ThumbnailOutcome(
            icon_path,
            False,
            len(previous_state.get("rendered_sources", [])),
            "cache-hit",
        )

    config.cache_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    # Render beside the destination and atomically replace it.  Nemo therefore
    # never observes a partially written PNG, even on a slow mounted drive.
    descriptor, temporary_name = tempfile.mkstemp(
        prefix=f".{icon_path.name}.", suffix=".png", dir=config.cache_dir
    )
    os.close(descriptor)
    temporary_path = Path(temporary_name)
    try:
        rendered_sources = render_folder_icon(candidates, temporary_path, config)
        if not rendered_sources:
            _remove_cache_files(icon_path, state_path)
            return ThumbnailOutcome(None, False, 0, "no-decodable-images")
        os.replace(temporary_path, icon_path)
        _atomic_write_json(
            state_path,
            {
                "fingerprint": fingerprint,
                "rendered_sources": [str(path) for path in rendered_sources],
            },
        )
        return ThumbnailOutcome(icon_path, True, len(rendered_sources), "rendered")
    finally:
        try:
            temporary_path.unlink()
        except FileNotFoundError:
            pass
