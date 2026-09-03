"""Automatic media-cover thumbnails for folders displayed by Nemo."""

from .core import Config, ThumbnailOutcome, ensure_folder_thumbnail, load_config

__all__ = [
    "Config",
    "ThumbnailOutcome",
    "ensure_folder_thumbnail",
    "load_config",
]

__version__ = "1.4.0"
