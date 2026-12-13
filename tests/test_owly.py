# SPDX-License-Identifier: GPL-2.0-only
"""The AirDrop adapter, driven against a fake `owly` that speaks its JSON CLI.

No radio, no phone, no owly build: the adapter's whole contract is "spawn the
documented commands, parse JSON Lines, write answers to stdin". A stand-in
binary is enough to test that contract, and it is the only way to test the
paths that need a live radio otherwise.
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from fake_owly import FAKE                        # noqa: E402
from unidrop.protocols.base import Offer          # noqa: E402
from unidrop.protocols.owly import (OwlyProtocol,  # noqa: E402
                                    parse_endpoint, peer_from_receiver)

class FakeOwly(unittest.IsolatedAsyncioTestCase):
    """Base class: one fake binary, one log file, one clean environment."""

    MODE = "ok"

    async def asyncSetUp(self) -> None:
        self.dir = Path(tempfile.mkdtemp(prefix="unidrop-owly-"))
        self.addCleanup(self._cleanup)
        self.log = self.dir / "owly.log"
        self.log.write_text("")
        binary = self.dir / "owly"
        binary.write_text(FAKE.format(python=sys.executable))
        binary.chmod(0o755)
        self.binary = str(binary)
        self.received: list[Path] = []
        self.protocol = OwlyProtocol(alias="Test Desk", folder=self.dir / "inbox",
                                     binary=self.binary, browse_seconds=1,
                                     on_log=lambda line: None,
                                     on_received=self.received.extend)
        self._env = dict(os.environ)
        os.environ["FAKE_OWLY_LOG"] = str(self.log)
        os.environ["FAKE_OWLY_MODE"] = self.MODE
        self.addAsyncCleanup(self.protocol.stop)
        self.addCleanup(self._restore_env)

    def _restore_env(self) -> None:
        os.environ.clear()
        os.environ.update(self._env)

    def _cleanup(self) -> None:
        import shutil
        shutil.rmtree(self.dir, ignore_errors=True)

    # -- helpers -----------------------------------------------------------
    def events(self, kind: str | None = None) -> list[dict]:
        entries = []
        for line in self.log.read_text().splitlines():
            try:
                entry = json.loads(line)
            except ValueError:
                continue
            if kind is None or entry["kind"] == kind:
                entries.append(entry["payload"])
        return entries

    async def wait_for(self, kind: str, timeout: float = 15.0) -> dict:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        while loop.time() < deadline:
            found = self.events(kind)
            if found:
                return found[0]
            await asyncio.sleep(0.02)
        raise AssertionError(f"fake owly never logged {kind!r}: {self.events()}")

    async def wait_for_argv(self, prefix: list[str], timeout: float = 15.0) -> list[str]:
        """Wait for one command, not for *any* command: radio and browse both
        log argv, and the radio's line arrives first."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        while loop.time() < deadline:
            for argv in self.events("argv"):
                if argv[:len(prefix)] == prefix:
                    return argv
            await asyncio.sleep(0.02)
        raise AssertionError(f"fake owly never ran {prefix!r}: {self.events('argv')}")

    async def start(self) -> tuple[list[Offer], list[list]]:
        offers: list[Offer] = []
        published: list[list] = []
        await self.protocol.start(offers.append, lambda peers: published.append(peers))
        return offers, published

    async def wait_for_offer(self, offers: list[Offer], timeout: float = 10.0) -> Offer:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        while loop.time() < deadline:
            if offers:
                return offers[0]
            await asyncio.sleep(0.02)
        raise AssertionError("no offer reached the router")


class EndpointParsingTest(unittest.TestCase):
    def test_scoped_ipv6_endpoint(self):
        self.assertEqual(parse_endpoint("[fe80::1%4]:8770"), ("fe80::1%4", 8770))

    def test_plain_host_and_port(self):
        self.assertEqual(parse_endpoint("10.0.0.5:8770"), ("10.0.0.5", 8770))

    def test_no_port_is_not_an_error(self):
        self.assertEqual(parse_endpoint("fe80::1%4"), ("fe80::1%4", 0))
        self.assertEqual(parse_endpoint(""), ("", 0))

    def test_receiver_becomes_a_peer_that_keeps_the_owly_id(self):
        peer = peer_from_receiver({"event": "receiver", "id": "aaaa1111",
                                   "name": "Jane's iPhone",
                                   "address": "[fe80::1%4]:8770"})
        self.assertEqual(peer.name, "Jane's iPhone")
        self.assertEqual(peer.protocol, "airdrop")
        self.assertEqual(peer.address, "fe80::1%4")
        self.assertEqual(peer.port, 8770)
        # The id, not the name, is what `owly send --to` takes.
        self.assertEqual(peer.detail["airdrop_id"], "aaaa1111")
        self.assertEqual(peer.key, "airdrop:aaaa1111")

    def test_a_receiver_without_an_id_is_dropped(self):
        self.assertIsNone(peer_from_receiver({"event": "receiver", "name": "x"}))


