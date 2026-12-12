# SPDX-License-Identifier: GPL-2.0-only
"""The MTA v3 handshake as a state machine, without sockets.

The WebSocket and HTTP parts are easy; what is easy to get wrong is the order
of the conversation and who is allowed to send what. So the conversation lives
here as a pure object: feed it messages, it tells you what to reply and what
it decided. `unidrop.protocols.mta` has the wire format, `unidrop.wifi` and
`unidrop.ble` have the transports.

Receiver side:

    <- action:0:versionNegotiation
    -> ack:0:versionNegotiation
    <- action:1:sendRequest?{taskId, senderName, fileName, ...}
    -> ack:1:sendRequest            (only after the user says yes)
    -> action:100:status?{type:1}   (after the download finished)

Sender side:

    -> action:0:versionNegotiation
    <- ack:0:versionNegotiation
    -> action:1:sendRequest?{...}
    <- ack:1:sendRequest
    <- action:N:status?{type:1|2|3}
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum, auto

from .mta import (
    STATUS_ERROR, STATUS_OK, STATUS_USER_REFUSE,
    Message, send_request, status_message, version_negotiation,
)


class State(Enum):
    WAITING_VERSION = auto()
    WAITING_REQUEST = auto()
    AWAITING_USER = auto()
    READY_TO_DOWNLOAD = auto()
    DONE = auto()
    FAILED = auto()


@dataclass
class SendRequestInfo:
    """A `sendRequest` payload, in the shape the apps send."""

    task_id: str = ""
    sender_id: str = ""
    sender_name: str = "Unknown"
    file_name: str = ""
    file_count: int = 1
    total_size: int = 0
    mime_type: str = "*/*"
    text: str = ""
    thumbnail: str = ""

    @classmethod
    def from_payload(cls, payload: dict) -> "SendRequestInfo":
        task = str(payload.get("taskId") or payload.get("id") or "")
        return cls(
            task_id=task,
            sender_id=str(payload.get("senderId") or ""),
            sender_name=str(payload.get("senderName") or "Unknown"),
            file_name=str(payload.get("fileName") or ""),
            file_count=int(payload.get("fileCount") or 1),
            total_size=int(payload.get("totalSize") or 0),
            mime_type=str(payload.get("mimeType") or "*/*"),
            text=str(payload.get("catShareText") or ""),
            thumbnail=str(payload.get("thumbnail") or ""),
        )

    def to_payload(self) -> dict:
        payload = {
            "taskId": self.task_id, "id": self.task_id,
            "senderId": self.sender_id, "senderName": self.sender_name,
            "fileName": self.file_name, "mimeType": self.mime_type,
            "fileCount": self.file_count, "totalSize": self.total_size,
        }
        if self.text:
            payload["catShareText"] = self.text
        if self.thumbnail:
            payload["thumbnail"] = self.thumbnail
        return payload


@dataclass
class Incoming:
    """The receiver's side of one transfer."""

    request: SendRequestInfo
    accepted: bool = False
    state: State = State.WAITING_VERSION
    #: Anything that went wrong, for the log and the UI.
    reason: str = ""
    #: Messages to send, drained by the transport after each `handle`.
    outgoing: list[str] = field(default_factory=list)
    #: Set once the conversation reached a terminal state.
    finished: bool = False

    def handle(self, message: Message) -> None:
        if message.type == "ack":
            # Acks from the sender carry no decision we act on.
            return
        if message.name == "versionNegotiation":
            self._on_version(message)
        elif message.name == "sendRequest":
            self._on_request(message)
        elif message.name == "status":
            self._on_status(message)

    def _on_version(self, message: Message) -> None:
        versions = (message.payload or {}).get("versions") or []
        if PROTOCOL_VERSION not in versions and \
                (message.payload or {}).get("version") != PROTOCOL_VERSION:
            self.state = State.FAILED
            self.reason = "no common protocol version"
            self.finished = True
            return
        self.state = State.WAITING_REQUEST
        self.outgoing.append(message.ack().serialize())

    def _on_request(self, message: Message) -> None:
        if self.state is not State.WAITING_REQUEST:
            # A second sendRequest before the first was answered: refuse it
            # rather than starting two downloads on one channel.
            self.outgoing.append(
                status_message(message.id, "", STATUS_ERROR,
                               "unexpected sendRequest").serialize())
            return
        request = SendRequestInfo.from_payload(message.payload or {})
        if not request.task_id:
            self.state = State.FAILED
            self.reason = "sendRequest without a task id"
            self.finished = True
            return
        self.request = request
        self.state = State.AWAITING_USER
        # The ack is deliberately NOT sent here: it is what tells the sender
        # to start serving the file, so it must wait for the user.
        self._pending_ack = message

    def answer(self, accept: bool, reason: str = "") -> None:
        """The user's decision on the pending request."""
        if self.state is not State.AWAITING_USER:
            return
        pending = getattr(self, "_pending_ack", None)
        self.accepted = bool(accept)
        if accept:
            self.state = State.READY_TO_DOWNLOAD
            if pending is not None:
                self.outgoing.append(pending.ack().serialize())
        else:
            self.state = State.DONE
            self.reason = reason or "declined"
            if pending is not None:
                self.outgoing.append(
                    status_message(pending.id, self.request.task_id,
                                   STATUS_USER_REFUSE,
                                   self.reason).serialize())
            self.finished = True

    def downloaded(self) -> None:
        """The file is on disk and verified; tell the sender."""
        if self.state is not State.READY_TO_DOWNLOAD:
            return
        self.state = State.DONE
        self.finished = True
        self.outgoing.append(
            status_message(100, self.request.task_id, STATUS_OK, "ok").serialize())

    def failed(self, reason: str) -> None:
        self.state = State.FAILED
        self.reason = reason
        self.finished = True
        if self.request.task_id:
            self.outgoing.append(
                status_message(101, self.request.task_id, STATUS_ERROR,
                               reason).serialize())

    def drain(self) -> list[str]:
        """Take the messages to send and clear the queue."""
        messages, self.outgoing = self.outgoing, []
        return messages


