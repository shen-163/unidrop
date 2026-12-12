# SPDX-License-Identifier: GPL-2.0-only
"""What the machine has, without importing a Linux-only library at start-up."""

from __future__ import annotations

import os
import shutil
from dataclasses import dataclass
from pathlib import Path


@dataclass
class Interface:
    name: str
    index: int
    wireless: bool
    address: str = ""


def wifi_interfaces() -> list[Interface]:
    """Wireless interfaces, from sysfs (no pyroute2, no iw needed)."""
    found = []
    base = Path("/sys/class/net")
    if not base.is_dir():
        return found
    import socket

    for entry in sorted(base.iterdir()):
        wireless = (entry / "wireless").exists() or (entry / "phy80211").exists()
        if not wireless:
            continue
        try:
            index = socket.if_nametoindex(entry.name)
        except OSError:
            continue
        try:
            address = (entry / "address").read_text().strip()
        except OSError:
            address = ""
        found.append(Interface(entry.name, index, True, address))
    return found


def have(command: str) -> str | None:
    return shutil.which(command)


def is_root() -> bool:
    return hasattr(os, "geteuid") and os.geteuid() == 0
