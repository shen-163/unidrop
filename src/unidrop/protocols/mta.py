# SPDX-License-Identifier: GPL-2.0-only
"""MTA v3: 互传联盟's discovery and transfer protocol.

This is the part Linux has no implementation of, and the reason this project
exists. The protocol is a few standard pieces stacked:

1. **BLE** — the receiver advertises service `3331`; a sender connects and
   reads characteristic `9954` (`{"state":0,"mac":"...","key":"<ECDH pub>"}`),
   then writes `9953` with the Wi-Fi Direct credentials encrypted to that key.
   Both directions of that exchange are implemented here; the BlueZ binding is
   in `unidrop.ble`.
2. **Wi-Fi Direct** — the two sides form a P2P group and the sender listens on
   the group address. This module only carries the credentials; bringing the
   group up is `unidrop.wifi.p2p`.
3. **WSS** — the receiver connects to the sender's `wss://host:port/websocket`
   and they exchange line messages:

       action:0:versionNegotiation?{"version":1,"versions":[1]}
       ack:0:versionNegotiation
       action:1:sendRequest?{"taskId":..,"senderName":..,"fileName":..,...}
       ack:1:sendRequest
       action:N:status?{"taskId":..,"type":1|2|3,"reason":..}

   Accepting is answered with `type: 1`; the receiver then downloads with
   `GET /download?taskId=..` over the same TLS server.

The message grammar, the ECDH handshake (P-256, raw shared secret as an
AES-256 key with a fixed IV) and the GATT payloads are the parts worth getting
exactly right, so they are pure functions here with tests, and the sockets,
BLE and P2P live elsewhere. The protocol was cross-checked against CatShare's
Android implementation, which is the reference for the proprietary parts.
"""

from __future__ import annotations

import base64
import json
import re
import secrets
from dataclasses import dataclass, field
from typing import Any

# --------------------------------------------------------------------------
# Identifiers
# --------------------------------------------------------------------------

#: Advertised so senders can find us.
ADV_SERVICE_UUID = "00003331-0000-1000-8000-008123456789"
#: GATT service carrying the handshake.
SERVICE_UUID = "00009955-0000-1000-8000-00805f9b34fb"
#: Read: our device info, including the ECDH public key.
CHAR_STATUS_UUID = "00009954-0000-1000-8000-00805f9b34fb"
#: Write: the sender's encrypted Wi-Fi Direct credentials.
CHAR_P2P_UUID = "00009953-0000-1000-8000-00805f9b34fb"

#: BleSecurity.kt passes this to AES as the IV (bytes, ASCII digits).
AES_IV = b"0102030405060708"

#: MTA's version negotiation currently knows one version.
PROTOCOL_VERSION = 1

WS_MESSAGE = re.compile(r"^(\w+):(\d+):(\w+)(?:\?(.*))?$", re.DOTALL)

STATUS_OK = 1
STATUS_ERROR = 2
STATUS_USER_REFUSE = 3


# --------------------------------------------------------------------------
# Wire format:  action:<id>:<name>?<json>
# --------------------------------------------------------------------------

@dataclass
class Message:
    """One control message on the WSS channel."""

    type: str                     # "action" or "ack"
    id: int
    name: str
    payload: dict | None = None

    def serialize(self, new_id: int | None = None) -> str:
        text = f"{self.type}:{self.id if new_id is None else new_id}:{self.name}"
        if self.payload is not None:
            text += "?" + json.dumps(self.payload, separators=(",", ":"),
                                     ensure_ascii=False)
        return text

    @classmethod
    def parse(cls, text: str) -> "Message | None":
        """None for anything that is not a well-formed MTA message.

        Peers are untrusted and this runs on every frame, so a size cap and a
        strict grammar come first: a WebSocket peer must not be able to make
        the receiver allocate or recurse on a crafted payload.
        """
        if not isinstance(text, str) or len(text) > 128 * 1024:
            return None
        match = WS_MESSAGE.match(text)
        if match is None:
            return None
        kind, raw_id, name, raw_json = match.groups()
        if kind not in ("action", "ack"):
            return None
        payload = None
        if raw_json:
            try:
                payload = json.loads(raw_json)
            except ValueError:
                return None
            if not isinstance(payload, dict):
                return None
        return cls(kind, int(raw_id), name, payload)

    def ack(self, payload: dict | None = None) -> "Message":
        return Message("ack", self.id, self.name, payload)


def version_negotiation(msg_id: int = 0, version: int = PROTOCOL_VERSION) -> Message:
    return Message("action", msg_id, "versionNegotiation",
                   {"version": version, "versions": [version]})


def send_request(msg_id: int, request: dict) -> Message:
    return Message("action", msg_id, "sendRequest", request)


def status_message(msg_id: int, task_id: str, kind: int, reason: str) -> Message:
    return Message("action", msg_id, "status",
                   {"taskId": task_id, "id": task_id, "type": kind,
                    "reason": reason})


# --------------------------------------------------------------------------
# Handshake payloads
# --------------------------------------------------------------------------

@dataclass
class DeviceInfo:
    """What a receiver returns when a sender reads `9954`."""

    state: int = 0                # 0 = idle, 1 = busy
    mac: str = ""
    key: str | None = None        # base64 X.509 ECDH public key
    catshare: int | None = None

    def to_json(self) -> str:
        payload: dict[str, Any] = {"state": self.state, "mac": self.mac}
        if self.key is not None:
            payload["key"] = self.key
        if self.catshare is not None:
            payload["catShare"] = self.catshare
        return json.dumps(payload, separators=(",", ":"))

    @classmethod
    def from_json(cls, text: str) -> "DeviceInfo":
        data = json.loads(text)
        if not isinstance(data, dict):
            raise ValueError("device info is not an object")
        mac = str(data.get("mac") or "")
        return cls(state=int(data.get("state") or 0), mac=mac,
                   key=data.get("key"), catshare=data.get("catShare"))


