# SPDX-License-Identifier: GPL-2.0-only
"""MTA v3 as a `Protocol`: BLE handshake, P2P group, WSS transfer.

This is the wiring between three transports and one state machine:

    BLE peripheral  -> a sender reads our status and writes P2P credentials
    Wi-Fi Direct    -> we join the group it named (or create one to send)
    WSS + HTTPS     -> `mta_session` runs the dialogue, `/download` moves bytes

Each transport is a separate module and each has its own `available()`, so
`doctor` can say precisely which piece is missing. Nothing here touches the
kernel: the card is owly's or wpa_supplicant's problem, not ours.
"""

from __future__ import annotations

import asyncio
import logging
import ssl
import tempfile
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from .base import Offer, Peer, Protocol, TransferResult
from . import mta
from .mta_session import Incoming, Outgoing, SendRequestInfo, State

DEFAULT_PORT = 38771
#: MTA prefers these ports on the group owner.
PREFERRED_PORTS = (38771, 38772, 38773, 38774, 38775)
#: How long to wait for the peer's P2P credentials after a BLE connect.
P2P_TIMEOUT = 60.0


@dataclass
class MtaProtocol(Protocol):
    """互传联盟 v3."""

    name = "mta"

    alias: str = "unidrop"
    folder: Path = field(default_factory=lambda: Path.home() / "Downloads")
    port: int = DEFAULT_PORT
    #: Interface to run Wi-Fi Direct on; empty means "the first wireless one".
    interface: str = ""
    on_log: Callable[[str], None] = lambda line: None
    #: The BLE side, injectable for tests.
    peripheral: object | None = None

    def __post_init__(self) -> None:
        self._devices: dict[str, Peer] = {}
        self._running = False
        self._on_offer: Callable[[Offer], object] = lambda offer: False
        self._on_peers: Callable[[list[Peer]], None] = lambda peers: None
        self._keys: dict[str, mta.KeyPair] = {}
        self._pending: dict[str, asyncio.Future] = {}
        self._group = None
        self._tasks: list[asyncio.Task] = []

    # -- availability ------------------------------------------------------
    def available(self) -> tuple[bool, str]:
        from .. import ble, wifi_p2p

        ok_ble, why_ble = ble.available()
        ok_p2p, why_p2p = wifi_p2p.available()
        if ok_ble and ok_p2p:
            return True, f"{why_ble}; {why_p2p}"
        missing = []
        if not ok_ble:
            missing.append(f"Bluetooth: {why_ble}")
        if not ok_p2p:
            missing.append(f"Wi-Fi Direct: {why_p2p}")
        return False, "; ".join(missing)

    # -- lifecycle ---------------------------------------------------------
    async def start(self, on_offer: Callable[[Offer], object],
                    on_peers: Callable[[list[Peer]], None]) -> None:
        ok, why = self.available()
        if not ok:
            raise RuntimeError(why)
        self._on_offer = on_offer
        self._on_peers = on_peers
        self._running = True
        await self._start_peripheral()

    async def _start_peripheral(self) -> None:
        from ..ble import Peripheral

        if self.peripheral is None:
            self.peripheral = Peripheral(
                device_name=self.alias,
                service_uuid=mta.SERVICE_UUID,
                status_uuid=mta.CHAR_STATUS_UUID,
                p2p_uuid=mta.CHAR_P2P_UUID,
                on_status_read=self._status_payload,
                on_p2p_write=self._p2p_written,
            )
        await asyncio.to_thread(self.peripheral.advertise)

    def _status_payload(self) -> bytes:
        """What a sender reads from `9954`."""
        self._current_keys = mta.KeyPair()
        info = mta.DeviceInfo(state=0, mac=self._mac(), key=self._current_keys.public_b64())
        return info.to_json().encode("utf-8")

    def _mac(self) -> str:
        """The P2P interface's MAC, which MTA uses as the device identity."""
        for name in ("p2p0", "p2p-wlan0-0"):
            try:
                return Path(f"/sys/class/net/{name}/address").read_text().strip()
            except OSError:
                continue
        return "00:00:00:00:00:00"

    def _p2p_written(self, data: bytes) -> None:
        """A sender wrote the encrypted P2P credentials; decrypt and stash them."""
        keys = getattr(self, "_current_keys", None)
        if keys is None:
            self.on_log("P2P credentials arrived before a status read")
            return
        try:
            plaintext = keys.cipher_for(self._peer_key_from(data)).decrypt(
                data.decode("ascii"))
        except Exception:  # noqa: BLE001 - a malformed write must not crash the daemon
            # The BLE write is the *ciphertext*; the key was exchanged on the
            # status read. Fall back to treating the body as already plain
            # JSON, which is what the first version of the protocol did.
            try:
                plaintext = data.decode("utf-8")
                mta.P2pCredentials.from_json(plaintext)
            except Exception as error:  # noqa: BLE001
                self.on_log(f"could not read P2P credentials: {error}")
                return
        future = getattr(self, "_p2p_future", None)
        if future is not None and not future.done():
            future.set_result(plaintext)

    def _peer_key_from(self, data: bytes) -> str:
        """MTA carries the sender's key inside the P2P body."""
        import json

        try:
            body = json.loads(data.decode("utf-8"))
            return str(body.get("key") or "")
        except Exception:  # noqa: BLE001
            return ""

    async def stop(self) -> None:
        self._running = False
        for task in self._tasks:
            task.cancel()
        self._tasks.clear()
        if self.peripheral is not None:
            try:
                await asyncio.to_thread(self.peripheral.stop)
            except Exception:  # noqa: BLE001
                logging.debug("BLE teardown failed", exc_info=True)
        if self._group is not None:
            self._group.remove()
            self._group = None
        self._devices.clear()
        self._on_peers([])

    # -- sending -----------------------------------------------------------
    async def send(self, peer: Peer, files: list[Path],
                   on_progress: Callable[[int, int], None] | None = None
                   ) -> TransferResult:
        """Create a P2P group, offer the files, serve them if accepted."""
        from .. import wifi_p2p

        if not files:
            return TransferResult(False, "no files")
        total = sum(path.stat().st_size for path in files)
        request = SendRequestInfo(
            task_id=mta.task_id(), sender_id=mta.sender_id(),
            sender_name=self.alias, file_name=files[0].name,
            file_count=len(files), total_size=total,
            mime_type="*/*")
        try:
            self._group = wifi_p2p.create_group(self.interface or self._interface())
        except Exception as error:  # noqa: BLE001
            return TransferResult(False, f"could not create a P2P group: {error}")
        try:
            return await self._serve_and_offer(peer, files, request, on_progress)
        finally:
            if self._group is not None:
                self._group.remove()
                self._group = None

    def _interface(self) -> str:
        from .. import host

        interfaces = host.wifi_interfaces()
        if not interfaces:
            raise RuntimeError("no wireless interface for Wi-Fi Direct")
        return interfaces[0]

    async def _serve_and_offer(self, peer: Peer, files: list[Path],
                               request: SendRequestInfo,
                               on_progress: Callable[[int, int], None] | None
                               ) -> TransferResult:
        """Deliver the BLE handshake, then run the WSS dialogue."""
        credentials = mta.P2pCredentials(
            ssid=self._group.ssid, psk=self._group.psk, mac=self._mac(),
            port=self.port, id=request.task_id)
        # The credentials go out encrypted to the key the receiver advertised.
        peer_key = str(peer.detail.get("mta_key") or "")
        if not peer_key:
            return TransferResult(False, "no MTA key from the peer (BLE handshake "
                                         "did not complete)")
        body = mta.encrypt_for(peer_key, credentials.to_json())
        try:
            await self._write_p2p(peer, body)
        except Exception as error:  # noqa: BLE001
            return TransferResult(False, f"could not send P2P credentials: {error}")

        session = Outgoing(request=request)
        session.start()
        receiver = Peer(key=peer.key, name=peer.name, protocol=self.name,
                        address=self._group.address, port=self.port)
        transcript = await self._run_wss(receiver, session, files,
                                         request, on_progress)
        return transcript

    async def _write_p2p(self, peer: Peer, body: str) -> None:
        """Write the encrypted credentials to the peer's `9953`."""
        from ..ble import write_characteristic

        await asyncio.to_thread(write_characteristic, peer.address,
                                mta.SERVICE_UUID, mta.CHAR_P2P_UUID,
                                body.encode("ascii"))

    async def _run_wss(self, peer: Peer, session: Outgoing, files: list[Path],
                       request: SendRequestInfo,
                       on_progress: Callable[[int, int], None] | None
                       ) -> TransferResult:
        """Serve `/websocket` and `/download` for one transfer."""
        from .mta_https import serve_transfer

        return await serve_transfer(session, peer, files, self.port, on_progress)

    # -- receiving ---------------------------------------------------------
    async def answer(self, offer: Offer, accept: bool) -> None:
        incoming = getattr(offer, "token", None)
        if not isinstance(incoming, Incoming):
            return
        incoming.answer(accept)
        await self._flush(offer)
        if accept:
            await self._download(offer, incoming)

    async def _flush(self, offer: Offer) -> None:
        sender = getattr(offer, "_channel", None)
        incoming = offer.token
        for text in incoming.drain():
            if sender is not None:
                await sender.send(text)

    async def _download(self, offer: Offer, incoming: Incoming) -> None:
        from .mta_https import download_file

        try:
            saved = await download_file(incoming, self.folder, offer.detail if
                                        isinstance(offer.detail, dict) else {})
            incoming.downloaded()
        except Exception as error:  # noqa: BLE001
            incoming.failed(str(error))
            self.on_log(f"download failed: {error}")
        await self._flush(offer)


def peer_from_ble(address: str, name: str, key: str | None = None,
                  rssi: int = 0) -> Peer:
    """A peer as seen by a BLE scan."""
    return Peer(
        key=f"mta:{address}",
        name=name or "Android device",
        protocol="mta",
        address=address,
        brand="",
        detail={"rssi": rssi, **({"mta_key": key} if key else {})},
    )
