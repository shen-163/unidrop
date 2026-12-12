# SPDX-License-Identifier: GPL-2.0-only
"""The WSS/HTTPS half of an MTA v3 transfer.

Dialogue and transport are separate: `mta_session` decides what to say,
this module says it over a TLS socket and moves the bytes. The protocol uses
`wss://<host>:<port>/websocket` for control and `https://<host>:<port>/download`
for the file, both with a self-signed certificate the peer accepts.

The WebSocket framing is implemented here (RFC 6455, the subset MTA uses: text
frames, client and server masking rules, ping/pong, close) rather than pulling
in `websockets`, so the whole protocol runs on a distribution Python with no
extra packages.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import logging
import os
import secrets
import ssl
import struct
from pathlib import Path
from typing import Callable

from .base import Peer, TransferResult
from .mta_session import Incoming, Outgoing, State

GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
CHUNK = 256 * 1024


# --------------------------------------------------------------------------
# Minimal WebSocket (RFC 6455)
# --------------------------------------------------------------------------

def accept_key(client_key: str) -> str:
    """The Sec-WebSocket-Accept value for a client's key."""
    digest = hashlib.sha1((client_key + GUID).encode("ascii")).digest()
    return base64.b64encode(digest).decode("ascii")


def encode_frame(payload: bytes, opcode: int = 0x1, *, mask: bool = False) -> bytes:
    """One WebSocket frame. Server frames are unmasked; client frames masked."""
    header = bytearray([0x80 | opcode])
    length = len(payload)
    flag = 0x80 if mask else 0
    if length < 126:
        header.append(flag | length)
    elif length < 65536:
        header.append(flag | 126)
        header += struct.pack("!H", length)
    else:
        header.append(flag | 127)
        header += struct.pack("!Q", length)
    if not mask:
        return bytes(header) + payload
    key = secrets.token_bytes(4)
    masked = bytes(byte ^ key[index % 4] for index, byte in enumerate(payload))
    return bytes(header) + key + masked


async def read_frame(reader: asyncio.StreamReader) -> tuple[int, bytes] | None:
    """Read one frame. None on a clean close or a truncated stream."""
    try:
        first = await reader.readexactly(2)
    except (asyncio.IncompleteReadError, ConnectionError):
        return None
    opcode = first[0] & 0x0F
    masked = bool(first[1] & 0x80)
    length = first[1] & 0x7F
    if length == 126:
        length = struct.unpack("!H", await reader.readexactly(2))[0]
    elif length == 127:
        length = struct.unpack("!Q", await reader.readexactly(8))[0]
    if length > 8 * 1024 * 1024:
        # Control messages are tiny and files never travel over this socket;
        # a huge frame is a peer trying to make us allocate.
        return None
    mask_key = await reader.readexactly(4) if masked else b""
    payload = await reader.readexactly(length) if length else b""
    if masked:
        payload = bytes(byte ^ mask_key[index % 4] for index, byte in enumerate(payload))
    if opcode == 0x8:
        return None
    if opcode == 0x9:  # ping: the caller answers with a pong
        return 0x9, payload
    return opcode, payload


# --------------------------------------------------------------------------
# Server side (the sender)
# --------------------------------------------------------------------------

def _server_context() -> ssl.SSLContext:
    from .. import certs, paths

    cert, key = certs.ensure(paths.resolve().certificates)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(str(cert), str(key))
    context.verify_mode = ssl.CERT_NONE
    return context


async def serve_transfer(session: Outgoing, peer: Peer, files: list[Path],
                         port: int, on_progress: Callable[[int, int], None] | None
                         ) -> TransferResult:
    """Serve `/websocket` until the receiver answers, then send the file."""
    served = asyncio.Event()
    outcome = {"result": TransferResult(False, "no answer")}

    async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
        try:
            request = await reader.readline()
            if not request:
                return
            method, target, _ = request.decode("latin-1").split(None, 2)
            headers = {}
            while True:
                line = await reader.readline()
                if not line or line in (b"\r\n", b"\n"):
                    break
                name, _, value = line.decode("latin-1").partition(":")
                headers[name.strip().lower()] = value.strip()

            if target.startswith("/websocket"):
                await _serve_websocket(reader, writer, headers, session)
                served.set()
            elif target.startswith("/download"):
                query = target.partition("?")[2]
                task = ""
                for pair in query.split("&"):
                    key, _, value = pair.partition("=")
                    if key == "taskId":
                        task = value
                if task != session.request.task_id:
                    await _http(writer, 403, b"forbidden")
                    return
                await _serve_file(writer, files, on_progress)
                outcome["result"] = TransferResult(True, saved=list(files))
            else:
                await _http(writer, 404, b"not found")
        except Exception:  # noqa: BLE001
            logging.debug("mta connection failed", exc_info=True)
        finally:
            try:
                writer.close()
                await writer.wait_closed()
            except (OSError, RuntimeError):
                pass

    server = await asyncio.start_server(handle, host="0.0.0.0", port=port,
                                        ssl=_server_context())
    try:
        await asyncio.wait_for(served.wait(), timeout=300)
    except asyncio.TimeoutError:
        return TransferResult(False, "the receiver never connected back")
    finally:
        server.close()
        await server.wait_closed()
    # The download happens after the websocket said yes; wait for it.
    for _ in range(3000):
        if outcome["result"].ok:
            break
        await asyncio.sleep(0.1)
    return outcome["result"]


