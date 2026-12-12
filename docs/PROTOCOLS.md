# Protocols

What unidrop implements, and what it deliberately leaves to the system.

## Division of labour

| Layer | Who does it | Why not here |
|---|---|---|
| Taking the Wi-Fi card, monitor mode, channel switching, frame injection | **OWL** (`owl -i wlan0 -c 44 -h awdl0`) | Linux's mac80211 already allows it; re-implementing it is what nekodrop needed on Windows, not here |
| Wi-Fi Direct groups | **wpa_supplicant** (`wpa_cli p2p_group_add`) | It is the system's P2P implementation and it already knows the driver quirks |
| Bluetooth LE advertising / GATT | **BlueZ** over D-Bus | Same reason; a private BLE stack would be a second one to debug |
| mDNS discovery for AirDrop | **this project** | OWL carries the link; nothing above it browses `_airdrop._tcp` |
| MTA v3 handshake and transfer | **this project** | No Linux implementation exists |
| LocalSend v2 | **this project** | Simple enough that a dependency-free implementation is less work than packaging one |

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

## AirDrop (planned)

OWL (or `owly`, its newer name) already brings up `awdl0` and carries IPv6 to
Apple devices. What is missing above it is the AirDrop service itself:

* mDNS browse and announce of `_airdrop._tcp` on `awdl0`
* HTTPS on 8771 with the plist `/Discover`, `/Ask`, `/Upload` flow
* the Bluetooth wake advertisement (BlueZ)

That is a protocol implementation on top of a working link, not a driver, and
it is why this project can do it at all.

## Interoperability notes

* **BlueZ advertisement instances leak** if a `bluetoothctl` stdout pipe is not
  drained: the command blocks on write, never processes `advertise off`, and
  the controller runs out of instances. A power cycle does not free them; only
  restarting `bluetoothd` does. Anything advertising on Linux has to keep
  reading that output.
* **Multicast is often blocked** (containers, guest Wi-Fi, some corporate
  networks). LocalSend discovery then finds nothing while direct sends still
  work, so `unidrop send --to` should not require a successful multicast join.
