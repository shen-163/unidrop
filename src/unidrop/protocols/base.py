# SPDX-License-Identifier: GPL-2.0-only
"""What every protocol has to look like to the router.

The point of this file is that the router never learns a protocol's name.
It sees peers, and it asks the protocol that owns a peer to send to it. Adding
LocalSend, MTA or AirDrop means writing one of these, not editing the router.

A protocol here is often an *adapter*, not an implementation: `owly.py` drives
owly's CLI and `mta_link.py` drives BlueZ and wpa_supplicant, because the radio
work belongs to whoever already did it (docs/BACKENDS.md).
"""

from __future__ import annotations

import abc
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable


@dataclass
class Peer:
    """One device, as the user sees it in the list.

    `key` is unique across protocols: a phone that answers both MTA and
    LocalSend must show up once, so protocols that can identify the same
    hardware share a key and the router merges them.
    """

    key: str
    name: str
    protocol: str
    address: str = ""
    port: int = 0
    brand: str = ""
    kind: str = "phone"          # "phone", "tablet", "desktop"
    detail: dict = field(default_factory=dict)

    def as_dict(self) -> dict:
        return {
            "key": self.key, "name": self.name, "protocol": self.protocol,
            "address": self.address, "port": self.port, "brand": self.brand,
            "kind": self.kind,
        }


@dataclass
class Offer:
    """A transfer someone wants to make to us."""

    id: str
    peer: Peer | None
    files: list[dict]
    protocol: str
    text: str = ""
    #: Filled in by `answer()`; the protocol uses it to continue or abort.
    token: object = None


@dataclass
class TransferResult:
    ok: bool
    detail: str = ""
    saved: list[Path] = field(default_factory=list)

    def describe(self) -> str:
        if self.ok:
            return f"sent ({len(self.saved)} file(s))" if self.saved else "sent"
        return self.detail or "failed"


class Protocol(abc.ABC):
    """One way of talking to a device."""

    #: Stable short name used in peer keys and settings ("localsend", "mta").
    name: str = ""

    @abc.abstractmethod
    def available(self) -> tuple[bool, str]:
        """Whether this machine can run the protocol, and why not."""

    @abc.abstractmethod
    async def start(self, on_offer: Callable[[Offer], None],
                    on_peers: Callable[[list[Peer]], None]) -> None:
        """Begin discovering peers and listening for offers."""

    @abc.abstractmethod
    async def stop(self) -> None:
        """Stop listening; release every socket, thread and process."""

    @abc.abstractmethod
    async def send(self, peer: Peer, files: list[Path],
                   on_progress: Callable[[int, int], None] | None = None) -> TransferResult:
        """Send files to one peer and report the outcome."""

    async def answer(self, offer: Offer, accept: bool) -> None:
        """Accept or refuse an offer delivered to `on_offer`."""
        raise NotImplementedError(self.name)
