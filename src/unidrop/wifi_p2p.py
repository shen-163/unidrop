# SPDX-License-Identifier: GPL-2.0-only
"""Wi-Fi Direct through wpa_supplicant's control interface.

MTA v3 carries the transfer over a P2P group: the sender becomes the group
owner (GO) and runs an HTTPS server on the group address, the receiver joins
the group as a client. The credentials travel over BLE; this module is only
the part that makes the group exist and then removes it again.

Linux already has all of it in `wpa_supplicant`/`wpa_cli`; the work is doing
it in the right order and, more importantly, **undoing** it reliably: a group
left behind takes the Wi-Fi card out of managed mode, which looks to the user
like "unidrop broke my Wi-Fi".
"""

from __future__ import annotations

import logging
import secrets
import shutil
import string
import subprocess
from dataclasses import dataclass


def _wpa_cli() -> str | None:
    return shutil.which("wpa_cli")


def available() -> tuple[bool, str]:
    tool = _wpa_cli()
    if tool is None:
        return False, "wpa_cli not installed (wpa_supplicant)"
    done = subprocess.run([tool, "ping"], capture_output=True, text=True)
    if done.returncode != 0 or "PONG" not in (done.stdout or ""):
        return False, ("wpa_cli cannot reach wpa_supplicant (is it running, and "
                       "is this user allowed to use its control interface?)")
    return True, f"{tool} connected"


def random_ssid() -> str:
    alphabet = string.ascii_uppercase + string.digits
    return "DIRECT-" + "".join(secrets.choice(alphabet) for _ in range(8))


def random_psk() -> str:
    alphabet = string.ascii_letters + string.digits
    return "".join(secrets.choice(alphabet) for _ in range(8))


@dataclass
class Group:
    """One P2P group, and whether we are the owner."""

    ssid: str
    psk: str
    interface: str
    owner: bool
    #: The address the other side connects to; the GO is usually 192.168.49.1.
    address: str = "192.168.49.1"

    def remove(self) -> None:
        """Tear the group down; safe to call twice."""
        tool = _wpa_cli()
        if tool is None:
            return
        try:
            subprocess.run([tool, "p2p_group_remove", f"ifname={self.interface}"],
                           capture_output=True, text=True, timeout=15)
        except (OSError, subprocess.TimeoutExpired):
            logging.debug("p2p group remove failed", exc_info=True)


def create_group(interface: str) -> Group:
    """Become the group owner, with a fresh SSID and passphrase."""
    tool = _wpa_cli()
    if tool is None:
        raise RuntimeError("wpa_cli not found")
    ssid, psk = random_ssid(), random_psk()
    done = subprocess.run(
        [tool, "p2p_group_add", f"ifname={interface}",
         f"ssid={ssid}", f"passphrase={psk}"],
        capture_output=True, text=True, timeout=30)
    if "OK" not in (done.stdout or ""):
        raise RuntimeError(f"p2p_group_add failed: {(done.stdout or done.stderr).strip()}")
    logging.info("P2P group %s up on %s", ssid, interface)
    return Group(ssid=ssid, psk=psk, interface=interface, owner=True)


def connect_group(interface: str, ssid: str, psk: str) -> Group:
    """Join a group the other side owns."""
    tool = _wpa_cli()
    if tool is None:
        raise RuntimeError("wpa_cli not found")
    done = subprocess.run(
        [tool, "p2p_connect", "00:00:00:00:00:00", "pbc"],
        capture_output=True, text=True, timeout=30)
    if "OK" not in (done.stdout or ""):
        raise RuntimeError(
            f"could not join {ssid}: {(done.stdout or done.stderr).strip()}")
    return Group(ssid=ssid, psk=psk, interface=interface, owner=False)
