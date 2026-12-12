# SPDX-License-Identifier: GPL-2.0-only
"""LocalSend v2: multicast discovery plus an HTTPS file API.

LocalSend is the easiest of the three protocols to have on Linux because it
needs nothing from the kernel: it discovers with a UDP multicast packet and
moves files with plain HTTPS. That also makes it the honest first target —
if this does not work, nothing else will.

The wire format, as implemented by the LocalSend apps:

* **Discovery** — UDP multicast to 224.0.0.167:53317, one JSON object:
  `{"alias", "version", "deviceModel", "deviceType", "fingerprint",
    "port", "protocol", "download"}`. Every device multicasts it on start,
  answers announcements with a unicast copy, and multicasts `{"announce": false}`
  on exit. Multicast may be blocked (guest Wi-Fi, containers), so a peer that
  already knows an address can also be reached directly.
* **Upload** — HTTPS on the announced port:
  1. `POST /api/localsend/v2/prepare-upload` with the sender's info and the
     file list; the receiver answers `{"sessionId", "files": {id: token}}`.
  2. `POST /api/localsend/v2/upload?sessionId=..&fileId=..&token=..` per file,
     body is the raw bytes.
  3. `POST /api/localsend/v2/cancel?sessionId=..` when giving up.
  Certificate is self-signed, so both sides use HTTPS without verification —
  which is what the reference implementation does, and why the fingerprint is
  shown rather than trusted.

This module keeps the protocol logic separate from the socket work in
`transport`, so it can be tested without a network (see tests/test_localsend.py).
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import platform
import secrets
import socket
import ssl
import struct
import tempfile
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from .base import Offer, Peer, Protocol, TransferResult

MULTICAST_GROUP = "224.0.0.167"
PORT = 53317
PROTOCOL_VERSION = "2.1"
API_PREFIX = "/api/localsend/v2"
DEVICE_TYPE = "desktop"

#: A device announces itself again this often.
ANNOUNCE_SECONDS = 5.0
#: Forget a device that has not announced for this long.
PEER_TTL_SECONDS = 60.0
#: Large enough for any discovery message; larger ones are malformed.
MAX_DATAGRAM = 64 * 1024


def fingerprint() -> str:
    """A stable id for this machine, as LocalSend defines it.

    It is only used to recognise our own announcements (so we do not list
    ourselves) and to keep one device from appearing under two keys. It is
    deliberately not a hardware id: the reference implementation derives it
    from the app install, and a hostname hash is enough here.
    """
    seed = f"{platform.node()}|unidrop|localsend".encode("utf-8")
    return hashlib.sha256(seed).hexdigest()


def discovery_message(alias: str, port: int, *, announce: bool = True,
                      download: bool = False) -> dict:
    return {
        "alias": alias,
        "version": PROTOCOL_VERSION,
        "deviceModel": "Linux",
        "deviceType": DEVICE_TYPE,
        "fingerprint": fingerprint(),
        "port": port,
        "protocol": "https",
        "download": download,
        "announce": announce,
    }


def peer_from_announcement(message: dict, address: str) -> Peer | None:
    """Turn a discovery packet into a peer, or None if it is ours/unusable."""
    if not message.get("announce", True):
        return None
    if message.get("fingerprint") == fingerprint():
        return None
    alias = str(message.get("alias") or "").strip()
    port = message.get("port")
    if not alias or not isinstance(port, int) or not 0 < port < 65536:
        return None
    return Peer(
        key=f"localsend:{message.get('fingerprint') or address}",
        name=alias,
        protocol="localsend",
        address=address,
        port=port,
        kind=str(message.get("deviceType") or "phone"),
        detail={
            "model": message.get("deviceModel") or "",
            "version": message.get("version") or "",
            "fingerprint": message.get("fingerprint") or "",
        },
    )


def prepare_payload(info: dict, files: list[dict]) -> dict:
    """The body of /prepare-upload."""
    return {
        "info": info,
        "files": {item["id"]: {k: v for k, v in item.items() if k != "id"}
                  for item in files},
    }


def file_entries(paths: list[Path]) -> list[dict]:
    """The file list a receiver expects, with LocalSend's id scheme."""
    entries = []
    for index, path in enumerate(paths):
        stat = path.stat()
        entries.append({
            "id": f"f{index}",
            "fileName": path.name,
            "size": stat.st_size,
            "fileType": mime_type(path),
        })
    return entries


