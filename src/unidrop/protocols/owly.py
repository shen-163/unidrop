# SPDX-License-Identifier: GPL-2.0-only
"""AirDrop, by driving `owly` instead of reimplementing AWDL.

Owly already owns the hard part: it brings up `awdl0`, sends the BLE wake
advert, speaks mDNS/`_airdrop._tcp`, and does the 8770/8771 plist flow on
hardware whose Wi-Fi is not Apple's. Reimplementing that here would duplicate
owly's (formerly OWL's) driver work, which is exactly what this project decided not to do
(see docs/BACKENDS.md).

So this file is an adapter, not a protocol: it speaks owly's documented JSON
CLI (docs/cli-json.md upstream) and translates to the router's vocabulary.

    owly radio up --json                 one lease, kept for the whole session
    owly browse --json --seconds N       {"event":"receiver",...} lines
    owly receive --json --dir DIR        events on stdout, answers on stdin
    owly send --to ID -- FILES...         exit status is the result

The rules that matter for not breaking a long-lived session:

* every child's stdout and stderr is drained by a task, always.  A process
  whose pipe nobody reads blocks as soon as it prints enough — the
  `bluetoothctl` deadlock this project already hit once.
* the radio lease is released last and by SIGINT, which is the signal owly
  documents for its cleanup path (`radio up` restores Wi-Fi on SIGINT/SIGTERM).
* stdout is JSON Lines and stderr is diagnostics; they are never merged, and
  an unparsable line is logged and skipped rather than fatal.
* a session that fails to become ready tears down what it started, so the
  router never holds a half-open lease.
"""

from __future__ import annotations

import asyncio
import collections
import contextlib
import json
import logging
import shutil
import signal
import time
from pathlib import Path
from typing import Callable, Iterable

from .base import Offer, Peer, Protocol, TransferResult

#: How long a receiver that never says `ready` is given before it is a failure.
READY_TIMEOUT = 20.0
#: owly's own approval window is 15 s; answers after that are refused by owly.
#: Offers are dropped from `_pending` on `withdrawn` so a late answer is a
#: logged no-op instead of a write into a closed pipe.
DEFAULT_BROWSE_SECONDS = 10
#: A peer not seen for this long is dropped from the list.
PEER_TTL = 60.0
#: Keep a bounded stderr tail for error messages; never let it grow.
TAIL = 20


class _Child:
    """A subprocess plus its two pipes, drained exactly once each."""

    def __init__(self, name: str, process: asyncio.subprocess.Process):
        self.name = name
        self.process = process
        self.tail: collections.deque[str] = collections.deque(maxlen=TAIL)
        self._stderr_task: asyncio.Task | None = None
        self._closed = False
        if process.stderr is not None:
            self._stderr_task = asyncio.create_task(self._drain_stderr())

    async def _drain_stderr(self) -> None:
        assert self.process.stderr is not None
        while True:
            line = await self.process.stderr.readline()
            if not line:
                return
            text = line.decode("utf-8", "replace").rstrip()
            if text:
                self.tail.append(text)
                logging.debug("owly %s stderr: %s", self.name, text)

    def why(self) -> str:
        return " / ".join(self.tail) or f"exit {self.process.returncode}"

    async def readline(self, timeout: float | None = None) -> bytes:
        assert self.process.stdout is not None
        if timeout is None:
            return await self.process.stdout.readline()
        return await asyncio.wait_for(self.process.stdout.readline(), timeout)

    async def write_line(self, payload: dict) -> bool:
        stdin = self.process.stdin
        if stdin is None or stdin.is_closing():
            return False
        try:
            stdin.write((json.dumps(payload) + "\n").encode())
            await stdin.drain()
        except (BrokenPipeError, ConnectionResetError):
            return False
        return True

    async def close(self) -> None:
        """Stop the child the way it documents, then make sure it is gone.

        `wait()` only completes once the stdout pipe is drained *and* the
        process has exited, so this is safe to call while the reader that owns
        stdout is still running: that reader reaches EOF and the wait returns.
        Calling it from a task that is itself being cancelled would leave the
        pipe unread instead, which is why `stop()` signals children before it
        cancels anybody.
        """
        if self._closed:
            return
        self._closed = True
        if self.process.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                self.process.send_signal(signal.SIGINT)
            try:
                await asyncio.wait_for(self.process.wait(), 5.0)
            except asyncio.TimeoutError:
                logging.debug("owly %s ignored SIGINT, killing", self.name)
                with contextlib.suppress(ProcessLookupError):
                    self.process.kill()
                with contextlib.suppress(asyncio.TimeoutError):
                    await asyncio.wait_for(self.process.wait(), 5.0)
        if self.process.stdin is not None and not self.process.stdin.is_closing():
            with contextlib.suppress(OSError):
                self.process.stdin.close()
        if self._stderr_task is not None:
            self._stderr_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self._stderr_task


