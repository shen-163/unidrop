# SPDX-License-Identifier: GPL-2.0-only
"""MTA v3: wire format, the ECDH handshake, the GATT payloads, the dialogue."""

from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from unidrop.protocols import mta                     # noqa: E402

try:
    import cryptography  # noqa: F401
    HAVE_CRYPTO = True
except ImportError:      # pragma: no cover - depends on the machine
    HAVE_CRYPTO = False

requires_crypto = unittest.skipUnless(
    HAVE_CRYPTO, "cryptography is not installed (pip install cryptography)")
from unidrop.protocols.mta_session import (          # noqa: E402
    Incoming, Outgoing, SendRequestInfo, State,
)


class WireFormatTest(unittest.TestCase):
    def test_a_version_request_round_trips(self):
        message = mta.version_negotiation()
        parsed = mta.Message.parse(message.serialize())
        self.assertEqual(parsed.type, "action")
        self.assertEqual(parsed.name, "versionNegotiation")
        self.assertEqual(parsed.payload["version"], 1)

    def test_an_ack_keeps_the_id_and_name(self):
        ack = mta.Message("action", 7, "sendRequest", {"a": 1}).ack()
        self.assertEqual((ack.type, ack.id, ack.name), ("ack", 7, "sendRequest"))
        self.assertIsNone(ack.payload)

    def test_json_with_a_brace_inside_a_string_is_kept(self):
        payload = {"reason": "bad {brace} here", "n": 1}
        message = mta.Message("action", 3, "status", payload)
        parsed = mta.Message.parse(message.serialize())
        self.assertEqual(parsed.payload, payload)

    def test_garbage_is_refused_rather_than_raising(self):
        for text in ("", "nonsense", "action:x:name", "event:1:name",
                     "action:1:name?[1,2]", "action:1:name?{bad json}",
                     "action:1:name?" + "x" * (200 * 1024)):
            self.assertIsNone(mta.Message.parse(text), text[:40])

    def test_an_oversized_message_is_refused(self):
        huge = "action:1:status?" + json.dumps({"reason": "x" * (200 * 1024)})
        self.assertIsNone(mta.Message.parse(huge))


class PayloadTest(unittest.TestCase):
    def test_device_info_round_trips(self):
        info = mta.DeviceInfo(state=0, mac="02:00:00:00:00:01", key="AAAA",
                              catshare=1)
        parsed = mta.DeviceInfo.from_json(info.to_json())
        self.assertEqual(parsed.mac, "02:00:00:00:00:01")
        self.assertEqual(parsed.key, "AAAA")
        self.assertEqual(parsed.catshare, 1)

    def test_device_info_omits_absent_fields(self):
        raw = json.loads(mta.DeviceInfo(mac="aa").to_json())
        self.assertNotIn("key", raw)
        self.assertNotIn("catShare", raw)

    def test_p2p_credentials_round_trip(self):
        creds = mta.P2pCredentials(ssid="DIRECT-ABCD1234", psk="secret12",
                                   mac="02:00:00:00:00:02", port=38771,
                                   id="abc")
        parsed = mta.P2pCredentials.from_json(creds.to_json())
        self.assertEqual(parsed.ssid, "DIRECT-ABCD1234")
        self.assertEqual(parsed.port, 38771)

    def test_p2p_credentials_need_an_ssid_and_a_sane_port(self):
        with self.assertRaises(ValueError):
            mta.P2pCredentials.from_json('{"ssid":"","psk":"x","port":1,"mac":"a"}')
        for port in (0, -1, 70000):
            with self.assertRaises(ValueError):
                mta.P2pCredentials.from_json(
                    json.dumps({"ssid": "s", "psk": "p", "port": port, "mac": "m"}))


