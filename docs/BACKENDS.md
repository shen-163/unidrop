# Backends: what this project delegates, and to whom

unidrop is a router. Its job is one device list, one place to press "send",
and rules that move files between ecosystems. It is **not** the best
implementation of any single protocol, and it should not try to become one:
each of these protocols already has a Linux implementation that has seen real
hardware, and duplicating one means maintaining two.

This file records, per protocol, *who owns the radio* and *what is left for
this project*. It is the contract that keeps the answer stable.

| Protocol | Linux implementation | How unidrop uses it | State |
|---|---|---|---|
| AirDrop (AWDL) | [t4t5/owly](https://github.com/t4t5/owly) | drives its JSON CLI (`radio up` / `browse` / `receive` / `send`) | adapter written, tested against a fake `owly` |
| MTA v3 (互传联盟) | [Tinnci/cattysend](https://github.com/Tinnci/cattysend) | **not yet** — see "cattysend" below | reference only |
| 华为分享 | [linanw/huawai-share-cast-linux](https://github.com/linanw/huawai-share-cast-linux) | in-process `Engine` (LAN, 224.0.0.1:5684) | planned |
| LocalSend v2 | none headless | implemented here (`protocols/localsend*.py`) | working, tested end to end |

## owly — AirDrop

owly owns everything that needs privileges or driver knowledge: bringing up
`awdl0`, the BLE wake advertisement, mDNS `_airdrop._tcp`, the 8770/8771 plist
handshake, and putting Wi-Fi back afterwards. It also publishes a JSON Lines
CLI for frontends, which is exactly the seam a router needs.

`src/unidrop/protocols/owly.py` therefore spawns processes and parses lines; it
has no radio code at all.

```
owly radio up --json              one lease for the whole session, held open
owly browse --json --seconds N    {"event":"receiver","id","name","address"}
owly receive --json --dir DIR     ready/request/withdrawn/received/urls/failed
                                  answers: {"id":N,"accept":true} on stdin
owly send --to ID -- FILES...     exit status is the only result available
```

Three details that cost real debugging:

* **The id, not the name.** `browse` gives an `id`; `send --to` takes it. The
  peer row keeps it in `detail["airdrop_id"]`, and the display name is only
  ever a label. Two phones with the same name are still distinguishable.
* **Bounded pipes.** Every child's stdout *and* stderr is drained by a task.
  A process whose pipe nobody reads blocks once it fills; the `bluetoothctl`
  deadlock in this project's history is the same bug in a different costume.
* **Order of teardown.** Children are signalled while their reader tasks are
  still alive, so the readers reach EOF and drain, and `process.wait()` can
  complete. Cancelling the readers first leaves a child that is killed but
  never reaped. `tests/test_owly.py::LeakTest` exists to keep that fixed.

`send` has no JSON progress upstream, so the sender's report is "the command
finished cleanly" — the receiver's `received` event is the only proof of
delivery. This is stated in the code rather than dressed up as progress.

## cattysend — MTA v3 (blocked, and why)

cattysend is the closest thing to a Linux MTA implementation: BlueZ for the
BLE handshake, NetworkManager for the Wi-Fi Direct group, and the same
reverse-engineered protocol this project implemented. It should be the MTA
backend. Today it cannot be driven from outside the process:

* `cattysend-daemon` serves **gRPC** (tonic) on `$XDG_RUNTIME_DIR/cattysend.sock`.
* `cattysend-cli` speaks **newline-delimited JSON** on that same socket, and
  has no gRPC dependency at all (`crates/cattysend-cli/Cargo.toml`).

So the two halves of cattysend do not talk to each other, and there is no
scriptable surface for an adapter: a frontend would have to link
`cattysend-core` (Rust) or implement gRPC over a unix socket. Neither is
acceptable for a portable, no-build tool.

Until that changes, MTA stays implemented here (`protocols/mta*.py`), which has
the advantage of being pure Python and tested — see `docs/PROTOCOLS.md`. Two
things were worth stealing from cattysend regardless, and are recorded as the
next step for `wifi_p2p.py`:

1. **NetworkManager as the P2P backend.** cattysend talks to NM over D-Bus
   instead of injecting an unmanaged `wpa_supplicant` instance. On a desktop
   where NM already owns the interface, that is the difference between working
   and "wpa_cli cannot reach wpa_supplicant". `nmcli` can do the same job from
   a shell, with no extra Python dependency.
2. **`NL80211_ATTR_INTERFACE_COMBINATIONS` is the real limit.** Whether
   concurrent managed+P2P is possible is a property of the card and of NM's
   policy engine, not of the protocol. cattysend chose preemption (drop the
   infrastructure link while a P2P group is up) and says so; any backend here
   has to make the same choice explicitly.

## huawai-share-cast-linux — 华为分享

This one is Python and LAN-only: UDP on `224.0.0.1:5684` with `IP_PKTINFO`,
so it needs no P2P group and no root — the most cooperative of the four on a
desktop that is already online. `Sources/engine.py` exposes `Engine(notify)`
with `start(name, interface, destination, receiving=...)`, `decide(id,
accepted)` and a `notify` callback for discovery, offers and progress. That is
close enough to this project's `Protocol` interface that the adapter is a
translation layer, not a port.

What it needs before it can be wired in:

* the package is not importable as a library (modules import each other by bare
  name and expect `Sources/` on `sys.path`), so the adapter has to manage that
  path rather than ship a fork of the code;
* its strings and its event vocabulary are GUI-shaped and Chinese-only, so the
  adapter maps events instead of forwarding them;
* `linux-cast/` (Miracast) is out of scope: this project moves files.

## LocalSend v2 — implemented here

Nothing to delegate: the reference app is a Flutter GUI, and there is no
headless daemon to drive. The protocol is small (multicast announce + five
HTTPS routes), it runs on the standard library alone, and it is the one path in
this project that has been verified byte-for-byte end to end. It stays.

## The rule this file encodes

If a feature needs `CAP_NET_ADMIN`, a monitor interface, a P2P group or a BLE
advertisement, it belongs to owly, cattysend, BlueZ or wpa_supplicant — not
here. This project adds the routing layer, the missing pure-userspace
protocols, and the honesty about which of them has actually run.