def parse_endpoint(text: str) -> tuple[str, int]:
    """`[fe80::1%4]:8770` -> `("fe80::1%4", 8770)`; `""` stays empty."""
    text = (text or "").strip()
    if text.startswith("["):
        host, _, rest = text[1:].partition("]")
        port = rest.lstrip(":")
        return host, int(port) if port.isdigit() else 0
    host, _, port = text.rpartition(":")
    if host and port.isdigit():
        return host, int(port)
    return text, 0


def peer_from_receiver(event: dict) -> Peer | None:
    """One `browse --json` line -> one peer. Unknown shapes are dropped."""
    identifier = str(event.get("id") or "").strip()
    if not identifier:
        return None
    address, port = parse_endpoint(str(event.get("address") or ""))
    name = str(event.get("name") or "").strip() or identifier
    return Peer(key=f"airdrop:{identifier}", name=name, protocol="airdrop",
                address=address, port=port, kind="phone",
                detail={"airdrop_id": identifier})


class OwlyProtocol(Protocol):
    """AirDrop through owly's JSON CLI."""

    name = "airdrop"

    def __init__(self, alias: str = "", folder: Path | str = ".",
                 binary: str = "owly", interface: str = "awdl0",
                 browse_seconds: int = DEFAULT_BROWSE_SECONDS,
                 send_seconds: int = 30, port: int = 8771,
                 on_log: Callable[[str], None] | None = None,
                 on_received: Callable[[list[Path]], None] | None = None):
        self.alias = alias
        self.folder = Path(folder)
        self.binary = binary
        self.interface = interface
        self.browse_seconds = max(1, int(browse_seconds))
        self.send_seconds = max(1, int(send_seconds))
        self.port = port
        self.on_log = on_log or (lambda line: logging.info("%s", line))
        self.on_received = on_received or (
            lambda saved: logging.info("airdrop: saved %s", ", ".join(map(str, saved))))
        self.received: list[Path] = []
        #: Every child ever spawned, in order, so a test (or a leak hunt) can
        #: assert that each one was actually reaped.
        self.spawned: list[_Child] = []
        self._radio: _Child | None = None
        self._receiver: _Child | None = None
        self._tasks: list[asyncio.Task] = []
        self._peer_objects: dict[str, Peer] = {}
        self._seen: dict[str, float] = {}
        self._pending: dict[int, Offer] = {}
        self._on_offer: Callable[[Offer], None] = lambda offer: None
        self._on_peers: Callable[[list[Peer]], None] = lambda peers: None
        self._running = False
        self._ready = asyncio.Event()

    # -- availability ------------------------------------------------------
    def _path(self) -> str | None:
        return shutil.which(self.binary)

    def available(self) -> tuple[bool, str]:
        path = self._path()
        if path is None:
            return False, ("owly is not installed — https://github.com/t4t5/owly "
                           "(it owns the AWDL radio, this adapter only drives it)")
        # awdl0 only exists while a radio lease is held, so its absence here is
        # not a reason to refuse: `radio up` is what creates it.
        return True, f"{path} (radio lease: owly radio up)"

    # -- process plumbing --------------------------------------------------
    async def _spawn(self, label: str, args: Iterable[str], *,
                     stdin: bool = False) -> _Child:
        path = self._path()
        if path is None:
            raise RuntimeError("owly disappeared from PATH")
        argv = [path, *args]
        logging.debug("owly %s: %s", label, " ".join(argv[1:]))
        process = await asyncio.create_subprocess_exec(
            *argv,
            stdin=asyncio.subprocess.PIPE if stdin else asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
        child = _Child(label, process)
        self.spawned.append(child)
        return child

    async def _await_event(self, child: _Child, wanted: str,
                           timeout: float) -> dict | None:
        """Read until `wanted` arrives; None means the child never sent it."""
        deadline = asyncio.get_running_loop().time() + timeout
        while True:
            left = deadline - asyncio.get_running_loop().time()
            if left <= 0:
                return None
            try:
                line = await child.readline(left)
            except asyncio.TimeoutError:
                return None
            if not line:
                return None
            event = self._decode(child, line)
            if event is not None and event.get("event") == wanted:
                return event

    @staticmethod
    def _decode(child: _Child, line: bytes) -> dict | None:
        text = line.decode("utf-8", "replace").strip()
        if not text:
            return None
        try:
            event = json.loads(text)
        except ValueError:
            # owly prints diagnostics on stderr, so this is not expected; a
            # broken line must not end a transfer that is otherwise fine.
            logging.debug("owly %s: not JSON: %r", child.name, text[:200])
            return None
        return event if isinstance(event, dict) else None

    # -- lifecycle ---------------------------------------------------------
    async def start(self, on_offer: Callable[[Offer], None],
                    on_peers: Callable[[list[Peer]], None]) -> None:
        self._on_offer = on_offer
        self._on_peers = on_peers
        self._running = True
        self._ready.clear()
        try:
            await self._start_radio()
            await self._start_receiver()
        except BaseException:
            await self.stop()
            raise
        self._tasks.append(asyncio.create_task(self._browse_loop()))
        self._tasks.append(asyncio.create_task(self._prune_loop()))

    async def _start_radio(self) -> None:
        radio = await self._spawn("radio", ["radio", "up", "--json"])
        self._radio = radio
        ready = await self._await_event(radio, "ready", READY_TIMEOUT)
        if ready is None:
            raise RuntimeError(f"owly radio up did not report ready: {radio.why()}")
        # `radio up` keeps running to hold the lease; nothing further is read
        # from it today, but the pipe stays drained in case it prints.
        self._tasks.append(asyncio.create_task(self._discard(radio)))
        self.on_log("airdrop: radio up, lease held")

    async def _discard(self, child: _Child) -> None:
        """Drain a child we do not parse, so it can never block on its pipe."""
        while True:
            try:
                line = await child.readline()
            except (asyncio.CancelledError, Exception):
                return
            if not line:
                return

    async def _start_receiver(self) -> None:
        self.folder.mkdir(parents=True, exist_ok=True)
        args = ["receive", "--json", "--dir", str(self.folder),
                "--iface", self.interface, "--port", str(self.port)]
        if self.alias.strip():
            args += ["--name", self.alias.strip()]
        receiver = await self._spawn("receive", args, stdin=True)
        self._receiver = receiver
        task = asyncio.create_task(self._consume_receiver(receiver))
        self._tasks.append(task)
        try:
            await asyncio.wait_for(self._ready.wait(), READY_TIMEOUT)
        except asyncio.TimeoutError:
            raise RuntimeError(
                f"owly receive did not report ready: {receiver.why()}") from None
        self.on_log(f"airdrop: receiving into {self.folder} as "
                    f"{self.alias or 'hostname'}")

    async def _consume_receiver(self, child: _Child) -> None:
        while True:
            try:
                line = await child.readline()
            except asyncio.CancelledError:
                return
            except Exception:  # noqa: BLE001 - the loop must survive a bad read
                logging.debug("owly receive: read failed", exc_info=True)
                return
            if not line:
                if self._running:
                    self.on_log(f"airdrop: receiver exited ({child.why()})")
                return
            event = self._decode(child, line)
            if event is not None:
                self._handle_receiver_event(event)

    def _handle_receiver_event(self, event: dict) -> None:
        kind = event.get("event")
        if kind == "ready":
            self._ready.set()
            return
        if kind == "request":
            self._on_request(event)
            return
        if kind == "withdrawn":
            identifier = event.get("id")
            if self._pending.pop(identifier, None) is not None:
                self.on_log(f"airdrop: sender withdrew request {identifier}")
            return
        if kind == "received":
            saved = [Path(item) for item in event.get("paths") or []]
            self.received.extend(saved)
            self.on_log(f"airdrop: received {len(saved)} file(s)")
            self.on_received(saved)
            return
        if kind == "urls":
            # Owly never opens these, and neither do we.
            self.on_log(f"airdrop: link(s) {', '.join(event.get('urls') or [])}")
            return
        if kind == "failed":
            self.on_log(f"airdrop: transfer failed: {event.get('reason') or 'unknown'}")
            return
        logging.debug("owly receive: unfamiliar event %r", kind)

    def _on_request(self, event: dict) -> None:
        raw_id = event.get("id")
        if not isinstance(raw_id, int):
            logging.debug("owly receive: request without a numeric id: %r", event)
            return
        items = [str(item) for item in event.get("items") or []]
        sender = str(event.get("sender") or "").strip() or "Apple device"
        peer = Peer(key=f"airdrop:{sender}", name=sender, protocol="airdrop",
                    kind="phone", detail={"airdrop_request": raw_id})
        offer = Offer(id=f"airdrop-{raw_id}", peer=peer, protocol="airdrop",
                      files=[{"name": item} for item in items], token=raw_id)
        self._pending[raw_id] = offer
        self.on_log(f"airdrop: {sender} offers {len(items)} item(s)")
        self._on_offer(offer)

    async def stop(self) -> None:
        self._running = False
        self._pending.clear()
        # Children first, while their reader tasks are still alive. Signalling
        # and waiting here is what lets those readers reach EOF and drain the
        # pipes; cancelling them first would leave a child that cannot be
        # reaped, which is the leak this project already hit with bluetoothctl.
        # Receiver first: closing its stdin is an EOF, which owly documents as
        # declining whatever is unanswered. The lease goes back last.
        for child in (self._receiver, self._radio):
            if child is not None:
                await child.close()
        self._receiver = self._radio = None
        for task in self._tasks:
            task.cancel()
        for task in self._tasks:
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
        self._tasks.clear()
        self._peer_objects.clear()
        self._seen.clear()
        self._ready.clear()
        self._on_peers([])

    # -- discovery ---------------------------------------------------------
    async def _browse_loop(self) -> None:
        backoff = 2.0
        while self._running:
            child = None
            try:
                args = ["browse", "--json", "--seconds", str(self.browse_seconds),
                        "--iface", self.interface]
                child = await self._spawn("browse", args)
                await self._consume_browse(child)
                backoff = 2.0
            except asyncio.CancelledError:
                raise
            except Exception as error:  # noqa: BLE001 - discovery is best effort
                self.on_log(f"airdrop: browse failed ({error})")
            finally:
                if child is not None:
                    await child.close()
            if not self._running:
                return
            await asyncio.sleep(backoff)
            backoff = min(backoff * 2, 30.0)

    async def _consume_browse(self, child: _Child) -> None:
        while True:
            line = await child.readline()
            if not line:
                return
            event = self._decode(child, line)
            if event is None or event.get("event") != "receiver":
                continue
            peer = peer_from_receiver(event)
            if peer is None:
                continue
            self._peer_objects[peer.key] = peer
            self._seen[peer.key] = time.monotonic()
            self._publish()

    def _publish(self) -> None:
        self._on_peers(sorted(self._peer_objects.values(), key=lambda peer: peer.name))

    async def _prune_loop(self) -> None:
        while self._running:
            await asyncio.sleep(5.0)
            now = time.monotonic()
            gone = [key for key, seen in self._seen.items() if now - seen > PEER_TTL]
            if not gone:
                continue
            for key in gone:
                self._seen.pop(key, None)
                self._peer_objects.pop(key, None)
            self._publish()

    # -- offers ------------------------------------------------------------
    async def answer(self, offer: Offer, accept: bool) -> None:
        identifier = offer.token if isinstance(offer.token, int) else None
        if identifier is None or self._pending.pop(identifier, None) is None:
            self.on_log(f"airdrop: request {offer.id} is no longer pending")
            return
        if self._receiver is None:
            self.on_log("airdrop: receiver is gone, cannot answer")
            return
        wrote = await self._receiver.write_line({"id": identifier, "accept": bool(accept)})
        if not wrote:
            self.on_log("airdrop: the receiver stopped before the answer was sent")
            return
        self.on_log(f"airdrop: {'accepted' if accept else 'declined'} request {identifier}")

    # -- sending -----------------------------------------------------------
    async def send(self, peer: Peer, files: list[Path],
                   on_progress: Callable[[int, int], None] | None = None) -> TransferResult:
        target = str(peer.detail.get("airdrop_id") or peer.key or "").strip()
        if target.startswith("airdrop:"):
            target = target[len("airdrop:"):]
        if not target:
            return TransferResult(False, "no AirDrop identifier for this device")
        missing = [str(path) for path in files if not path.is_file()]
        if missing:
            return TransferResult(False, "not a file: " + ", ".join(missing))
        args = ["send", "--to", target, "--iface", self.interface,
                "--seconds", str(self.send_seconds)]
        if self.alias.strip():
            args += ["--name", self.alias.strip()]
        args += ["--", *[str(path) for path in files]]
        try:
            child = await self._spawn("send", args)
        except Exception as error:  # noqa: BLE001
            return TransferResult(False, f"{type(error).__name__}: {error}")
        try:
            stdout_task = asyncio.create_task(self._discard(child))
            await child.process.wait()
            stdout_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await stdout_task
        finally:
            await child.close()
        if child.process.returncode == 0:
            # owly has no JSON progress for `send`, so the honest report is the
            # receiver's word; we only know the command finished cleanly.
            if on_progress is not None:
                total = sum(path.stat().st_size for path in files if path.exists())
                on_progress(total, total)
            return TransferResult(True, f"sent {len(files)} file(s) via owly")
        return TransferResult(False, f"owly send failed: {child.why()}")