#: Enough of a MIME table for the file kinds people actually send.
MIME = {
    ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png",
    ".gif": "image/gif", ".webp": "image/webp", ".heic": "image/heic",
    ".mp4": "video/mp4", ".mov": "video/quicktime", ".mkv": "video/x-matroska",
    ".mp3": "audio/mpeg", ".flac": "audio/flac", ".m4a": "audio/mp4",
    ".pdf": "application/pdf", ".txt": "text/plain", ".md": "text/markdown",
    ".zip": "application/zip", ".7z": "application/x-7z-compressed",
    ".tar": "application/x-tar", ".gz": "application/gzip",
    ".apk": "application/vnd.android.package-archive",
}


def mime_type(path: Path) -> str:
    return MIME.get(path.suffix.lower(), "application/octet-stream")


def safe_name(name: str) -> str:
    """A name that cannot escape the receive folder.

    LocalSend peers are untrusted: the name arrives in a JSON body, so a
    `../../` or an absolute path would otherwise be written wherever the
    sender liked.
    """
    cleaned = os.path.basename(str(name).replace("\\", "/")).strip()
    cleaned = cleaned.replace("\x00", "")
    if cleaned in ("", ".", ".."):
        cleaned = "unnamed"
    return cleaned[:255]


class LocalSendProtocol(Protocol):
    """Discovery plus the receiver and sender sides of the LocalSend API."""

    name = "localsend"

    def __init__(self, alias: str = "", folder: Path | None = None,
                 port: int = PORT, on_log: Callable[[str], None] | None = None):
        self.alias = alias or platform.node().split(".")[0] or "unidrop"
        self.folder = folder or Path.home() / "Downloads"
        self.preferred_port = port
        self.port = port
        self.on_log = on_log or (lambda _line: None)
        self._peers: dict[str, Peer] = {}
        self._server = None
        self._sockets: list[socket.socket] = []
        self._tasks: list[asyncio.Task] = []
        self._running = False
        self._on_peers: Callable[[list[Peer]], None] = lambda _p: None
        self._on_offer: Callable[[Offer], None] = lambda _o: None
        #: sessionId -> what the receiver is allowed to accept, and the tokens.
        self._sessions: dict[str, dict] = {}
        #: How the router answers an offer; replaced by the CLI/UI.
        self.accept_all = False

    # -- availability ------------------------------------------------------
    def available(self) -> tuple[bool, str]:
        return True, "standard library only"

    # -- lifecycle ---------------------------------------------------------
    async def start(self, on_offer: Callable[[Offer], None],
                    on_peers: Callable[[list[Peer]], None]) -> None:
        self._on_offer = on_offer
        self._on_peers = on_peers
        self._running = True
        await self._start_server()
        self._start_discovery()
        self._tasks.append(asyncio.create_task(self._announce_loop()))
        self._tasks.append(asyncio.create_task(self._prune_loop()))

    async def stop(self) -> None:
        self._running = False
        for task in self._tasks:
            task.cancel()
        self._tasks.clear()
        if self._sockets:
            self._send_goodbye()
        for sock in self._sockets:
            try:
                sock.close()
            except OSError:
                pass
        self._sockets.clear()
        if self._server is not None:
            # shutdown() is a coroutine: awaiting it is what closes the
            # listening socket and lets wait_closed() return.
            await self._server.shutdown()
            await self._server.wait_closed()
            self._server = None
        self._peers.clear()
        self._on_peers([])

    # -- discovery ---------------------------------------------------------
    def _start_discovery(self) -> None:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
        except (AttributeError, OSError):
            pass
        sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 1)
        sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_LOOP, 1)
        sock.bind(("", self.port))
        try:
            membership = struct.pack("4sLL", socket.inet_aton(MULTICAST_GROUP),
                                     socket.INADDR_ANY, 0)
            sock.setsockopt(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP, membership)
        except OSError as error:
            # Multicast is often blocked in containers and guest networks.
            # Direct sends still work, so this is a warning, not a failure.
            self.on_log(f"multicast join failed ({error}); direct sending still works")
        sock.setblocking(False)
        self._sockets.append(sock)
        self._tasks.append(asyncio.create_task(self._listen_discovery(sock)))

    def _send_goodbye(self) -> None:
        message = json.dumps(discovery_message(self.alias, self.port, announce=False))
        for sock in self._sockets:
            try:
                sock.sendto(message.encode("utf-8"), (MULTICAST_GROUP, PORT))
            except OSError:
                pass

    async def _listen_discovery(self, sock: socket.socket) -> None:
        loop = asyncio.get_running_loop()
        while self._running:
            try:
                data, address = await loop.sock_recvfrom(sock, MAX_DATAGRAM)
            except (OSError, asyncio.CancelledError):
                return
            try:
                message = json.loads(data.decode("utf-8"))
            except (UnicodeDecodeError, ValueError):
                continue
            if not isinstance(message, dict):
                continue
            peer = peer_from_announcement(message, address[0])
            if peer is not None:
                self._remember(peer)
                continue
            # A device asking who is here: answer it directly, which is how the
            # reference implementation bootstraps a list.
            if message.get("fingerprint") != fingerprint():
                announcement = json.dumps(discovery_message(self.alias, self.port))
                try:
                    sock.sendto(announcement.encode("utf-8"), address)
                except OSError:
                    pass

    def _remember(self, peer: Peer) -> None:
        known = self._peers.get(peer.key)
        if known is None or known.name != peer.name or known.address != peer.address:
            self._peers[peer.key] = peer
            self._publish()

    def _publish(self) -> None:
        self._on_peers(list(self._peers.values()))

    async def _announce_loop(self) -> None:
        while self._running:
            self._send_announcement()
            await asyncio.sleep(ANNOUNCE_SECONDS)

    def _send_announcement(self) -> None:
        message = json.dumps(discovery_message(self.alias, self.port))
        for sock in self._sockets:
            try:
                sock.sendto(message.encode("utf-8"), (MULTICAST_GROUP, PORT))
            except OSError:
                pass

    async def _prune_loop(self) -> None:
        seen: dict[str, float] = {}
        while self._running:
            await asyncio.sleep(5)
            now = time.monotonic()
            for key in list(self._peers):
                seen.setdefault(key, now)
            # A peer that stops announcing is dropped after the TTL; the
            # reference implementation behaves the same way.
            stale = [key for key, first in seen.items()
                     if now - first > PEER_TTL_SECONDS and key not in self._peers]
            for key in stale:
                seen.pop(key, None)
            if stale:
                self._publish()

    # -- the receiver ------------------------------------------------------
    async def _start_server(self) -> None:
        from .localsend_http import LocalSendServer

        self._server = await LocalSendServer.create(self)
        self.port = self._server.port

    async def ask(self, offer: Offer) -> bool:
        """Ask the router whether this offer may proceed.

        The HTTPS handler awaits this before it answers prepare-upload, so a
        refusal is a 403 and nothing is ever written to disk.
        """
        if self.accept_all:
            return True
        return await self._on_offer_async(offer)

    async def _on_offer_async(self, offer: Offer) -> bool:
        # The router's callback is a plain function that decides synchronously
        # or schedules a UI question; None means "no answer yet".
        result = self._on_offer(offer)
        if hasattr(result, "__await__"):
            return bool(await result)
        return bool(result)

    def on_file_stored(self, session: dict, entry: dict, path: Path) -> None:
        self.on_log(f"received {entry['name']} -> {path}")

    def offer_from_prepare(self, payload: dict, address: str) -> Offer:
        info = payload.get("info") or {}
        files = payload.get("files") or {}
        entries = []
        for file_id, entry in files.items():
            entries.append({
                "id": file_id,
                "name": safe_name(entry.get("fileName") or ""),
                "size": int(entry.get("size") or 0),
                "type": entry.get("fileType") or "application/octet-stream",
            })
        sender = Peer(
            key=f"localsend:{info.get('fingerprint') or address}",
            name=str(info.get("alias") or "LocalSend device"),
            protocol="localsend",
            address=address,
            port=int(info.get("port") or 0),
            kind=str(info.get("deviceType") or "phone"),
        )
        return Offer(id=secrets.token_hex(8), peer=sender, files=entries,
                     protocol=self.name)

    def accept_session(self, offer: Offer) -> dict[str, str]:
        """Register what may be uploaded and return the per-file tokens."""
        tokens = {entry["id"]: secrets.token_hex(8) for entry in offer.files}
        self._sessions[offer.id] = {"offer": offer, "tokens": tokens,
                                    "received": {}}
        return tokens

    def session(self, session_id: str) -> dict | None:
        return self._sessions.get(session_id)

    def finish_session(self, session_id: str) -> dict:
        return self._sessions.pop(session_id, {"received": {}})

    # -- the sender --------------------------------------------------------
    async def send(self, peer: Peer, files: list[Path],
                   on_progress: Callable[[int, int], None] | None = None) -> TransferResult:
        from .localsend_http import send_files

        try:
            return await send_files(self, peer, files, on_progress)
        except Exception as error:  # noqa: BLE001 - reported to the user, not raised
            logging.debug("localsend send failed", exc_info=True)
            return TransferResult(False, f"{type(error).__name__}: {error}")