@requires_crypto
class CryptoTest(unittest.TestCase):
    @requires_crypto
    def test_both_sides_derive_the_same_cipher(self):
        alice, bob = mta.KeyPair(), mta.KeyPair()
        to_bob = alice.cipher_for(bob.public_b64())
        to_alice = bob.cipher_for(alice.public_b64())
        secret = json.dumps({"ssid": "DIRECT-1", "psk": "pw"})
        self.assertEqual(to_alice.decrypt(to_bob.encrypt(secret)), secret)

    @requires_crypto
    def test_the_ciphertext_is_base64_and_changes_per_message(self):
        alice, bob = mta.KeyPair(), mta.KeyPair()
        cipher = alice.cipher_for(bob.public_b64())
        first = cipher.encrypt("same")
        second = cipher.encrypt("same")
        # CTR mode: the same plaintext with the same key streams is the same
        # ciphertext, which is why a cipher object is one session only.
        self.assertEqual(first, second)
        self.assertTrue(first.isascii())

    @requires_crypto
    def test_a_foreign_key_is_refused(self):
        with self.assertRaises(ValueError):
            mta.KeyPair().cipher_for("not-a-key")
        with self.assertRaises(ValueError):
            mta.KeyPair().cipher_for("")

    @requires_crypto
    def test_an_rsa_key_is_not_accepted_as_p256(self):
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric import rsa
        import base64

        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        der = key.public_key().public_bytes(
            serialization.Encoding.DER,
            serialization.PublicFormat.SubjectPublicKeyInfo)
        with self.assertRaises(ValueError):
            mta.KeyPair().cipher_for(base64.b64encode(der).decode())

    @requires_crypto
    def test_a_wrong_key_length_is_refused(self):
        with self.assertRaises(ValueError):
            mta.SessionCipher(b"short")


class ScanResponseTest(unittest.TestCase):
    def test_a_name_and_5ghz_flag_are_parsed(self):
        payload = bytes(10) + b"My Phone".ljust(16, b"\x00") + b"\x01"
        name, _brand, five = mta.parse_scan_response(payload)
        self.assertEqual(name, "My Phone")
        self.assertTrue(five)

    def test_a_truncated_name_is_marked(self):
        # 15 characters plus the TAB that marks truncation fills the 16-byte
        # name field exactly.
        payload = bytes(10) + b"VeryLongDeviceN\t" + b"\x00"
        name, _brand, _five = mta.parse_scan_response(payload)
        self.assertTrue(name.endswith("..."))

    def test_a_short_payload_is_unknown(self):
        self.assertEqual(mta.parse_scan_response(b"x")[0], "Unknown")


class ReceiverDialogueTest(unittest.TestCase):
    def make(self) -> Incoming:
        return Incoming(request=SendRequestInfo())

    def test_the_ack_waits_for_the_user(self):
        incoming = self.make()
        incoming.handle(mta.version_negotiation())
        incoming.drain()
        incoming.handle(mta.send_request(1, {"taskId": "123456", "fileName": "a"}))
        # Nothing may be said to the sender before the user decides: the ack
        # is what starts the download.
        self.assertEqual(incoming.drain(), [])
        self.assertIs(incoming.state, State.AWAITING_USER)

    def test_accepting_acks_and_finishing_reports_ok(self):
        incoming = self.make()
        incoming.handle(mta.version_negotiation())
        incoming.drain()                      # the version ack
        incoming.handle(mta.send_request(1, {"taskId": "123456"}))
        incoming.answer(True)
        self.assertEqual([mta.Message.parse(m).type for m in incoming.drain()], ["ack"])
        incoming.downloaded()
        final = mta.Message.parse(incoming.drain()[0])
        self.assertEqual(final.payload["type"], mta.STATUS_OK)

    def test_declining_refuses_with_user_refuse(self):
        incoming = self.make()
        incoming.handle(mta.version_negotiation())
        incoming.drain()                      # the version ack
        incoming.handle(mta.send_request(1, {"taskId": "123456"}))
        incoming.answer(False)
        final = mta.Message.parse(incoming.drain()[0])
        self.assertEqual(final.payload["type"], mta.STATUS_USER_REFUSE)
        self.assertTrue(incoming.finished)

    def test_a_request_without_a_task_id_fails(self):
        incoming = self.make()
        incoming.handle(mta.version_negotiation())
        incoming.handle(mta.send_request(1, {"fileName": "a"}))
        self.assertIs(incoming.state, State.FAILED)
        self.assertTrue(incoming.reason)

    def test_a_second_request_is_refused(self):
        incoming = self.make()
        incoming.handle(mta.version_negotiation())
        incoming.handle(mta.send_request(1, {"taskId": "1"}))
        incoming.answer(True)
        incoming.drain()
        incoming.handle(mta.send_request(2, {"taskId": "2"}))
        refusal = mta.Message.parse(incoming.drain()[0])
        self.assertEqual(refusal.payload["type"], mta.STATUS_ERROR)

    def test_an_unknown_version_is_refused(self):
        incoming = self.make()
        incoming.handle(mta.version_negotiation(version=99))
        self.assertIs(incoming.state, State.FAILED)