async def _serve_websocket(reader, writer, headers, session: Outgoing) -> None:
    key = headers.get("sec-websocket-key", "")
    response = (
        "HTTP/1.1 101 Switching Protocols\r\n"
        "Upgrade: websocket\r\nConnection: Upgrade\r\n"
        f"Sec-WebSocket-Accept: {accept_key(key)}\r\n\r\n")
    writer.write(response.encode("latin-1"))
    await writer.drain()
    for text in session.drain():
        writer.write(encode_frame(text.encode()))
    await writer.drain()
    while True:
        frame = await read_frame(reader)
        if frame is None:
            return
        opcode, payload = frame
        if opcode == 0x9:
            writer.write(encode_frame(payload, opcode=0xA))
            await writer.drain()
            continue
        if opcode not in (0x1, 0x2):
            continue
        from .mta import Message

        message = Message.parse(payload.decode("utf-8", "replace"))
        if message is None:
            continue
        session.handle(message)
        for text in session.drain():
            writer.write(encode_frame(text.encode()))
        await writer.drain()
        if session.finished:
            writer.write(encode_frame(b"", opcode=0x8))
            await writer.drain()
            return


async def _serve_file(writer, files: list[Path],
                      on_progress: Callable[[int, int], None] | None) -> None:
    total = sum(path.stat().st_size for path in files)
    if len(files) == 1:
        body = files[0].read_bytes()
        writer.write(
            f"HTTP/1.1 200 OK\r\nContent-Type: application/octet-stream\r\n"
            f"Content-Length: {len(body)}\r\nConnection: close\r\n\r\n".encode())
        writer.write(body)
        if on_progress:
            on_progress(len(body), total)
        await writer.drain()
        return
    # Several files: a ZIP, which is what the apps expect for a batch.
    import io
    import zipfile

    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_STORED) as archive:
        for path in files:
            archive.write(path, arcname=path.name)
    body = buffer.getvalue()
    writer.write(
        f"HTTP/1.1 200 OK\r\nContent-Type: application/zip\r\n"
        f"Content-Length: {len(body)}\r\nConnection: close\r\n\r\n".encode())
    writer.write(body)
    if on_progress:
        on_progress(total, total)
    await writer.drain()


async def _http(writer, code: int, body: bytes) -> None:
    writer.write(f"HTTP/1.1 {code} X\r\nContent-Length: {len(body)}\r\n"
                 f"Connection: close\r\n\r\n".encode() + body)
    await writer.drain()


# --------------------------------------------------------------------------
# Client side (the receiver)
# --------------------------------------------------------------------------

async def download_file(incoming: Incoming, folder: Path, detail: dict) -> list[Path]:
    """GET /download?taskId=.. and store the result."""
    from . import mta as mta_module

    host = detail.get("host", "")
    port = int(detail.get("port") or 0)
    if not host or not port:
        raise RuntimeError("no host/port for the download")
    context = ssl.create_default_context()
    context.check_hostname = False
    context.verify_mode = ssl.CERT_NONE
    reader, writer = await asyncio.open_connection(host, port, ssl=context)
    try:
        writer.write(
            f"GET /download?taskId={incoming.request.task_id} HTTP/1.1\r\n"
            f"Host: {host}\r\nConnection: close\r\n\r\n".encode())
        await writer.drain()
        status_line = await reader.readline()
        if b" 200 " not in status_line:
            raise RuntimeError(f"download refused: {status_line.decode().strip()!r}")
        length = 0
        while True:
            line = await reader.readline()
            if not line or line in (b"\r\n", b"\n"):
                break
            name, _, value = line.decode("latin-1").partition(":")
            if name.strip().lower() == "content-length":
                length = int(value.strip())
        folder.mkdir(parents=True, exist_ok=True)
        name = _safe(incoming.request.file_name or "download.bin")
        target = folder / name
        if target.exists():
            target = folder / f"{target.stem} ({secrets.token_hex(2)}){target.suffix}"
        partial = target.with_suffix(target.suffix + ".part")
        with open(partial, "wb") as sink:
            remaining = length
            while remaining:
                chunk = await reader.read(min(CHUNK, remaining))
                if not chunk:
                    break
                sink.write(chunk)
                remaining -= len(chunk)
        partial.replace(target)
        return [target]
    finally:
        writer.close()
        try:
            await writer.wait_closed()
        except (OSError, RuntimeError):
            pass


def _safe(name: str) -> str:
    from .localsend import safe_name

    return safe_name(name)
