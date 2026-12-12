# SPDX-License-Identifier: GPL-2.0-only
"""LocalSend v2 wire format, path safety, and a real HTTPS round trip."""

from __future__ import annotations

import asyncio
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from unidrop.protocols import localsend as ls          # noqa: E402
from unidrop.protocols.base import Peer               # noqa: E402


class WireFormatTest(unittest.TestCase):
    def test_discovery_message_has_the_fields_the_apps_expect(self):
        message = ls.discovery_message("Desk", 53317)
        for key in ("alias", "version", "deviceModel", "deviceType",
                    "fingerprint", "port", "protocol", "download"):
            self.assertIn(key, message)
        self.assertEqual(message["port"], 53317)
        self.assertEqual(message["protocol"], "https")

    def test_our_own_announcement_is_not_a_peer(self):
        message = ls.discovery_message("Desk", 53317)
        self.assertIsNone(ls.peer_from_announcement(message, "127.0.0.1"))

    def test_a_goodbye_is_not_a_peer(self):
        message = ls.discovery_message("Phone", 53317, announce=False)
        self.assertIsNone(ls.peer_from_announcement(message, "10.0.0.5"))

    def test_a_peer_keeps_a_stable_key_across_addresses(self):
        first = {"alias": "Phone", "port": 53317, "fingerprint": "abc", "deviceType": "phone"}
        one = ls.peer_from_announcement(first, "10.0.0.5")
        two = ls.peer_from_announcement(first, "10.0.0.9")
        self.assertEqual(one.key, two.key)
        self.assertEqual(one.key, "localsend:abc")
        self.assertEqual(two.address, "10.0.0.9")

    def test_a_message_without_a_port_is_refused(self):
        self.assertIsNone(ls.peer_from_announcement(
            {"alias": "X", "fingerprint": "f"}, "10.0.0.5"))
        self.assertIsNone(ls.peer_from_announcement(
            {"alias": "X", "port": 0, "fingerprint": "f"}, "10.0.0.5"))

    def test_prepare_payload_maps_file_ids_to_entries(self):
        entries = [{"id": "f0", "fileName": "a.txt", "size": 3,
                    "fileType": "text/plain"}]
        payload = ls.prepare_payload({"alias": "A"}, entries)
        self.assertEqual(list(payload["files"]), ["f0"])
        self.assertEqual(payload["files"]["f0"]["fileName"], "a.txt")
        self.assertNotIn("id", payload["files"]["f0"])


class PathSafetyTest(unittest.TestCase):
    def test_a_traversing_name_cannot_escape_the_folder(self):
        self.assertEqual(ls.safe_name("../../etc/passwd"), "passwd")
        self.assertEqual(ls.safe_name("..\\..\\windows\\system32\\x.dll"), "x.dll")

    def test_an_absolute_name_is_reduced_to_its_last_part(self):
        self.assertEqual(ls.safe_name("/etc/shadow"), "shadow")

    def test_an_empty_name_gets_a_placeholder(self):
        self.assertEqual(ls.safe_name(""), "unnamed")
        self.assertEqual(ls.safe_name(".."), "unnamed")

    def test_a_nul_byte_is_removed(self):
        self.assertEqual(ls.safe_name("a\x00b.txt"), "ab.txt")


class MimeTest(unittest.TestCase):
    def test_known_extensions(self):
        self.assertEqual(ls.mime_type(Path("a.JPG")), "image/jpeg")
        self.assertEqual(ls.mime_type(Path("a.apk")),
                         "application/vnd.android.package-archive")

    def test_unknown_extension_is_binary(self):
        self.assertEqual(ls.mime_type(Path("a.weird")), "application/octet-stream")


class TransferTest(unittest.TestCase):
    """Two instances, real TLS, real files."""

    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)

    def run_transfer(self, name: str, content: bytes):
        async def scenario():
            inbox = self.root / "inbox"
            inbox.mkdir(exist_ok=True)
            sent = self.root / name
            sent.write_bytes(content)
            receiver = ls.LocalSendProtocol(alias="B", folder=inbox, port=0)
            receiver.accept_all = True
            sender = ls.LocalSendProtocol(alias="A", folder=self.root, port=0)
            await sender.start(lambda offer: True, lambda peers: None)
            await receiver.start(lambda offer: True, lambda peers: None)
            try:
                peer = Peer(key="k", name="B", protocol="localsend",
                            address="127.0.0.1", port=receiver.port)
                result = await asyncio.wait_for(sender.send(peer, [sent]), 30)
            finally:
                await sender.stop()
                await receiver.stop()
            return result, inbox / name

        return asyncio.run(scenario())

    def test_a_file_arrives_byte_identical(self):
        content = b"%PDF-1.4\n" + bytes(range(256)) * 200
        result, received = self.run_transfer("doc.pdf", content)
        self.assertTrue(result.ok, result.describe())
        self.assertTrue(received.is_file())
        self.assertEqual(received.read_bytes(), content)

    def test_a_second_file_with_the_same_name_is_not_overwritten(self):
        inbox = self.root / "inbox"
        inbox.mkdir()
        (inbox / "same.txt").write_bytes(b"already here")
        content = b"second one"
        result, _ = self.run_transfer("same.txt", content)
        self.assertTrue(result.ok, result.describe())
        # The existing file keeps its bytes and the new one gets a suffix,
        # which is what LocalSend's own receiver does.
        self.assertEqual((inbox / "same.txt").read_bytes(), b"already here")
        self.assertTrue((inbox / "same (1).txt").is_file())
        self.assertEqual((inbox / "same (1).txt").read_bytes(), content)

    def test_a_receiver_that_declines_answers_403(self):
        async def scenario():
            inbox = self.root / "no"
            inbox.mkdir()
            sent = self.root / "x.bin"
            sent.write_bytes(b"data")
            receiver = ls.LocalSendProtocol(alias="B", folder=inbox, port=0)
            receiver.accept_all = False
            receiver._on_offer = lambda offer: False   # decline everything
            sender = ls.LocalSendProtocol(alias="A", folder=self.root, port=0)
            await sender.start(lambda offer: True, lambda peers: None)
            await receiver.start(lambda offer: False, lambda peers: None)
            try:
                peer = Peer(key="k", name="B", protocol="localsend",
                            address="127.0.0.1", port=receiver.port)
                result = await asyncio.wait_for(sender.send(peer, [sent]), 30)
            finally:
                await sender.stop()
                await receiver.stop()
            return result, list(inbox.iterdir())

        result, files = asyncio.run(scenario())
        self.assertFalse(result.ok)
        self.assertIn("403", result.describe())
        self.assertEqual(files, [], "nothing may be written when declined")


class CertificateTest(unittest.TestCase):
    def test_a_certificate_is_made_once_and_reused(self):
        import ssl

        from unidrop import certs

        with tempfile.TemporaryDirectory() as work:
            directory = Path(work) / "certificates"
            cert, key = certs.ensure(directory)
            self.assertTrue(cert.is_file() and key.is_file())
            again = certs.ensure(directory)
            self.assertEqual((cert, key), again)
            self.assertEqual(key.stat().st_mode & 0o777, 0o600)
            context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            context.load_cert_chain(str(cert), str(key))


if __name__ == "__main__":
    unittest.main()