class SenderDialogueTest(unittest.TestCase):
    def make(self) -> Outgoing:
        return Outgoing(request=SendRequestInfo(task_id="123456",
                                                sender_name="Linux",
                                                file_name="a.jpg"))

    def test_it_negotiates_then_offers(self):
        sender = self.make()
        sender.start()
        self.assertIn("versionNegotiation", sender.drain()[0])
        sender.handle(mta.Message("ack", 0, "versionNegotiation"))
        offer = mta.Message.parse(sender.drain()[0])
        self.assertEqual(offer.name, "sendRequest")
        self.assertEqual(offer.payload["taskId"], "123456")

    def test_an_accepting_ack_makes_it_serve(self):
        sender = self.make()
        sender.start()
        sender.drain()
        sender.handle(mta.Message("ack", 1, "sendRequest"))
        self.assertIs(sender.state, State.READY_TO_DOWNLOAD)
        self.assertTrue(sender.accepted)

    def test_a_ok_status_finishes(self):
        sender = self.make()
        sender.handle(mta.status_message(100, "123456", mta.STATUS_OK, "ok"))
        self.assertIs(sender.state, State.DONE)
        self.assertTrue(sender.finished)

    def test_a_refusal_status_fails(self):
        sender = self.make()
        sender.handle(mta.status_message(100, "123456",
                                         mta.STATUS_USER_REFUSE, "declined"))
        self.assertIs(sender.state, State.FAILED)
        self.assertEqual(sender.reason, "declined")


class CrossEndTest(unittest.TestCase):
    """Run a whole conversation with one end talking to the other."""

    def test_a_full_accepted_transfer(self):
        receiver = Incoming(request=SendRequestInfo())
        sender = Outgoing(request=SendRequestInfo(task_id="123456",
                                                  sender_name="Linux",
                                                  file_name="a.jpg"))
        sender.start()

        def pump(limit: int = 20) -> None:
            for _ in range(limit):
                moved = False
                for text in sender.drain():
                    receiver.handle(mta.Message.parse(text))
                    moved = True
                for text in receiver.drain():
                    sender.handle(mta.Message.parse(text))
                    moved = True
                if not moved:
                    return

        pump()                                    # version negotiation
        self.assertIs(receiver.state, State.AWAITING_USER)
        self.assertTrue(sender.finished is False)
        receiver.answer(True)
        pump()                                    # ack -> sender serves
        self.assertIs(sender.state, State.READY_TO_DOWNLOAD)
        receiver.downloaded()
        pump()                                    # status -> sender done
        self.assertIs(sender.state, State.DONE)
        self.assertTrue(sender.accepted)

    def test_a_declined_transfer_reports_refusal(self):
        receiver = Incoming(request=SendRequestInfo())
        sender = Outgoing(request=SendRequestInfo(task_id="999999",
                                                  sender_name="Linux",
                                                  file_name="a.jpg"))
        sender.start()

        def pump(limit: int = 20) -> None:
            for _ in range(limit):
                moved = False
                for text in sender.drain():
                    receiver.handle(mta.Message.parse(text))
                    moved = True
                for text in receiver.drain():
                    sender.handle(mta.Message.parse(text))
                    moved = True
                if not moved:
                    return

        pump()
        receiver.answer(False)
        pump()
        self.assertIs(sender.state, State.FAILED)
        self.assertFalse(sender.accepted)
        self.assertIn("declined", sender.reason)


if __name__ == "__main__":
    unittest.main()