@dataclass
class Outgoing:
    """The sender's side: offer a file, wait for the decision."""

    request: SendRequestInfo
    state: State = State.WAITING_VERSION
    accepted: bool = False
    reason: str = ""
    finished: bool = False
    status_type: int = 0
    outgoing: list[str] = field(default_factory=list)

    def start(self) -> None:
        self.outgoing.append(version_negotiation().serialize())

    def handle(self, message: Message) -> None:
        if message.type == "action" and message.name == "versionNegotiation":
            self.state = State.WAITING_REQUEST
            self.outgoing.append(message.ack().serialize())
            self.outgoing.append(
                send_request(1, self.request.to_payload()).serialize())
            return
        if message.type == "ack" and message.name == "versionNegotiation":
            if self.state is State.WAITING_VERSION:
                self.state = State.WAITING_REQUEST
                self.outgoing.append(
                    send_request(1, self.request.to_payload()).serialize())
            return
        if message.type == "ack" and message.name == "sendRequest":
            # This ack is the receiver's "yes, I am downloading now".
            self.state = State.READY_TO_DOWNLOAD
            self.accepted = True
            return
        if message.type == "action" and message.name == "status":
            payload = message.payload or {}
            self.status_type = int(payload.get("type") or 0)
            self.reason = str(payload.get("reason") or "")
            if self.status_type == STATUS_OK:
                self.state = State.DONE
                self.accepted = True
            else:
                self.state = State.FAILED
                self.accepted = False
            self.finished = True

    def drain(self) -> list[str]:
        messages, self.outgoing = self.outgoing, []
        return messages


from .mta import PROTOCOL_VERSION  # noqa: E402 - used above, imported late to avoid a cycle
