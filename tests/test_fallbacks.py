# SPDX-License-Identifier: GPL-2.0-only
"""The system-only paths: what happens when a package is not installed.

unidrop is supposed to run on a distribution Python with nothing added, so
the fallbacks are part of the contract, not a nicety. Each test here hides an
optional module and checks the program still works (or refuses with a reason).
"""

from __future__ import annotations

import asyncio
import importlib.abc
import shutil
import subprocess
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
ENV = {
    "XDG_CONFIG_HOME": "/tmp/unidrop-fallback/config",
    "XDG_STATE_HOME": "/tmp/unidrop-fallback/state",
    "XDG_CACHE_HOME": "/tmp/unidrop-fallback/cache",
    "XDG_DOWNLOAD_DIR": "/tmp/unidrop-fallback/downloads",
    "PATH": "/usr/bin:/bin",
}


def run_without_cryptography(script: str) -> subprocess.CompletedProcess:
    """Run `script` in a fresh interpreter where cryptography cannot import."""
    hidden = textwrap.dedent('''
        import importlib.abc
        import sys

        class Blocker(importlib.abc.MetaPathFinder):
            def find_spec(self, name, path=None, target=None):
                if name == "cryptography" or name.startswith("cryptography."):
                    raise ImportError("hidden for this test")
                return None

        sys.meta_path.insert(0, Blocker())
        sys.path.insert(0, "src")
    ''')
    return subprocess.run([sys.executable, "-c", hidden + textwrap.dedent(script)],
                          capture_output=True, text=True, env=ENV, timeout=180,
                          cwd=str(ROOT))


class CertificateFallbackTest(unittest.TestCase):
    def test_openssl_makes_the_certificate_when_cryptography_is_absent(self):
        if shutil.which("openssl") is None:
            self.skipTest("no openssl on this machine")
        done = run_without_cryptography('''
            import tempfile
            from pathlib import Path
            from unidrop import certs

            directory = Path(tempfile.mkdtemp())
            cert, key = certs.ensure(directory)
            import ssl
            context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            context.load_cert_chain(str(cert), str(key))
            print("ok", cert.is_file(), key.is_file())
        ''')
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn("ok True True", done.stdout)

    def test_a_local_send_transfer_works_without_cryptography(self):
        done = run_without_cryptography('''
            import asyncio, tempfile
            from pathlib import Path
            from unidrop.protocols.localsend import LocalSendProtocol
            from unidrop.protocols.base import Peer

            async def main():
                work = Path(tempfile.mkdtemp())
                inbox = work / "in"; inbox.mkdir()
                sent = work / "x.bin"; sent.write_bytes(b"payload" * 1000)
                receiver = LocalSendProtocol(alias="B", folder=inbox, port=0)
                receiver.accept_all = True
                sender = LocalSendProtocol(alias="A", folder=work, port=0)
                await sender.start(lambda o: True, lambda p: None)
                await receiver.start(lambda o: True, lambda p: None)
                try:
                    peer = Peer("k", "B", "localsend", "127.0.0.1", receiver.port)
                    result = await sender.send(peer, [sent])
                    got = inbox / sent.name
                    print("transfer", result.ok,
                          "identical", got.is_file() and got.read_bytes() == sent.read_bytes())
                finally:
                    await sender.stop()
                    await receiver.stop()

            asyncio.run(main())
        ''')
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn("transfer True identical True", done.stdout)


class DoctorFallbackTest(unittest.TestCase):
    def test_doctor_runs_without_dbus_and_reports_it(self):
        done = run_without_cryptography('''
            import importlib.abc, sys

            class HideDbus(importlib.abc.MetaPathFinder):
                def find_spec(self, name, path=None, target=None):
                    if name == "dbus" or name.startswith("dbus."):
                        raise ImportError("hidden for this test")
                    return None

            sys.meta_path.insert(0, HideDbus())
            from unidrop.cli import main
            raise SystemExit(main(["doctor"]))
        ''')
        # doctor exits 1 when MTA is unavailable, which is correct here...
        self.assertIn(done.returncode, (0, 1), done.stderr)
        # ...but it must have said why, not crashed.
        self.assertIn("MTA v3", done.stdout)
        self.assertNotIn("Traceback", done.stderr)


class MtaSansCryptoTest(unittest.TestCase):
    def test_the_pure_protocol_still_works_without_cryptography(self):
        # The frame format, payloads and dialogue must not need the crypto
        # package: only the handshake does.
        done = run_without_cryptography('''
            from unidrop.protocols import mta
            from unidrop.protocols.mta_session import Incoming, SendRequestInfo, State

            message = mta.Message.parse("action:0:versionNegotiation?{\\"version\\":1}")
            print("parsed", message.name, message.payload["version"])
            receiver = Incoming(request=SendRequestInfo())
            receiver.handle(mta.version_negotiation())
            print("state", receiver.state.name)
            creds = mta.P2pCredentials.from_json(
                '{"ssid":"DIRECT-1","psk":"pw","mac":"aa","port":38771}')
            print("creds", creds.ssid, creds.port)
        ''')
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn("parsed versionNegotiation 1", done.stdout)
        self.assertIn("creds DIRECT-1 38771", done.stdout)


if __name__ == "__main__":
    unittest.main()