class AvailabilityTest(unittest.IsolatedAsyncioTestCase):
    async def test_missing_owly_is_reported_with_the_upstream_url(self):
        protocol = OwlyProtocol(binary="owly-does-not-exist")
        ok, why = protocol.available()
        self.assertFalse(ok)
        self.assertIn("github.com/t4t5/owly", why)

    async def test_installed_owly_is_available(self):
        with tempfile.TemporaryDirectory() as folder:
            binary = Path(folder) / "owly"
            binary.write_text("#!/bin/sh\nexit 0\n")
            binary.chmod(0o755)
            ok, why = OwlyProtocol(binary=str(binary)).available()
        self.assertTrue(ok)
        self.assertIn("owly radio up", why)


class DiscoveryTest(FakeOwly):
    async def test_browse_peers_reach_the_router(self):
        _, published = await self.start()
        loop = asyncio.get_running_loop()
        deadline = loop.time() + 15
        while loop.time() < deadline and not any(len(p) >= 2 for p in published):
            await asyncio.sleep(0.02)
        names = {peer.name for batch in published for peer in batch}
        self.assertEqual(names, {"Jane's iPhone", "Kitchen iPad"})

    async def test_the_broken_line_and_the_id_less_event_do_not_hide_the_peers(self):
        # The fake emits one non-JSON line and one receiver without an id after
        # the two good ones; if either were fatal the list would be short.
        _, published = await self.start()
        loop = asyncio.get_running_loop()
        deadline = loop.time() + 15
        while loop.time() < deadline and not any(len(p) >= 2 for p in published):
            await asyncio.sleep(0.02)
        self.assertTrue(published)
        self.assertEqual(len(published[-1]), 2)

    async def test_browse_is_asked_for_the_configured_interface_and_window(self):
        await self.start()
        browse = await self.wait_for_argv(["browse"])
        self.assertEqual(browse[browse.index("--iface") + 1], "awdl0")
        self.assertEqual(browse[browse.index("--seconds") + 1], "1")
        self.assertIn("--json", browse)


class OfferTest(FakeOwly):
    async def test_a_request_becomes_an_offer_the_router_can_show(self):
        offers, _ = await self.start()
        offer = await self.wait_for_offer(offers)
        self.assertEqual(offer.protocol, "airdrop")
        self.assertEqual(offer.peer.name, "Jane's iPhone")
        self.assertEqual([item["name"] for item in offer.files],
                         ["photo.jpg", "notes.txt"])
        self.assertEqual(offer.token, 7)

    async def test_accepting_writes_the_answer_and_reports_the_saved_file(self):
        offers, _ = await self.start()
        offer = await self.wait_for_offer(offers)
        await self.protocol.answer(offer, True)
        answer = await self.wait_for("answer")
        self.assertEqual(answer, {"id": 7, "accept": True})
        loop = asyncio.get_running_loop()
        deadline = loop.time() + 10
        while loop.time() < deadline and not self.received:
            await asyncio.sleep(0.02)
        self.assertEqual(self.received, [self.dir / "inbox" / "photo.jpg"])

    async def test_declining_writes_false_and_saves_nothing(self):
        offers, _ = await self.start()
        offer = await self.wait_for_offer(offers)
        await self.protocol.answer(offer, False)
        answer = await self.wait_for("answer")
        self.assertEqual(answer, {"id": 7, "accept": False})
        await asyncio.sleep(0.2)
        self.assertEqual(self.received, [])


class WithdrawModeTest(FakeOwly):
    """The sender pulled the request back before the user answered."""

    MODE = "withdraw"

    async def test_answer_is_a_no_op_once_the_sender_withdrew(self):
        offers, _ = await self.start()
        offer = await self.wait_for_offer(offers)
        loop = asyncio.get_running_loop()
        deadline = loop.time() + 10
        while loop.time() < deadline and 7 in self.protocol._pending:
            await asyncio.sleep(0.02)
        self.assertNotIn(7, self.protocol._pending, "the withdrawal was ignored")
        await self.protocol.answer(offer, True)
        await asyncio.sleep(0.2)
        self.assertEqual(self.events("answer"), [],
                         "an answer was written for a withdrawn request")


