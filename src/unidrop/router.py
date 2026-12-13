# SPDX-License-Identifier: GPL-2.0-only
"""The routing layer: one device list, one set of rules, many protocols.

This is the piece that justifies a separate project rather than three
scripts. Each protocol only knows how to talk; the router is what makes them
one program:

* **One list.** A phone that answers both MTA and LocalSend appears once.
  Protocols publish peers with a key, and the router merges peers by the
  hardware identity in that key where it can, by name otherwise.
* **Relay rules.** "Everything from the phone in the kitchen goes to the NAS"
  is a rule: an offer arrives on one protocol, is accepted, and the files are
  then sent out on another. That is the cross-ecosystem bridge nekodrop had
  on Windows, and it needs no driver here.
* **One failure story.** A protocol that cannot run on this machine is
  reported with a reason and skipped; it never stops the others.

The router owns no sockets. It is given protocols, and it is the only thing
that knows about more than one of them, which is what keeps each protocol
testable on its own.
"""

from __future__ import annotations

import fnmatch
import logging
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Iterable

from .protocols.base import Offer, Peer, Protocol, TransferResult


@dataclass
class Rule:
    """Send what arrives from `match` out through `via` to `to`.

    `match` is matched against the sender's name and the protocol it arrived
    on ("mta", "localsend"), so a rule can be as broad as "*" or as narrow as
    "Kitchen Phone" on MTA only. `to` is matched against the device list the
    same way; the first peer that matches receives the files.
    """

    match: str = "*"
    protocol: str = "*"
    via: str = ""             # destination protocol; empty = any
    to: str = ""              # destination device name pattern
    enabled: bool = True

    def accepts(self, offer: Offer) -> bool:
        if not self.enabled:
            return False
        if self.protocol not in ("*", offer.protocol):
            return False
        name = (offer.peer.name if offer.peer else "") or ""
        return name_matches(name, self.match)

    def as_dict(self) -> dict:
        return {"match": self.match, "protocol": self.protocol, "via": self.via,
                "to": self.to, "enabled": self.enabled}


@dataclass
class RelayResult:
    rule: Rule
    result: TransferResult
    target: str = ""


class Router:
    """Merges peers from every protocol and relays between them."""

    def __init__(self, protocols: Iterable[Protocol],
                 on_peers: Callable[[list[Peer]], None] | None = None,
                 on_offer: Callable[[Offer], None] | None = None,
                 on_log: Callable[[str], None] | None = None):
        self.protocols: dict[str, Protocol] = {p.name: p for p in protocols}
        self.on_peers = on_peers or (lambda peers: None)
        self.on_offer = on_offer or (lambda offer: None)
        self.on_log = on_log or (lambda line: None)
        self.rules: list[Rule] = []
        self._by_protocol: dict[str, list[Peer]] = {name: [] for name in self.protocols}
        self._merged: dict[str, Peer] = {}
        self._started = False
        self.unavailable: dict[str, str] = {}

    # -- lifecycle ---------------------------------------------------------
    async def start(self) -> None:
        for name, protocol in self.protocols.items():
            ok, why = protocol.available()
            if not ok:
                self.unavailable[name] = why
                self.on_log(f"{name}: unavailable — {why}")
                continue
            try:
                await protocol.start(
                    lambda offer, _name=name: self._incoming(_name, offer),
                    lambda peers, _name=name: self._update(_name, peers))
                self.on_log(f"{name}: started")
            except Exception as error:  # noqa: BLE001 - one protocol must not stop the rest
                self.unavailable[name] = str(error)
                self.on_log(f"{name}: failed to start — {error}")
                logging.debug("protocol %s failed", name, exc_info=True)
        self._started = True

    async def stop(self) -> None:
        for name, protocol in self.protocols.items():
            if name in self.unavailable:
                continue
            try:
                await protocol.stop()
            except Exception:  # noqa: BLE001
                logging.debug("protocol %s failed to stop", name, exc_info=True)
        self._started = False
        self._by_protocol = {name: [] for name in self.protocols}
        self._merged.clear()
        # Announce the empty list once, after the state is consistent, so a UI
        # that repaints on this callback sees no stale rows.
        self.on_peers([])

    # -- the device list ---------------------------------------------------
    def _update(self, protocol_name: str, peers: list[Peer]) -> None:
        self._by_protocol[protocol_name] = peers
        self._merged = merge_peers(self._by_protocol)
        self.on_peers(list(self._merged.values()))

    def peers(self) -> list[Peer]:
        return list(self._merged.values())

    def find(self, pattern: str, protocol: str = "") -> Peer | None:
        """The first peer whose name matches, preferring the given protocol.

        A merged row stands for one device that may answer several protocols,
        so `protocol` selects *which address* to use, not which rows to look
        at. The row itself is returned either way; its `protocol` is set to
        the requested one so `send` dials the right transport.
        """
        for peer in self._merged.values():
            if not name_matches(peer.name, pattern):
                continue
            if not protocol or peer.protocol == protocol:
                return peer
            endpoints = peer.detail.get("endpoints") or {}
            if protocol in endpoints:
                # Same device, reached over the requested protocol. Each
                # protocol has its own address and port, so the view has to
                # carry that protocol's endpoint, not the row's first one.
                from dataclasses import replace

                endpoint = endpoints[protocol]
                return replace(peer, protocol=protocol, key=endpoint["key"],
                               address=endpoint["address"], port=endpoint["port"])
        return None

    # -- offers and relay --------------------------------------------------
    def _incoming(self, protocol_name: str, offer: Offer) -> None:
        """A protocol has an offer; apply the rules, then let the UI decide."""
        for rule in self.rules:
            if rule.accepts(offer):
                self.on_offer(offer)
                return
        self.on_offer(offer)

    async def relay(self, offer: Offer, files: list[Path]) -> RelayResult | None:
        """Send files that arrived on one protocol out through another."""
        for rule in self.rules:
            if not rule.accepts(offer):
                continue
            target = self.find(rule.to, rule.via) if rule.to else None
            if target is None:
                self.on_log(f"rule {rule.match}/{rule.via or '*'}: "
                            f"no destination matches {rule.to!r}")
                continue
            protocol = self.protocols.get(target.protocol)
            if protocol is None:
                continue
            self.on_log(f"relaying {len(files)} file(s) to {target.name} "
                        f"via {target.protocol}")
            result = await protocol.send(target, files)
            return RelayResult(rule, result, target.name)
        return None

    async def send(self, peer: Peer, files: list[Path],
                   on_progress: Callable[[int, int], None] | None = None
                   ) -> TransferResult:
        protocol = self.protocols.get(peer.protocol)
        if protocol is None:
            return TransferResult(False, f"unknown protocol {peer.protocol!r}")
        if peer.protocol in self.unavailable:
            return TransferResult(False, self.unavailable[peer.protocol])
        return await protocol.send(peer, files, on_progress)

    async def answer(self, offer: Offer, accept: bool) -> None:
        protocol = self.protocols.get(offer.protocol)
        if protocol is None:
            return
        await protocol.answer(offer, accept)


