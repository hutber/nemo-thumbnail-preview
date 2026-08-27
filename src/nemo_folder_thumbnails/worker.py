"""One-shot renderer process launched asynchronously by the Nemo extension.

Stdout is reserved for a single JSON response.  Keeping the protocol tiny lets
the GTK process validate results without importing Pillow or decoding images.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from .core import ensure_folder_thumbnail, load_config


def main() -> int:
    """Render/check one folder and serialize its :class:`ThumbnailOutcome`."""

    parser = argparse.ArgumentParser()
    parser.add_argument("folder")
    args = parser.parse_args()

    outcome = ensure_folder_thumbnail(Path(args.folder), load_config())
    print(
        json.dumps(
            {
                "icon_path": str(outcome.icon_path) if outcome.icon_path else None,
                "rendered": outcome.rendered,
                "source_count": outcome.source_count,
                "reason": outcome.reason,
            }
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