class SendTest(FakeOwly):
    async def test_send_uses_the_id_not_the_name(self):
        await self.start()
        from unidrop.protocols.base import Peer

        peer = Peer(key="airdrop:aaaa1111", name="Jane's iPhone",
                    protocol="airdrop", detail={"airdrop_id": "aaaa1111"})
        target = self.dir / "payload.bin"
        target.write_bytes(b"x" * 1024)
        result = await self.protocol.send(peer, [target])
        self.assertTrue(result.ok, result.detail)
        sent = await self.wait_for("sent")
        self.assertEqual(sent["to"], "aaaa1111")
        self.assertEqual(sent["files"], [str(target)])

    async def test_send_without_a_target_is_refused_before_spawning(self):
        from unidrop.protocols.base import Peer

        result = await self.protocol.send(Peer(key="", name="?", protocol="airdrop"), [])
        self.assertFalse(result.ok)
        self.assertIn("identifier", result.detail)

    async def test_send_refuses_a_file_that_is_not_there(self):
        from unidrop.protocols.base import Peer

        result = await self.protocol.send(
            Peer(key="airdrop:x", name="x", protocol="airdrop",
                 detail={"airdrop_id": "x"}), [self.dir / "nope.bin"])
        self.assertFalse(result.ok)
        self.assertIn("not a file", result.detail)
        self.assertEqual(self.events("sent"), [])


class SendFailureTest(FakeOwly):
    MODE = "send-fails"

    async def test_a_failed_send_reports_owlys_stderr(self):
        from unidrop.protocols.base import Peer

        peer = Peer(key="airdrop:aaaa1111", name="Jane's iPhone",
                    protocol="airdrop", detail={"airdrop_id": "aaaa1111"})
        target = self.dir / "payload.bin"
        target.write_bytes(b"x")
        result = await self.protocol.send(peer, [target])
        self.assertFalse(result.ok)
        self.assertIn("no receiver answered", result.detail)


class RadioFailureTest(FakeOwly):
    MODE = "radio-fails"

    async def test_start_fails_loudly_and_leaves_nothing_behind(self):
        with self.assertRaises(RuntimeError) as caught:
            await self.protocol.start(lambda offer: None, lambda peers: None)
        self.assertIn("radio up", str(caught.exception))
        self.assertIn("cannot open awdl0", str(caught.exception))
        self.assertIsNone(self.protocol._radio)
        self.assertIsNone(self.protocol._receiver)
        self.assertEqual(self.protocol._tasks, [])


class LeakTest(FakeOwly):
    """Every child must be reaped, even when the session ends mid-browse.

    Regression test: `stop()` used to cancel the reader tasks first, which left
    unread bytes in the browse child's pipe. `wait()` only resolves once that
    pipe is drained, so the child was killed but never reaped, and asyncio
    complained at loop close. The fix is ordering: signal the children while
    their readers are still alive, then cancel the readers.
    """

    async def test_stopping_immediately_after_start_reaps_every_child(self):
        await self.start()
        await self.protocol.stop()
        self.assertTrue(self.protocol.spawned, "nothing was spawned to check")
        running = [child.name for child in self.protocol.spawned
                   if child.process.returncode is None]
        self.assertEqual(running, [], f"children left running: {running}")
        others = [task for task in asyncio.all_tasks()
                  if task is not asyncio.current_task() and not task.done()]
        self.assertEqual(others, [], "the adapter left tasks behind")

    async def test_stopping_during_a_browse_does_not_leave_a_socket(self):
        await self.start()
        await self.wait_for_argv(["browse"])
        await self.protocol.stop()
        for child in self.protocol.spawned:
            self.assertIsNotNone(child.process.returncode,
                                 f"{child.name} was not reaped")


class LifecycleTest(FakeOwly):
    async def test_stop_releases_the_lease_with_sigint_and_is_idempotent(self):
        await self.start()
        await self.wait_for_argv(["radio", "up"])
        await self.protocol.stop()
        signals = self.events("radio-signal")
        self.assertTrue(signals, "the radio lease was never released")
        self.assertEqual(signals[0], 2, "SIGINT is owly's documented cleanup signal")
        await self.protocol.stop()  # must not raise on a second call

    async def test_the_receiver_is_started_with_the_configured_folder(self):
        await self.start()
        receive = await self.wait_for_argv(["receive"])
        self.assertEqual(receive[receive.index("--dir") + 1], str(self.dir / "inbox"))
        self.assertIn("--json", receive)
        self.assertEqual(receive[receive.index("--port") + 1], "8771")
