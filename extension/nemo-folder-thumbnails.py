"""Small loader copied into the user's nemo-python extension directory.

The implementation stays in its own package so nemo-python sees only one
extension module rather than trying to load every helper as a provider.
"""

import os
import sys
from pathlib import Path


data_home = Path(os.environ.get("XDG_DATA_HOME", Path.home() / ".local" / "share"))
installed_package = data_home / "nemo-folder-thumbnails"
checkout_package = Path(__file__).resolve().parents[1] / "src"
for package_root in (installed_package, checkout_package):
    if package_root.is_dir():
        sys.path.insert(0, str(package_root))
        break

from nemo_folder_thumbnails.nemo_extension import FolderThumbnailExtension  # noqa: E402,F401
