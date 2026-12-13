# Protocols

What unidrop implements, and what it deliberately leaves to the system.

## Division of labour

| Layer | Who does it | Why not here |
|---|---|---|
| AWDL: monitor mode, channel switching, frame injection, `awdl0` | **owly** (`owly radio up`) | Linux's mac80211 already allows it; re-implementing it is what nekodrop needed on Windows, not here |
| AirDrop discovery and the 8770/8771 plist flow | **owly** (`browse` / `receive` / `send`) | It already runs on real iPhones; a second implementation would be a second thing to keep working |
| Wi-Fi Direct groups | **wpa_supplicant** today, **NetworkManager** next (see [BACKENDS.md](BACKENDS.md)) | It is the system's P2P implementation and it already knows the driver quirks |
| Bluetooth LE advertising / GATT | **BlueZ** over D-Bus | Same reason; a private BLE stack would be a second one to debug |
| MTA v3 handshake and transfer | **this project**, until cattysend is drivable | Its daemon speaks gRPC and its CLI speaks JSON on the same socket |
| LocalSend v2 | **this project** | No headless implementation exists; it is small and dependency-free |
| 华为分享 | **huawai-share-cast-linux** (adapter pending) | Pure-LAN UDP, already works without a P2P group |

## LocalSend v2

* Discovery: UDP multicast `224.0.0.167:53317`, one JSON object per device
  (`alias`, `version`, `deviceModel`, `deviceType`, `fingerprint`, `port`,
  `protocol`, `download`, `announce`). A device answers a peer's announcement
  with a unicast copy; `announce: false` is a goodbye.
* Transfer: HTTPS on the announced port.
  1. `POST /api/localsend/v2/prepare-upload` → `{sessionId, files: {id: token}}`
  2. `POST /api/localsend/v2/upload?sessionId=..&fileId=..&token=..` per file
  3. `POST /api/localsend/v2/cancel?sessionId=..` when giving up
* Certificates are self-signed and not verified; the fingerprint is shown to
  the user instead of trusted, which is what the reference apps do.

Implemented in `src/unidrop/protocols/localsend.py` (format, state) and
`localsend_http.py` (the TLS side). No third-party package is needed: the
certificate comes from `cryptography` when present, else from `openssl`.

## MTA v3 (互传联盟)

Three stacked standards. The proprietary part is only the orchestration.

1. **BLE**
   - The receiver advertises service `00003331-0000-1000-8000-008123456789`.
   - A sender connects and reads `9954`:
     `{"state":0,"mac":"<p2p0 MAC>","key":"<base64 X.509 P-256 public key>"}`
   - The sender writes `9953` with the Wi-Fi Direct credentials, encrypted to
     that key.
2. **Wi-Fi Direct** — the sender is the group owner and runs the server.
3. **WSS + HTTPS**
   ```
   action:0:versionNegotiation?{"version":1,"versions":[1]}
   ack:0:versionNegotiation
   action:1:sendRequest?{"taskId","senderId","senderName","fileName",...}
   ack:1:sendRequest                  # only after the user accepts
   action:N:status?{"taskId","type":1|2|3,"reason"}   # 1 ok, 2 error, 3 refused
   GET /download?taskId=..
   ```

The status ack is deliberately withheld until the user decides: it is what
tells the sender to start serving the file, so answering early would start a
transfer the user has not agreed to.

Crypto: ECDH P-256, the raw 32-byte shared secret used as an **AES-256** key
with the fixed IV `0102030405060708` (CTR), ciphertext base64. A fresh key pair
per handshake, because a fixed IV with a repeated key would be a two-time pad.

Implemented in `protocols/mta.py` (wire format, crypto, payloads),
`protocols/mta_session.py` (the dialogue, pure), `protocols/mta_https.py`
(WebSocket + HTTPS) and `ble.py` / `wifi_p2p.py` (the system bindings).

### Where the details came from

The wire format and the GATT payloads were cross-checked against CatShare's
Android implementation (the reference for the proprietary parts) and against
nekodrop's `MtaEngine.cs`, which implements the same `action:N:name?json`
dialogue for the older v2 flow. Measured on a OnePlus 15T: its `0x3333`
advertisement is `F94B7F2068EC-r--0-11-9`, which parses to
`mta11:f94b7f2068ec` / OPPO / phone with the same rules.

## AirDrop (delegated to owly)

Not implemented here. owly owns `awdl0`, the BLE wake advertisement, mDNS
`_airdrop._tcp`, and the 8770/8771 plist flow; `protocols/owly.py` drives its
JSON CLI and translates in both directions:

| owly | here |
|---|---|
| `browse` `{"event":"receiver","id","name","address"}` | `Peer` with `detail["airdrop_id"]` |
| `receive` `{"event":"request","id","sender","items"}` | `Offer` with `token` = the numeric request id |
| `answer` on stdin `{"id":N,"accept":bool}` | `Protocol.answer(offer, accept)` |
| `receive` `{"event":"received","paths"}` | `on_received(paths)`, files are already committed by owly |
| `receive` `{"event":"withdrawn"}` | the pending offer is dropped; a late answer is a logged no-op |
| `send --to ID -- FILES` | `Protocol.send`, exit status only |

Two things this project must not do, and does not: answer `request` before the
user decides (owly's 15 s window is the real deadline, so a late answer is
refused by owly rather than by us), and treat `send` exiting 0 as delivery.
The receiver's `received` event is the only proof.

See [BACKENDS.md](BACKENDS.md) for why this is an adapter rather than a port.

## Interoperability notes

* **BlueZ advertisement instances leak** if a `bluetoothctl` stdout pipe is not
  drained: the command blocks on write, never processes `advertise off`, and
  the controller runs out of instances. A power cycle does not free them; only
  restarting `bluetoothd` does. Anything advertising on Linux has to keep
  reading that output.
* **Multicast is often blocked** (containers, guest Wi-Fi, some corporate
  networks). LocalSend discovery then finds nothing while direct sends still
  work, so `unidrop send --to` should not require a successful multicast join.
