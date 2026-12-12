# SPDX-License-Identifier: GPL-2.0-only
"""The HTTPS half of LocalSend: receiver API and sender.

Kept apart from `localsend.py` (which holds the wire format and the state) so
the protocol can be unit-tested without sockets, and the sockets without
re-testing the format.

Receiver endpoints, exactly the set the LocalSend apps call:

    POST /api/localsend/v2/prepare-upload   -> {"sessionId", "files": {...}}
    POST /api/localsend/v2/upload?...       <- raw bytes
    POST /api/localsend/v2/cancel?sessionId
    GET  /api/localsend/v2/info             -> who we are

The body of an upload is streamed to disk with a byte ceiling, because the
`size` in the prepare request is the sender's claim and nothing enforces it.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import secrets
import ssl
from http import HTTPStatus
from pathlib import Path
from typing import Callable

from .base import Peer, TransferResult

API = "/api/localsend/v2"
CHUNK = 256 * 1024
#: A single file larger than this is refused before writing (sanity, not policy).
MAX_FILE_BYTES = 64 * 1024 * 1024 * 1024


def _ssl_context(cert: Path, key: Path) -> ssl.SSLContext:
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(str(cert), str(key))
    # LocalSend peers are not authenticated by certificate; both sides accept
    # a self-signed one, so no client certificate is requested.
    context.verify_mode = ssl.CERT_NONE
    return context


class LocalSendServer:
    """A minimal asyncio HTTPS server for the receive side."""

    def __init__(self, protocol, reader: asyncio.StreamReader,
                 writer: asyncio.StreamWriter):
        self.protocol = protocol
        self.reader = reader
        self.writer = writer

    # -- construction ------------------------------------------------------
    @classmethod
    async def create(cls, protocol) -> "LocalSendServer":
        from .. import certs, paths

        layout = paths.resolve()
        cert, key = certs.ensure(layout.certificates)
        context = _ssl_context(cert, key)
        server = cls.__new__(cls)
        server.protocol = protocol
        server._connections: set[asyncio.Task] = set()
        server._server = await asyncio.start_server(
            server._handle, host="0.0.0.0", port=protocol.preferred_port,
            ssl=context, reuse_address=True)
        sockets = server._server.sockets or []
        server.port = sockets[0].getsockname()[1] if sockets else protocol.preferred_port
        return server

    @property
    def sockets(self):
        return self._server.sockets if self._server else []

    async def shutdown(self) -> None:
        self._server.close()
        for task in list(self._connections):
            task.cancel()

    async def wait_closed(self) -> None:
        await self._server.wait_closed()

    # -- request handling --------------------------------------------------
    async def _handle(self, reader: asyncio.StreamReader,
                      writer: asyncio.StreamWriter) -> None:
        task = asyncio.current_task()
        self._connections.add(task)
        try:
            await self._dispatch(reader, writer)
        except (asyncio.IncompleteReadError, ConnectionResetError):
            pass
        except Exception:  # noqa: BLE001 - a bad peer must not stop the server
            logging.debug("localsend request failed", exc_info=True)
        finally:
            self._connections.discard(task)
            try:
                writer.close()
                await writer.wait_closed()
            except (OSError, RuntimeError):
                pass

    async def _dispatch(self, reader: asyncio.StreamReader,
                        writer: asyncio.StreamWriter) -> None:
        request_line = await reader.readline()
        if not request_line:
            return
        try:
            method, target, _version = request_line.decode("latin-1").split()
        except ValueError:
            await self._simple(writer, HTTPStatus.BAD_REQUEST, b"bad request")
            return
        headers = await self._read_headers(reader)
        path, _, query = target.partition("?")
        params = {}
        for pair in query.split("&"):
            if "=" in pair:
                key, _, value = pair.partition("=")
                params[key] = value

        address = writer.get_extra_info("peername", ("", 0))[0]
        if path == f"{API}/info" and method == "GET":
            await self._json(writer, HTTPStatus.OK, {
                "alias": self.protocol.alias, "version": "2.1",
                "deviceModel": "Linux", "deviceType": "desktop",
                "fingerprint": __import__("unidrop.protocols.localsend",
                                          fromlist=["fingerprint"]).fingerprint(),
                "port": self.protocol.port, "protocol": "https",
                "download": False,
            })
        elif path == f"{API}/prepare-upload" and method == "POST":
            await self._prepare(reader, writer, headers, address)
        elif path == f"{API}/upload" and method == "POST":
            await self._upload(reader, writer, headers, params)
        elif path == f"{API}/cancel" and method == "POST":
            session_id = params.get("sessionId", "")
            self.protocol.finish_session(session_id)
            await self._simple(writer, HTTPStatus.OK, b"")
        else:
            await self._simple(writer, HTTPStatus.NOT_FOUND, b"not found")

    async def _prepare(self, reader, writer, headers, address) -> None:
        body = await self._body(reader, headers)
        logging.debug("prepare-upload: %d bytes, headers %s", len(body), headers)
        try:
            payload = json.loads(body.decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as error:
            logging.debug("prepare-upload: bad json (%s): %r", error, body[:200])
            await self._simple(writer, HTTPStatus.BAD_REQUEST, b"bad json")
            return
        offer = self.protocol.offer_from_prepare(payload, address)
        # The receiver decides here; the router's callback returns whether the
        # user accepted, and the tokens only exist afterwards.
        accepted = await self.protocol.ask(offer)
        if not accepted:
            await self._simple(writer, HTTPStatus.FORBIDDEN, b"declined")
            return
        tokens = self.protocol.accept_session(offer)
        await self._json(writer, HTTPStatus.OK, {
            "sessionId": offer.id, "files": tokens,
        })

    async def _upload(self, reader, writer, headers, params) -> None:
        session_id = params.get("sessionId", "")
        file_id = params.get("fileId", "")
        token = params.get("token", "")
        session = self.protocol.session(session_id)
        if session is None or session["tokens"].get(file_id) != token:
            await self._simple(writer, HTTPStatus.FORBIDDEN, b"bad session")
            return
        entry = next((item for item in session["offer"].files
                      if item["id"] == file_id), None)
        if entry is None:
            await self._simple(writer, HTTPStatus.BAD_REQUEST, b"unknown file")
            return
        length_header = headers.get("content-length")
        length = int(length_header) if length_header and length_header.isdigit() else None
        if length is not None and length > MAX_FILE_BYTES:
            await self._simple(writer, HTTPStatus.PAYLOAD_TOO_LARGE, b"too large")
            return

        folder = self.protocol.folder
        folder.mkdir(parents=True, exist_ok=True)
        target = _unique(folder, entry["name"])
        partial = target.with_name(target.name + ".part")
        written = 0
        try:
            with open(partial, "wb") as sink:
                while True:
                    if length is not None and written >= length:
                        break
                    want = CHUNK if length is None else min(CHUNK, length - written)
                    chunk = await reader.read(want)
                    if not chunk:
                        break
                    sink.write(chunk)
                    written += len(chunk)
            if length is not None and written != length:
                partial.unlink(missing_ok=True)
                await self._simple(writer, HTTPStatus.BAD_REQUEST, b"short body")
                return
            partial.replace(target)
        except OSError as error:
            partial.unlink(missing_ok=True)
            await self._simple(writer, HTTPStatus.INTERNAL_SERVER_ERROR,
                               str(error).encode())
            return
        session["received"][file_id] = str(target)
        self.protocol.on_file_stored(session, entry, target)
        await self._json(writer, HTTPStatus.OK, {})

    # -- plumbing ----------------------------------------------------------
    async def _read_headers(self, reader) -> dict[str, str]:
        headers = {}
        while True:
            line = await reader.readline()
            if not line or line in (b"\r\n", b"\n"):
                return headers
            try:
                name, _, value = line.decode("latin-1").partition(":")
            except UnicodeDecodeError:
                continue
            headers[name.strip().lower()] = value.strip()

    async def _body(self, reader, headers) -> bytes:
        length = headers.get("content-length")
        if length is None or not length.isdigit():
            return b""
        return await reader.readexactly(int(length))

    async def _json(self, writer, status, payload: dict) -> None:
        body = json.dumps(payload).encode("utf-8")
        await self._simple(writer, status, body,
                           content_type="application/json")

    async def _simple(self, writer, status, body: bytes,
                      content_type: str = "text/plain") -> None:
        head = (f"HTTP/1.1 {status.value} {status.phrase}\r\n"
                f"Content-Type: {content_type}\r\n"
                f"Content-Length: {len(body)}\r\n"
                "Connection: close\r\n\r\n").encode("latin-1")
        writer.write(head + body)
        await writer.drain()


def _unique(folder: Path, name: str) -> Path:
    """Never overwrite: `name.ext`, `name (1).ext`, ..."""
    target = folder / name
    if not target.exists():
        return target
    stem, suffix = target.stem, target.suffix
    for index in range(1, 10000):
        candidate = folder / f"{stem} ({index}){suffix}"
        if not candidate.exists():
            return candidate
    raise OSError(f"too many files named {name}")


# --------------------------------------------------------------------------
# Sender
# --------------------------------------------------------------------------

async def send_files(protocol, peer: Peer, files: list[Path],
                     on_progress: Callable[[int, int], None] | None = None
                     ) -> TransferResult:
    """prepare-upload, then one POST per file, over HTTPS without verification."""
    from .localsend import file_entries, prepare_payload, discovery_message

    context = ssl.create_default_context()
    # The peer's certificate is self-signed by design; LocalSend matches on the
    # fingerprint shown in the UI, not on a CA.
    context.check_hostname = False
    context.verify_mode = ssl.CERT_NONE

    total = sum(path.stat().st_size for path in files)
    sent = 0

    async def connect():
        reader, writer = await asyncio.open_connection(
            peer.address, peer.port, ssl=context, server_hostname=None)
        return reader, writer

    info = discovery_message(protocol.alias, protocol.port)
    info.pop("announce", None)
    body = json.dumps(prepare_payload(info, file_entries(files))).encode("utf-8")

    reader, writer = await connect()
    try:
        await _request(writer, "POST", f"{API}/prepare-upload", body,
                       {"Content-Type": "application/json"})
        status, response = await _response(reader)
        if status != HTTPStatus.OK:
            return TransferResult(False, f"receiver refused ({status.value})")
        try:
            prepared = json.loads(response.decode("utf-8"))
        except ValueError:
            return TransferResult(False, "receiver sent a bad prepare answer")
        session_id = prepared.get("sessionId", "")
        tokens = prepared.get("files") or {}
        if not session_id:
            return TransferResult(False, "no session id")
    finally:
        writer.close()
        try:
            await writer.wait_closed()
        except (OSError, RuntimeError):
            pass

    for entry, path in zip(file_entries(files), files):
        token = tokens.get(entry["id"])
        if not token:
            return TransferResult(False, f"receiver refused {path.name}")
        reader, writer = await connect()
        try:
            await _request(
                writer, "POST",
                f"{API}/upload?sessionId={session_id}&fileId={entry['id']}&token={token}",
                b"", {"Content-Type": "application/octet-stream",
                      "Content-Length": str(entry["size"])},
                streaming=path, progress=lambda done: on_progress(sent + done, total)
                if on_progress else None)
            status, response = await _response(reader)
            if status != HTTPStatus.OK:
                return TransferResult(False, f"upload of {path.name} failed "
                                             f"({status.value})")
        finally:
            writer.close()
            try:
                await writer.wait_closed()
            except (OSError, RuntimeError):
                pass
        sent += entry["size"]
    return TransferResult(True, saved=[path for path in files])


async def _request(writer, method: str, target: str, body: bytes,
                   headers: dict[str, str], streaming: Path | None = None,
                   progress: Callable[[int], None] | None = None) -> None:
    # Every request needs a Content-Length, including the JSON one: without it
    # the server has no body to read and answers 400 (this happened).
    headers = dict(headers)
    if "Content-Length" not in headers:
        headers["Content-Length"] = str(len(body))
    head = [f"{method} {target} HTTP/1.1", f"Host: unidrop", "Connection: close"]
    head += [f"{key}: {value}" for key, value in headers.items()]
    writer.write(("\r\n".join(head) + "\r\n\r\n").encode("latin-1"))
    if streaming is not None:
        done = 0
        with open(streaming, "rb") as source:
            while chunk := source.read(CHUNK):
                writer.write(chunk)
                done += len(chunk)
                if progress:
                    progress(done)
                await writer.drain()
    elif body:
        writer.write(body)
    await writer.drain()


async def _response(reader) -> tuple[HTTPStatus, bytes]:
    line = await reader.readline()
    try:
        _version, code, _phrase = line.decode("latin-1").split(None, 2)
        status = HTTPStatus(int(code))
    except (ValueError, UnicodeDecodeError):
        return HTTPStatus.BAD_GATEWAY, b""
    headers = {}
    while True:
        header = await reader.readline()
        if not header or header in (b"\r\n", b"\n"):
            break
        name, _, value = header.decode("latin-1").partition(":")
        headers[name.strip().lower()] = value.strip()
    length = headers.get("content-length")
    body = await reader.readexactly(int(length)) if length and length.isdigit() else b""
    return status, body
