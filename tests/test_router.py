# SPDX-License-Identifier: GPL-2.0-only
"""The routing layer: one device list, rules, and a relay between protocols."""

from __future__ import annotations

import asyncio
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from unidrop.protocols.base import Offer, Peer, Protocol, TransferResult  # noqa: E402
from unidrop.router import Router, Rule, merge_peers                  # noqa: E402


class FakeProtocol(Protocol):
    """A protocol that records what the router asked it to do."""

    def __init__(self, name: str, ok: bool = True, why: str = "ready"):
        self.name = name
        self._ok, self._why = ok, why
        self.sent: list[tuple[Peer, list[Path]]] = []
        self.answered: list[tuple[Offer, bool]] = []
        self.started = False
        self.stopped = False
        self._on_peers = lambda peers: None

    def available(self):
        return self._ok, self._why

    async def start(self, on_offer, on_peers):
        if not self._ok:
            raise RuntimeError(self._why)
        self.started = True
        self._on_peers = on_peers

    async def stop(self):
        self.stopped = True

    async def send(self, peer, files, on_progress=None):
        self.sent.append((peer, list(files)))
        return TransferResult(True, saved=list(files))

    async def answer(self, offer, accept):
        self.answered.append((offer, accept))

    def publish(self, peers):
        self._on_peers(peers)


class MergeTest(unittest.TestCase):
    def test_the_same_phone_on_two_protocols_is_one_row(self):
        merged = merge_peers({
            "mta": [Peer("mta:aa", "OnePlus 15T", "mta", "10.0.0.5", 38771)],
            "localsend": [Peer("localsend:bb", "OnePlus 15T", "localsend", "10.0.0.5", 53317)],
        })
        self.assertEqual(len(merged), 1)
        row = next(iter(merged.values()))
        self.assertEqual(sorted(row.detail["via"]), ["localsend", "mta"])

    def test_different_devices_stay_separate(self):
        merged = merge_peers({
            "localsend": [Peer("a", "Phone", "localsend"), Peer("b", "Laptop", "localsend")],
        })
        self.assertEqual(len(merged), 2)

    def test_a_name_match_with_a_different_kind_is_a_different_device(self):
        merged = merge_peers({
            "localsend": [Peer("a", "Tab", "localsend", kind="phone"),
                          Peer("b", "Tab", "localsend", kind="tablet")],
        })
        self.assertEqual(len(merged), 2)

    def test_the_first_address_is_kept_when_one_is_empty(self):
        merged = merge_peers({
            "mta": [Peer("mta:1", "Phone", "mta", "", 0)],
            "localsend": [Peer("ls:1", "Phone", "localsend", "10.0.0.7", 53317)],
        })
        row = next(iter(merged.values()))
        self.assertEqual(row.address, "10.0.0.7")
        self.assertEqual(row.port, 53317)


class RuleTest(unittest.TestCase):
    def offer(self, name="Kitchen Phone", protocol="mta"):
        return Offer(id="1", peer=Peer("k", name, protocol), files=[], protocol=protocol)

    def test_a_wildcard_matches_anything(self):
        self.assertTrue(Rule().accepts(self.offer()))

    def test_a_name_pattern_is_case_insensitive(self):
        self.assertTrue(Rule(match="kitchen*").accepts(self.offer()))
        self.assertFalse(Rule(match="bedroom*").accepts(self.offer()))

    def test_a_rule_can_be_limited_to_one_protocol(self):
        self.assertTrue(Rule(protocol="mta").accepts(self.offer(protocol="mta")))
        self.assertFalse(Rule(protocol="mta").accepts(self.offer(protocol="localsend")))

    def test_a_disabled_rule_matches_nothing(self):
        self.assertFalse(Rule(enabled=False).accepts(self.offer()))


