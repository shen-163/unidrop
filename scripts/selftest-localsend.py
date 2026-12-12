#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-only
"""End-to-end LocalSend check: two real instances, real HTTPS, real bytes.

    scripts/selftest-localsend.py

Starts two receivers on loopback, sends a 100 KB file from one to the other,
and compares the received bytes with what was sent. No radio, no root, no
multicast: everything is HTTPS on 127.0.0.1, which is exactly the part of
LocalSend that a Linux port can get wrong.

Exit status 0 means the transfer worked and the file is byte-identical.
"""

from __future__ import annotations

import asyncio
import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from unidrop.protocols.base import Peer                      # noqa: E402
from unidrop.protocols.localsend import LocalSendProtocol   # noqa: E402

SIZE = 100 * 1024


async def run() -> int:
    work = Path(tempfile.mkdtemp(prefix="unidrop-selftest-"))
    inbox_a, inbox_b = work / "a", work / "b"
    inbox_a.mkdir()
    inbox_b.mkdir()
    payload = bytes(range(256)) * (SIZE // 256)
    sent = work / "report.pdf"
    sent.write_bytes(b"%PDF-1.4\n" + payload)

    receiver = LocalSendProtocol(alias="unidrop selftest B", folder=inbox_b, port=0)
    receiver.accept_all = True
    sender = LocalSendProtocol(alias="unidrop selftest A", folder=inbox_a, port=0)
    await sender.start(lambda offer: True, lambda peers: None)
    await receiver.start(lambda offer: True, lambda peers: None)
    try:
        target = Peer(key="localsend:selftest", name=receiver.alias,
                      protocol="localsend", address="127.0.0.1", port=receiver.port)
        result = await asyncio.wait_for(sender.send(target, [sent]), 30)
        got = inbox_b / sent.name
        identical = got.is_file() and got.read_bytes() == sent.read_bytes()
        print(f"sender   {sender.alias} :{sender.port}")
        print(f"receiver {receiver.alias} :{receiver.port}")
        print(f"result   {result.describe()}")
        print(f"received {got.is_file()} ({got.stat().st_size if got.is_file() else 0} "
              f"bytes, sent {sent.stat().st_size})")
        print(f"identical {identical}")
        return 0 if result.ok and identical else 1
    finally:
        await sender.stop()
        await receiver.stop()


if __name__ == "__main__":
    if not os.environ.get("XDG_STATE_HOME"):
        print("note: set XDG_STATE_HOME to a writable directory if $HOME is read-only",
              file=sys.stderr)
    sys.exit(asyncio.run(run()))
