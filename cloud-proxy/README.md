# Heat pump cloud proxy

Keeps the heat pump's Wi-Fi module (Hi-Flying HF-LPT270, Adlar Castra Aurora)
believing it is online, so the local stream on port 8899 (used by
[aurora_local](https://github.com/lmbollen/aurora_local)) keeps flowing during
internet outages. The vendor app keeps working whenever the cloud is reachable.

```
module ──MQTT──▶ proxy (NAS :1883/:8883) ──▶ overseas-mqtt.dotelspt.com (vendor cloud)
                   │  cloud down? the proxy answers CONNACK/PINGRESP/PUBACK/SUBACK itself
                   ├─▶ traffic log  ./data/traffic-YYYY-MM-DD.jsonl
                   ├─▶ local MQTT   nas.lan:1884  heatpump/up/#, heatpump/down/#, heatpump/proxy/#
                   └─▶ web UI       http://nas.lan:8099
```

## Install on the NAS

1. Copy this folder to the NAS and start it:
   ```bash
   docker compose up -d --build
   docker compose logs -f heatpump-proxy
   ```
2. In Pi-hole, go to **Settings → Local DNS → DNS Records** and add
   `overseas-mqtt.dotelspt.com` → `192.168.1.102` (the NAS).
3. Make the module reconnect: power-cycle the heat pump, or wait until its
   current cloud connection drops. The log should show
   `module CONNECT via plain|TLS ... relaying to cloud`.

To undo, delete the Pi-hole record. The module then goes straight to the cloud again.

## What it does

- **Cloud reachable:** relays every packet both ways unchanged.
- **Cloud unreachable at connect:** accepts the module itself with a fake
  CONNACK.
- **Cloud lost mid-session:** if the cloud closes the link, or leaves any
  request unanswered for `PING_TIMEOUT` seconds (a half-open link), the
  proxy answers all open requests and then emulates the broker.
- **Cloud back:** reconnects in the background (15 s, doubling up to 5 min),
  replays the module's CONNECT and SUBSCRIBEs, and resumes relaying without
  disconnecting the module.
- **Finding the cloud:** the real cloud address is looked up through public
  DNS (9.9.9.9, 1.1.1.1), because Pi-hole now points the name at the proxy.
  The AWS load balancer name is the fallback.
- **TLS:** the vendor certificate is expired, so upstream TLS is not verified.
  The local TLS listener uses a self-signed certificate generated into
  `./certs`.

## Web UI (port 8099)

- Status: module connected, cloud relaying or emulated, message counts, last
  message, answers given by the proxy, cloud drops, total time without cloud.
- **Force offline mode / Resume cloud / Reconnect now**: simulate an outage
  on demand to check that the heat pump keeps streaming.
- Live traffic feed with direction and text filters (click a payload to
  pretty-print it), event timeline, and traffic log downloads.
  **Hide recognised** leaves out messages of reviewed formats and the
  proxy's own replies, so only new formats remain (marked NEW). Every
  message carries its format id (`fmt`), also in the traffic log.

There is no authentication: keep port 8099 on your LAN.

## Message formats

The proxy keeps a catalogue of every message format it has seen in
`data/formats.json`, and flags formats it hasn't seen before.

- A **format** is the direction, the topic (with the product and device key
  replaced by `<pk>`/`<dk>`), the `method`, the envelope keys in order with
  their types, and the set of `params` keys with their types. Values are
  ignored. So a new field, a new command such as `onoff1`, or a value
  changing type (`1` vs `"1"`) is a new format.
- On the first start the catalogue is built from the traffic logs already
  in `data/`; those formats count as known. Messages the proxy itself sent
  (emulated replies) are left out.
- A new format is marked **NEW** in the web UI's *Message formats* panel,
  and is added to the event timeline, logged as a warning, written to the
  traffic log as a `format` event and published on
  `heatpump/proxy/new_format`. Each new format also lists the fields it
  adds or lacks compared with the most similar known format.
- In the panel, click a row's fields to see the first and latest example,
  mark formats reviewed, flag them again, and add a note (e.g. "zone 1
  on/off").

`formats.json` contains your device key in the examples; don't publish it.

The same data is available as an HTTP API: `GET /api/status`, `/api/recent?n=`,
`/api/events` (Server-Sent Events), `/api/logs[/name]` and `/api/formats`, plus
`POST /api/cloud/{offline,online,reconnect}` and
`POST /api/formats/<id|all>/{ack,unack,note}` (a note is the request body).

## Monitoring with MQTT / Home Assistant

The bundled Mosquitto on port 1884 receives:

| Topic | Content |
|---|---|
| `heatpump/up/<topic>` | every message the module sends to the cloud (retained) |
| `heatpump/down/<topic>` | every message the cloud sends to the module (retained) |
| `heatpump/proxy/cloud` | `online` / `offline` (retained) |
| `heatpump/proxy/stats` | JSON stats every `STATS_INTERVAL` seconds (retained) |
| `heatpump/proxy/new_format` | JSON description of each newly discovered message format |

## Settings (environment)

| Variable | Default | |
|---|---|---|
| `PING_TIMEOUT` | 10 | seconds without an answer before the cloud counts as gone |
| `RETRY_MIN` / `RETRY_MAX` | 15 / 300 | reconnect backoff (s) |
| `LOG_DIR` / `LOG_KEEP_DAYS` | /data / 90 | traffic log location and retention (`LOG_DIR=` disables it) |
| `MIRROR_HOST` / `MIRROR_PORT` / `MIRROR_PREFIX` | – / 1883 / heatpump | local broker (empty disables mirroring) |
| `WEB_PORT` | 8099 | 0 disables the web UI |
| `EMULATE_REPLIES` | 1 | answer post_reply / time sync while the cloud is away (also a toggle in the web UI) |
| `LOG_LEVEL` | INFO | DEBUG logs every packet |
| `PUBLIC_DNS`, `UPSTREAM_FALLBACK`, `UPSTREAM_PLAIN_PORT`, `UPSTREAM_TLS_PORT` | | upstream lookup |

## Test

`test/run_test.sh [plain|tls]` runs a fake cloud, the proxy and a fake module
in local Docker. It pauses, kills and restores the cloud, uses the web
controls, and checks that the module never misses an answer.
`python3 test/test_formats.py` tests the format catalogue (no Docker).

## Open questions

- **Which port the module uses** (1883 or 8883) shows in the first CONNECT
  log line. If it uses 8883 and rejects the self-signed certificate, the
  module validates certificates and TLS emulation won't work.
- **`fixtime`:** the controller posts `{"fixtime": 1}` about every 60 s,
  which looks like a time-sync request. While the cloud is away nobody
  answers it. Once the cloud's reply shows up in the traffic log
  (`dir: "down"`), the proxy could answer it locally too.