# --------------------------------------------------------------------------
# Merging
# --------------------------------------------------------------------------

def name_matches(name: str, pattern: str) -> bool:
    """Whether a device name answers to a pattern.

    A pattern with `*`, `?` or `[` in it is a glob, so existing rules that say
    `"Kitchen*"` keep working. Anything else is a substring, because that is
    what a user types: `--to Jane` has to find "Jane's iPhone", and a rule
    written as `Kitchen` has to match "Kitchen Phone". An empty pattern matches
    nothing rather than everything, so a blank `--to` cannot send at random.
    """
    pattern = (pattern or "").strip()
    if not pattern:
        return False
    if any(character in pattern for character in "*?["):
        return fnmatch.fnmatchcase(name.lower(), pattern.lower())
    return pattern.lower() in name.lower()


def merge_peers(by_protocol: dict[str, list[Peer]]) -> dict[str, Peer]:
    """One entry per device, even when several protocols see it.

    The key is the protocol's own identity when it has a stable one (MTA's
    `mta11:<mac>`, LocalSend's fingerprint). Two different protocols cannot
    share that key, so the merge happens on (name, kind): a phone called
    "OnePlus 15T" that answers both MTA and LocalSend is one row, and the
    protocols it speaks become a list on that row. The first protocol to see a
    device keeps its address; the others are recorded in `detail["via"]`.
    """
    merged: dict[str, Peer] = {}
    for protocol_name in sorted(by_protocol):
        for peer in by_protocol[protocol_name]:
            identity = f"{peer.name.strip().lower()}|{peer.kind}"
            existing = merged.get(identity)
            if existing is None:
                peer.detail = dict(peer.detail)
                peer.detail["via"] = [protocol_name]
                peer.detail["keys"] = {protocol_name: peer.key}
                peer.detail["endpoints"] = {protocol_name: {
                    "key": peer.key, "address": peer.address, "port": peer.port}}
                merged[identity] = peer
                continue
            via = existing.detail.setdefault("via", [])
            if protocol_name not in via:
                via.append(protocol_name)
            existing.detail.setdefault("keys", {})[protocol_name] = peer.key
            existing.detail.setdefault("endpoints", {})[protocol_name] = {
                "key": peer.key, "address": peer.address, "port": peer.port}
            # The row itself shows the first protocol that saw the device; an
            # address from a protocol that has one beats an empty one.
            if not existing.address and peer.address:
                existing.address, existing.port = peer.address, peer.port
    return merged
