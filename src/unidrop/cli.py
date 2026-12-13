# SPDX-License-Identifier: GPL-2.0-only
"""``unidrop``: doctor / discover / send / receive.

The CLI is deliberately thin. Everything it does is one call into the router,
which is what makes the same code usable from a tray icon or a test.
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
import sys
from pathlib import Path

from . import __version__, config, paths
from .protocols.base import Offer, Peer, TransferResult

PROTOCOLS = ("localsend", "airdrop", "mta")


def build_protocols(settings: config.Settings) -> list:
    """Instantiate the enabled protocols, logging why one is skipped."""
    enabled = set(settings.protocols)
    made = []
    if "localsend" in enabled:
        from .protocols.localsend import LocalSendProtocol

        made.append(LocalSendProtocol(alias=settings.name, folder=settings.folder,
                                      port=settings.localsend_port,
                                      on_log=lambda line: logging.info("%s", line)))
    if "airdrop" in enabled:
        from .protocols.owly import OwlyProtocol

        made.append(OwlyProtocol(alias=settings.name, folder=settings.folder,
                                 binary=settings.owly_binary,
                                 interface=settings.awdl_interface,
                                 on_log=lambda line: logging.info("%s", line)))
    if "mta" in enabled:
        from .protocols.mta_link import MtaProtocol

        made.append(MtaProtocol(alias=settings.name, folder=settings.folder))
    return made


def build_router(settings: config.Settings, on_peers=None, on_offer=None):
    from .router import Router

    router = Router(build_protocols(settings),
                    on_peers=on_peers or (lambda peers: None),
                    on_offer=on_offer or (lambda offer: None),
                    on_log=lambda line: logging.info("%s", line))
    router.rules = settings.relay_rules()
    return router


# --------------------------------------------------------------------------
# doctor
# --------------------------------------------------------------------------

def doctor(args: argparse.Namespace) -> int:
    layout = paths.resolve()
    settings = config.Settings.load()
    lines = [f"unidrop {__version__} — install kind: {layout.kind} ({layout.root})", ""]
    from .protocols.localsend import LocalSendProtocol
    from .protocols.mta_link import MtaProtocol
    from .protocols.owly import OwlyProtocol

    checks = [
        ("LocalSend v2", LocalSendProtocol(alias=settings.name)),
        ("AirDrop (owly)", OwlyProtocol(alias=settings.name,
                                        folder=settings.folder,
                                        binary=settings.owly_binary,
                                        interface=settings.awdl_interface)),
        ("MTA v3", MtaProtocol(alias=settings.name)),
    ]
    ok_all = True
    for label, protocol in checks:
        ok, why = protocol.available()
        lines.append(f"  {'ok  ' if ok else 'FAIL'} {label}: {why}")
        ok_all = ok_all and ok
    lines += ["", f"paths: config {layout.config}",
              f"        state  {layout.state}",
              f"        certs  {layout.certificates}"]
    print("\n".join(lines))
    return 0 if ok_all else 1


# --------------------------------------------------------------------------
# discover
# --------------------------------------------------------------------------

async def collect_peers(router, seconds: float) -> list[Peer]:
    """Run the router for `seconds` and return the devices it saw.

    The snapshot is taken *before* `stop()`. Stopping announces an empty list
    on purpose, so a caller that read the callback's last value afterwards
    would always get nothing — which is exactly the bug this function exists
    to keep out of `discover`.
    """
    await router.start()
    try:
        await asyncio.sleep(seconds)
    finally:
        peers = router.peers()
        await router.stop()
    return peers


async def _discover(settings: config.Settings, seconds: float) -> list[Peer]:
    return await collect_peers(build_router(settings), seconds)


def discover(args: argparse.Namespace) -> int:
    settings = config.Settings.load()
    peers = asyncio.run(_discover(settings, args.seconds))
    if not peers:
        print("no devices found")
        return 1
    for peer in peers:
        via = ", ".join(peer.detail.get("via") or [peer.protocol])
        print(f"{peer.name:24} {peer.kind:8} {via:16} {peer.address}:{peer.port}")
    return 0


# --------------------------------------------------------------------------
# send
# --------------------------------------------------------------------------

async def _send(settings: config.Settings, to: str, files: list[Path]) -> TransferResult:
    found: list[Peer] = []

    def on_peers(peers: list[Peer]) -> None:
        found[:] = peers

    router = build_router(settings, on_peers=on_peers)
    await router.start()
    try:
        deadline = asyncio.get_running_loop().time() + 15
        peer = None
        while asyncio.get_running_loop().time() < deadline:
            peer = router.find(to)
            if peer is not None:
                break
            await asyncio.sleep(0.2)
        if peer is None:
            return TransferResult(False, f"no device matches {to!r}")
        return await router.send(peer, files)
    finally:
        await router.stop()


def send(args: argparse.Namespace) -> int:
    settings = config.Settings.load()
    files = [Path(name).expanduser().resolve() for name in args.files]
    missing = [str(path) for path in files if not path.is_file()]
    if missing:
        print("not a file: " + ", ".join(missing), file=sys.stderr)
        return 2
    result = asyncio.run(_send(settings, args.to, files))
    print(result.describe())
    return 0 if result.ok else 1


# --------------------------------------------------------------------------
# receive
# --------------------------------------------------------------------------

async def _receive(settings: config.Settings) -> None:
    from .router import Router

    saved: list[Path] = []

    async def on_offer(offer: Offer) -> bool:
        names = ", ".join(item["name"] for item in offer.files[:3])
        print(f"incoming from {offer.peer.name if offer.peer else '?'} "
              f"({offer.protocol}): {names}")
        if not settings.ask:
            return True
        answer = await asyncio.to_thread(
            input, "accept? [y/N] ")
        return answer.strip().lower() in ("y", "yes")

    router = build_router(settings, on_offer=on_offer)
    await router.start()
    print(f"unidrop {__version__}: receiving as {settings.name!r} "
          f"into {settings.folder}")
    print("press Ctrl+C to stop")
    try:
        while True:
            await asyncio.sleep(0.5)
    except (KeyboardInterrupt, asyncio.CancelledError):
        pass
    finally:
        await router.stop()


def receive(args: argparse.Namespace) -> int:
    settings = config.Settings.load()
    if args.name:
        settings.device_name = args.name
    if args.folder:
        settings.save_folder = str(Path(args.folder).expanduser().resolve())
    try:
        asyncio.run(_receive(settings))
    except KeyboardInterrupt:
        pass
    return 0


# --------------------------------------------------------------------------
# paths / settings / version
# --------------------------------------------------------------------------

def show_paths(_args: argparse.Namespace) -> int:
    for key, value in paths.resolve().description().items():
        print(f"{key:14} {value}")
    return 0


def show_settings(args: argparse.Namespace) -> int:
    settings = config.Settings.load()
    if args.set:
        for assignment in args.set:
            key, _, value = assignment.partition("=")
            key = key.strip().replace("-", "_")
            if not hasattr(settings, key) or key == "extra":
                print(f"unknown setting: {key}", file=sys.stderr)
                return 2
            current = getattr(settings, key)
            if isinstance(current, bool):
                parsed = value.strip().lower() in ("1", "true", "yes", "on")
            elif isinstance(current, int):
                parsed = int(value)
            elif isinstance(current, list):
                parsed = [item for item in value.split(",") if item]
            else:
                parsed = value
            setattr(settings, key, parsed)
        print(f"saved {settings.save()}")
    from dataclasses import asdict

    import json as _json

    print(_json.dumps(asdict(settings), indent=2, ensure_ascii=False))
    return 0


def version(_args: argparse.Namespace) -> int:
    print(f"unidrop {__version__}")
    return 0


# --------------------------------------------------------------------------
# parser
# --------------------------------------------------------------------------

def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="unidrop",
                                     description="One device list for AirDrop-family transfers on Linux.")
    parser.add_argument("-v", "--verbose", action="store_true")
    parser.add_argument("--version", action="version", version=f"unidrop {__version__}")
    sub = parser.add_subparsers(dest="command")

    p = sub.add_parser("doctor", help="what this machine supports")
    p.set_defaults(func=doctor)

    p = sub.add_parser("discover", help="list nearby devices")
    p.add_argument("--seconds", type=float, default=10.0)
    p.set_defaults(func=discover)

    p = sub.add_parser("send", help="send files to a device")
    p.add_argument("files", nargs="+")
    p.add_argument("--to", required=True, help="part of the device name")
    p.set_defaults(func=send)

    p = sub.add_parser("receive", help="receive into a folder")
    p.add_argument("--name", help="the name devices see")
    p.add_argument("--folder", help="where to store what arrives")
    p.set_defaults(func=receive)

    p = sub.add_parser("paths", help="print every directory used")
    p.set_defaults(func=show_paths)

    p = sub.add_parser("settings", help="show or change settings")
    p.add_argument("--set", action="append", metavar="KEY=VALUE")
    p.set_defaults(func=show_settings)

    p = sub.add_parser("version", help="print the version")
    p.set_defaults(func=version)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if not getattr(args, "command", None):
        parser.print_help()
        return 0
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        format="%(levelname)s %(message)s")
    try:
        paths.ensure()
    except OSError as error:
        print(f"unidrop: cannot create its directories: {error}", file=sys.stderr)
        return 2
    return int(args.func(args))


if __name__ == "__main__":
    sys.exit(main())