class RouterTest(unittest.TestCase):
    def make(self, *protocols):
        # Snapshot every publication, so "the last one was empty" is testable
        # (a plain extend would swallow an empty list).
        snapshots: list[list[Peer]] = []
        offers: list[Offer] = []
        router = Router(protocols, on_peers=lambda p: snapshots.append(list(p or [])),
                        on_offer=offers.append)
        return router, snapshots, offers

    def test_peer_lists_are_merged_across_protocols(self):
        a = FakeProtocol("mta")
        b = FakeProtocol("localsend")

        async def scenario():
            router, _peers, _offers = self.make(a, b)
            await router.start()
            a.publish([Peer("mta:1", "Phone", "mta")])
            b.publish([Peer("ls:1", "Phone", "localsend")])
            return router.peers()

        peers = asyncio.run(scenario())
        self.assertEqual(len(peers), 1)

    def test_a_protocol_that_cannot_start_does_not_stop_the_others(self):
        healthy = FakeProtocol("localsend")
        broken = FakeProtocol("mta", ok=False, why="no Bluetooth")

        async def scenario():
            router, _peers, _offers = self.make(healthy, broken)
            await router.start()
            return router

        router = asyncio.run(scenario())
        self.assertTrue(healthy.started)
        self.assertIn("mta", router.unavailable)
        self.assertEqual(router.unavailable["mta"], "no Bluetooth")

    def test_find_prefers_the_named_protocol(self):
        router, _peers, _offers = self.make(FakeProtocol("mta"), FakeProtocol("localsend"))
        router._by_protocol["mta"] = [Peer("m:1", "Kitchen", "mta", "1.1.1.1", 1)]
        router._by_protocol["localsend"] = [Peer("l:1", "Kitchen", "localsend", "2.2.2.2", 2)]
        router._merged = merge_peers(router._by_protocol)
        # Without a protocol hint either address is valid; the hint is what
        # makes the choice deterministic.
        self.assertIn(router.find("kitch*").address, ("1.1.1.1", "2.2.2.2"))
        chosen = router.find("kitch*", protocol="localsend")
        self.assertEqual(chosen.protocol, "localsend")
        self.assertEqual(chosen.address, "2.2.2.2")
        chosen_mta = router.find("kitch*", protocol="mta")
        self.assertEqual(chosen_mta.protocol, "mta")
        self.assertEqual(chosen_mta.address, "1.1.1.1")

    def test_an_offer_is_passed_to_the_ui(self):
        router, _peers, offers = self.make(FakeProtocol("mta"))
        offer = Offer("1", Peer("k", "Phone", "mta"), [], "mta")
        router._incoming("mta", offer)
        self.assertEqual(len(offers), 1)

    def test_a_relay_sends_the_files_through_another_protocol(self):
        source = FakeProtocol("mta")
        destination = FakeProtocol("localsend")

        async def scenario():
            router, _peers, _offers = self.make(source, destination)
            await router.start()
            destination.publish([Peer("ls:nas", "NAS", "localsend", "10.0.0.9", 53317)])
            router.rules = [Rule(match="phone*", via="localsend", to="nas")]
            offer = Offer("1", Peer("k", "Phone X", "mta"), [], "mta")
            return await router.relay(offer, [Path("/tmp/a.txt")])

        relayed = asyncio.run(scenario())
        self.assertIsNotNone(relayed)
        self.assertTrue(relayed.result.ok)
        self.assertEqual(relayed.target, "NAS")
        self.assertEqual(len(destination.sent), 1)
        self.assertEqual(source.sent, [])

    def test_a_relay_without_a_destination_does_nothing(self):
        source = FakeProtocol("mta")

        async def scenario():
            router, _peers, _offers = self.make(source)
            await router.start()
            router.rules = [Rule(match="*", via="localsend", to="nothing-matches")]
            return await router.relay(
                Offer("1", Peer("k", "Phone", "mta"), [], "mta"), [Path("/tmp/a")])

        self.assertIsNone(asyncio.run(scenario()))

    def test_stop_clears_the_device_list(self):
        protocol = FakeProtocol("localsend")

        async def scenario():
            router, peers, _offers = self.make(protocol)
            await router.start()
            protocol.publish([Peer("l:1", "Phone", "localsend")])
            await router.stop()
            return router, peers

        router, snapshots = asyncio.run(scenario())
        self.assertTrue(protocol.stopped)
        self.assertEqual(router.peers(), [])
        self.assertEqual(snapshots[-1], [])


if __name__ == "__main__":
    unittest.main()


class CollectPeersTest(unittest.IsolatedAsyncioTestCase):
    """`discover` must not read the device list after the router was stopped.

    Regression test: `stop()` announces an empty list so a UI repaints empty.
    The CLI used to return the callback's last value, i.e. always [].
    """

    async def test_the_snapshot_is_taken_before_stop_clears_the_list(self):
        from unidrop import cli

        class OnePhone(FakeProtocol):
            async def start(self, on_offer, on_peers):
                await super().start(on_offer, on_peers)
                on_peers([Peer(key="mta11:aa", name="Kitchen Phone", protocol="mta")])

        router = Router([OnePhone("mta")])
        peers = await cli.collect_peers(router, 0.05)
        self.assertEqual([peer.name for peer in peers], ["Kitchen Phone"])
        self.assertEqual(router.peers(), [], "stop() should have cleared the list")


class NameMatchingTest(unittest.TestCase):
    """`--to` takes part of a name; rules take part of a name or a glob."""

    def test_a_fragment_of_the_name_is_enough(self):
        from unidrop.router import name_matches

        self.assertTrue(name_matches("Jane's iPhone", "Jane"))
        self.assertTrue(name_matches("Jane's iPhone", "jane's IPHONE"))
        self.assertTrue(name_matches("Kitchen Phone", "kitchen"))

    def test_a_pattern_with_a_wildcard_is_still_a_glob(self):
        from unidrop.router import name_matches

        self.assertTrue(name_matches("Jane's iPhone", "Jane*"))
        self.assertTrue(name_matches("Kitchen Phone", "*Phone"))
        self.assertFalse(name_matches("Kitchen Phone", "Jane*"))

    def test_a_blank_pattern_matches_nothing(self):
        from unidrop.router import name_matches

        self.assertFalse(name_matches("Jane's iPhone", ""))
        self.assertFalse(name_matches("Jane's iPhone", "   "))

    def test_a_rule_can_be_written_as_a_fragment(self):
        offer = Offer("1", Peer("airdrop:x", "Jane's iPhone", "airdrop"), [], "airdrop")
        self.assertTrue(Rule(match="Jane").accepts(offer))
        self.assertFalse(Rule(match="Kitchen").accepts(offer))
