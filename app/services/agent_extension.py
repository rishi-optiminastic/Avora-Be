"""Packaging the browser extension so Avora can hand it over directly.

The alternative is a file share and a Slack message, which is how an
employee ends up installing something that is not the extension. Serving it
from the signed-in app means the thing they install came from the thing
asking them to install it.

Zipped per request rather than built ahead: the directory is a handful of
small text files, and a cached artefact is one more thing that can be stale
after a release nobody re-ran a build step for.
"""

from __future__ import annotations

import io
import pathlib
import zipfile

#: Everything that is not part of the extension. A stray `node_modules` or a
#: local `.env` ending up in a file people are told to install is exactly the
#: accident this list exists to stop.
_SKIP_DIRECTORIES = frozenset({".git", "node_modules", "__pycache__", ".DS_Store"})
_SKIP_SUFFIXES = (".zip", ".log", ".pem", ".key", ".map")
_SKIP_NAMES = frozenset({".env", ".env.local"})

MAX_FILES = 200
MAX_BYTES = 8 * 1024 * 1024


class ExtensionUnavailable(Exception):
    """The directory is not in this deployment."""


def _included(path: pathlib.Path, root: pathlib.Path) -> bool:
    if any(part in _SKIP_DIRECTORIES for part in path.relative_to(root).parts):
        return False
    if path.name in _SKIP_NAMES or path.suffix in _SKIP_SUFFIXES:
        return False
    return path.is_file()


def package(directory: str) -> bytes:
    """The extension as a zip the employee can unpack and load.

    Raises rather than returning an empty archive: handing somebody a zip
    with nothing in it would have them debugging Chrome instead of the
    deployment.
    """
    root = pathlib.Path(directory).resolve()
    if not root.is_dir() or not (root / "manifest.json").is_file():
        raise ExtensionUnavailable("The extension is not available in this deployment.")

    buffer = io.BytesIO()
    written = 0
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        for path in sorted(root.rglob("*")):
            if not _included(path, root):
                continue
            size = path.stat().st_size
            written += size
            if len(archive.namelist()) >= MAX_FILES or written > MAX_BYTES:
                # A directory this big is not the extension any more - some
                # build output has landed in it - and shipping it would be
                # worse than refusing.
                raise ExtensionUnavailable("The extension directory is larger than expected.")
            archive.write(path, path.relative_to(root).as_posix())
    return buffer.getvalue()
