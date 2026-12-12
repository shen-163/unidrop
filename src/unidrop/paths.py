# SPDX-License-Identifier: GPL-2.0-only
"""Where unidrop keeps its files, for every way it can be installed.

Same rule as it should always have been: exactly one module decides paths, and
it has to answer for a git checkout, a pip install, a distro package, a
portable tarball and an AppImage. Everything else in the program asks here.
"""

from __future__ import annotations

import os
import sys
from dataclasses import dataclass
from pathlib import Path

PROGRAM = "unidrop"


def _env(name: str) -> Path | None:
    value = os.environ.get(name, "").strip()
    if not value:
        return None
    path = Path(value).expanduser()
    return path if path.is_absolute() else None


def _xdg(name: str, fallback: Path) -> Path:
    value = os.environ.get(name, "").strip()
    if not value:
        return fallback
    path = Path(value).expanduser()
    return path if path.is_absolute() else fallback


def _home() -> Path:
    return Path(os.environ.get("HOME") or Path.home())


def _checkout() -> Path | None:
    """The repository root when running from a git checkout."""
    here = Path(__file__).resolve()
    for parent in here.parents:
        if (parent / "src" / PROGRAM).is_dir() and (
                (parent / ".git").exists() or (parent / "packaging").is_dir()):
            return parent
    return None


@dataclass(frozen=True)
class Layout:
    kind: str
    root: Path
    config: Path
    state: Path
    cache: Path
    certificates: Path
    downloads: Path

    def description(self) -> dict[str, str]:
        return {key: str(value) for key, value in self.__dict__.items()}


def resolve() -> Layout:
    home = _home()
    config = _env("UNIDROP_CONFIG") or _xdg("XDG_CONFIG_HOME", home / ".config") / PROGRAM
    state = _env("UNIDROP_STATE") or _xdg("XDG_STATE_HOME", home / ".local" / "state") / PROGRAM
    cache = _env("UNIDROP_CACHE") or _xdg("XDG_CACHE_HOME", home / ".cache") / PROGRAM
    downloads = _env("UNIDROP_DOWNLOADS") or _xdg("XDG_DOWNLOAD_DIR", home / "Downloads")

    portable = _env("UNIDROP_HOME")
    if portable is not None:
        return Layout("portable", portable, portable / "config", portable / "state",
                      portable / "cache", portable / "state" / "certificates", downloads)
    checkout = _checkout()
    if checkout is not None:
        return Layout("source", checkout, config, state, cache,
                      state / "certificates", downloads)
    prefix = _env("UNIDROP_PREFIX")
    if prefix is not None:
        return Layout("installed", prefix, config, state, cache,
                      state / "certificates", downloads)
    return Layout("installed", Path(sys.prefix), config, state, cache,
                  state / "certificates", downloads)


def ensure(layout: Layout | None = None, *, required: bool = True) -> Layout:
    """Create the directories unidrop writes to.

    The download folder is separate from the rest on purpose: `$HOME` is
    read-only in some sandboxes and on some kiosk systems, and that must not
    stop `doctor` or `paths` from telling the user what is wrong. Only the
    directories the program itself needs are required.
    """
    layout = layout or resolve()
    for directory in (layout.config, layout.state, layout.cache,
                      layout.certificates):
        try:
            directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        except OSError:
            if required:
                raise
    try:
        layout.downloads.mkdir(parents=True, exist_ok=True, mode=0o700)
    except OSError:
        # A receive will fail with a clear message instead.
        pass
    return layout