@dataclass
class P2pCredentials:
    """What a sender writes to `9953`, encrypted to the receiver's key."""

    ssid: str
    psk: str
    mac: str
    port: int
    id: str | None = None
    key: str | None = None
    catshare: int | None = None

    def to_json(self) -> str:
        payload: dict[str, Any] = {"ssid": self.ssid, "psk": self.psk,
                                   "mac": self.mac, "port": self.port}
        if self.id is not None:
            payload["id"] = self.id
        if self.key is not None:
            payload["key"] = self.key
        if self.catshare is not None:
            payload["catShare"] = self.catshare
        return json.dumps(payload, separators=(",", ":"))

    @classmethod
    def from_json(cls, text: str) -> "P2pCredentials":
        data = json.loads(text)
        if not isinstance(data, dict):
            raise ValueError("p2p info is not an object")
        port = int(data.get("port") or 0)
        if not 0 < port < 65536:
            raise ValueError(f"p2p port out of range: {port}")
        ssid = str(data.get("ssid") or "")
        psk = str(data.get("psk") or "")
        if not ssid:
            raise ValueError("p2p info without an SSID")
        return cls(ssid=ssid, psk=psk, mac=str(data.get("mac") or ""), port=port,
                   id=data.get("id"), key=data.get("key"),
                   catshare=data.get("catShare"))


# --------------------------------------------------------------------------
# ECDH + AES-CTR
# --------------------------------------------------------------------------

class SessionCipher:
    """AES-256-CTR with MTA's fixed IV over the raw ECDH shared secret.

    CatShare calls `KeyAgreement.generateSecret("TlsPremasterSecret")`, which
    is the raw 32-byte P-256 x-coordinate, and feeds it to `SecretKeySpec` as
    an AES key. The IV is the ASCII string `0102030405060708`. Reusing a fixed
    IV with a fresh key per session is what the protocol does; this class
    therefore must not be reused across sessions.
    """

    def __init__(self, key: bytes):
        if len(key) != 32:
            raise ValueError(f"AES-256 needs a 32-byte key, got {len(key)}")
        self._key = key

    def _cipher(self):
        from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

        return Cipher(algorithms.AES(self._key), modes.CTR(AES_IV))

    def encrypt(self, text: str) -> str:
        encryptor = self._cipher().encryptor()
        blob = encryptor.update(text.encode("utf-8")) + encryptor.finalize()
        return base64.b64encode(blob).decode("ascii")

    def decrypt(self, encoded: str) -> str:
        blob = base64.b64decode(encoded, validate=True)
        decryptor = self._cipher().decryptor()
        return (decryptor.update(blob) + decryptor.finalize()).decode("utf-8")


class KeyPair:
    """One P-256 key pair for one handshake."""

    def __init__(self):
        from cryptography.hazmat.primitives.asymmetric import ec

        self._private = ec.generate_private_key(ec.SECP256R1())

    def public_b64(self) -> str:
        from cryptography.hazmat.primitives import serialization

        der = self._private.public_key().public_bytes(
            serialization.Encoding.DER,
            serialization.PublicFormat.SubjectPublicKeyInfo)
        return base64.b64encode(der).decode("ascii")

    def cipher_for(self, peer_public_b64: str) -> SessionCipher:
        """Derive the session cipher from the peer's base64 X.509 key."""
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric import ec

        if not isinstance(peer_public_b64, str) or len(peer_public_b64) > 4096:
            raise ValueError("peer key is not a plausible public key")
        try:
            der = base64.b64decode(peer_public_b64, validate=True)
            peer = serialization.load_der_public_key(der)
        except Exception as error:  # noqa: BLE001 - any parse failure is the same
            raise ValueError(f"peer key could not be parsed: {error}") from None
        if not isinstance(peer, ec.EllipticCurvePublicKey) or peer.curve.name != "secp256r1":
            raise ValueError("peer key is not a P-256 public key")
        return SessionCipher(self._private.exchange(ec.ECDH(), peer))


def encrypt_for(peer_public_b64: str, plaintext: str) -> str:
    """One-shot: encrypt `plaintext` to a peer's advertised key.

    A fresh key pair each call is correct — the receiver derives the same
    secret from its own private key, and nothing is reused.
    """
    return KeyPair().cipher_for(peer_public_b64).encrypt(plaintext)


# --------------------------------------------------------------------------
# Ids
# --------------------------------------------------------------------------

def sender_id() -> str:
    """Four hex characters, as CatShare generates it."""
    return f"{secrets.randbelow(0x10000):04x}"


def task_id() -> str:
    """Six decimal digits: MTA uses a short numeric task id."""
    return str(secrets.randbelow(900000) + 100000)


# --------------------------------------------------------------------------
# Scan response
# --------------------------------------------------------------------------

def parse_scan_response(data: bytes) -> tuple[str, str | None, bool]:
    """Name, brand and 5 GHz support from a `3331` advertisement.

    CatShare's layout: 10 bytes of fixed data, up to 16 bytes of UTF-8 name
    (a trailing TAB means it was truncated), then flags whose bit 0 says the
    device can do 5 GHz.
    """
    if len(data) < 27:
        return ("Unknown", None, True)
    raw = data[10:26].rstrip(b"\x00")
    try:
        name = raw.decode("utf-8")
    except UnicodeDecodeError:
        name = "Unknown"
    if name.endswith("\t"):
        name = name[:-1] + "..."
    return (name, None, bool(data[26] & 0x01))
