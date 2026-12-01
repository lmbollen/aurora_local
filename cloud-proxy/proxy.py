#!/usr/bin/env python3
"""
Fail-over MQTT proxy for the heat pump's Wi-Fi module (HF-LPT270).

The module connects to overseas-mqtt.dotelspt.com, which Pi-hole points at
this proxy. For each module connection:

  * cloud reachable   -> packets are relayed transparently, so the vendor
                         app keeps working.
  * cloud unreachable -> the proxy acts as the broker itself (CONNACK,
                         PINGRESP, SUBACK, PUBACK, ...) so the module believes
                         it is still online and keeps running/logging.
  * cloud comes back  -> the proxy reconnects upstream in the background,
                         replays the module's CONNECT and SUBSCRIBEs, and
                         resumes relaying without dropping the module.

Optionally, every PUBLISH in either direction is mirrored to a local broker
(MIRROR_HOST) so the data is available locally as well.

Standard library only.
"""
import asyncio
import collections
import datetime
import hashlib
import json
import logging
import os
import random
import re
import socket
import ssl
import struct
import time
import warnings

warnings.filterwarnings("ignore", category=DeprecationWarning)

env = os.environ.get

REAL_HOSTNAME = env("REAL_HOSTNAME", "overseas-mqtt.dotelspt.com")
# Fallback if the public DNS lookup fails. Not overridden in Pi-hole, so the
# system resolver can be used for it.
UPSTREAM_FALLBACK = env("UPSTREAM_FALLBACK", "emqxssl-1810207971.eu-central-1.elb.amazonaws.com")
PUBLIC_DNS = [s for s in env("PUBLIC_DNS", "9.9.9.9,1.1.1.1").split(",") if s]
UPSTREAM_PLAIN_PORT = int(env("UPSTREAM_PLAIN_PORT", "1883"))
UPSTREAM_TLS_PORT = int(env("UPSTREAM_TLS_PORT", "8883"))

LISTEN_PLAIN_PORT = int(env("LISTEN_PLAIN_PORT", "1883"))
LISTEN_TLS_PORT = int(env("LISTEN_TLS_PORT", "8883"))
TLS_CERT = env("TLS_CERT", "/certs/server.crt")
TLS_KEY = env("TLS_KEY", "/certs/server.key")

CONNECT_TIMEOUT = float(env("CONNECT_TIMEOUT", "8"))
PING_TIMEOUT = float(env("PING_TIMEOUT", "10"))
RETRY_MIN = float(env("RETRY_MIN", "15"))
RETRY_MAX = float(env("RETRY_MAX", "300"))

MIRROR_HOST = env("MIRROR_HOST", "")
MIRROR_PORT = int(env("MIRROR_PORT", "1883"))
MIRROR_PREFIX = env("MIRROR_PREFIX", "heatpump")
STATS_INTERVAL = float(env("STATS_INTERVAL", "60"))

WEB_PORT = int(env("WEB_PORT", "8099"))   # 0 disables the web UI
WEB_DIR = env("WEB_DIR", os.path.join(os.path.dirname(os.path.abspath(__file__)), "web"))
RECENT_MAX = int(env("RECENT_MAX", "2000"))

LOG_DIR = env("LOG_DIR", "/data")          # empty disables the traffic log
LOG_KEEP_DAYS = int(env("LOG_KEEP_DAYS", "90"))

logging.basicConfig(
    level=env("LOG_LEVEL", "INFO").upper(),
    format="%(asctime)s %(levelname)-7s %(message)s",
)
log = logging.getLogger("hp-proxy")

# MQTT control packet types
CONNECT, CONNACK, PUBLISH, PUBACK, PUBREC, PUBREL, PUBCOMP = 1, 2, 3, 4, 5, 6, 7
SUBSCRIBE, SUBACK, UNSUBSCRIBE, UNSUBACK, PINGREQ, PINGRESP, DISCONNECT = 8, 9, 10, 11, 12, 13, 14
NAMES = {1: "CONNECT", 2: "CONNACK", 3: "PUBLISH", 4: "PUBACK", 5: "PUBREC", 6: "PUBREL",
         7: "PUBCOMP", 8: "SUBSCRIBE", 9: "SUBACK", 10: "UNSUBSCRIBE", 11: "UNSUBACK",
         12: "PINGREQ", 13: "PINGRESP", 14: "DISCONNECT", 15: "AUTH"}


# --------------------------------------------------------------------------
# MQTT wire helpers
# --------------------------------------------------------------------------

def enc_varint(n: int) -> bytes:
    out = bytearray()
    while True:
        b, n = n % 128, n // 128
        out.append(b | (0x80 if n else 0))
        if not n:
            return bytes(out)


def dec_varint(buf: bytes, i: int):
    mult, val = 1, 0
    while True:
        b = buf[i]
        i += 1
        val += (b & 0x7F) * mult
        if not b & 0x80:
            return val, i
        mult *= 128


def mqtt_str(buf: bytes, i: int):
    (n,) = struct.unpack_from("!H", buf, i)
    return buf[i + 2:i + 2 + n], i + 2 + n


def enc_str(s: bytes) -> bytes:
    return struct.pack("!H", len(s)) + s


async def read_packet(reader: asyncio.StreamReader):
    """Returns (ptype, flags, body, raw)."""
    first = await reader.readexactly(1)
    lenbytes = bytearray()
    mult, length = 1, 0
    while True:
        b = (await reader.readexactly(1))[0]
        lenbytes.append(b)
        length += (b & 0x7F) * mult
        if not b & 0x80:
            break
        mult *= 128
        if len(lenbytes) > 4:
            raise ValueError("malformed remaining length")
    body = await reader.readexactly(length) if length else b""
    return first[0] >> 4, first[0] & 0x0F, body, first + bytes(lenbytes) + body


def packet(ptype: int, flags: int, body: bytes) -> bytes:
    return bytes([(ptype << 4) | flags]) + enc_varint(len(body)) + body


def parse_connect(body: bytes) -> dict:
    proto, i = mqtt_str(body, 0)
    level, flags = body[i], body[i + 1]
    (keepalive,) = struct.unpack_from("!H", body, i + 2)
    i += 4
    if level == 5:
        plen, i = dec_varint(body, i)
        i += plen
    client_id, i = mqtt_str(body, i)
    return {
        "proto": proto.decode(errors="replace"),
        "level": level,
        "keepalive": keepalive,
        "client_id": client_id.decode(errors="replace"),
        "has_user": bool(flags & 0x80),
        "has_pass": bool(flags & 0x40),
        "will": bool(flags & 0x04),
    }


def parse_publish(flags: int, body: bytes, level: int):
    qos = (flags >> 1) & 3
    topic, i = mqtt_str(body, 0)
    pid = None
    if qos:
        (pid,) = struct.unpack_from("!H", body, i)
        i += 2
    if level == 5:
        plen, i = dec_varint(body, i)
        i += plen
    return topic, qos, pid, body[i:]


def topics_of(ptype: int, body: bytes, level: int):
    """(packet id, [(topic, options)]) for SUBSCRIBE/UNSUBSCRIBE."""
    (pid,) = struct.unpack_from("!H", body, 0)
    i = 2
    if level == 5:
        plen, i = dec_varint(body, i)
        i += plen
    out = []
    while i < len(body):
        t, i = mqtt_str(body, i)
        opts = 0
        if ptype == SUBSCRIBE:
            opts = body[i]
            i += 1
        out.append((t, opts))
    return pid, out


def fake_reply(ptype: int, flags: int, body: bytes, level: int):
    """What a broker would answer to a client packet, or None."""
    v5 = level == 5
    if ptype == PINGREQ:
        return packet(PINGRESP, 0, b"")
    if ptype == PUBLISH:
        qos = (flags >> 1) & 3
        if qos == 0:
            return None
        _, qos, pid, _ = parse_publish(flags, body, level)
        return packet(PUBACK if qos == 1 else PUBREC, 0, struct.pack("!H", pid))
    if ptype == PUBREL:
        return packet(PUBCOMP, 0, body[:2])
    if ptype == PUBREC:  # client acking a QoS2 message we (cloud) sent earlier
        return packet(PUBREL, 2, body[:2])
    if ptype == SUBSCRIBE:
        pid, subs = topics_of(ptype, body, level)
        codes = bytes(min(o & 3, 2) for _, o in subs)
        return packet(SUBACK, 0, struct.pack("!H", pid) + (b"\x00" if v5 else b"") + codes)
    if ptype == UNSUBSCRIBE:
        pid, subs = topics_of(ptype, body, level)
        tail = (b"\x00" + bytes(len(subs))) if v5 else b""
        return packet(UNSUBACK, 0, struct.pack("!H", pid) + tail)
    return None  # PUBACK / PUBCOMP from client need no answer


def ack_key(ptype: int, body: bytes):
    """Key matching a cloud answer to the request it answers."""
    if ptype == PINGRESP:
        return (PINGRESP, 0)
    if ptype in (PUBACK, PUBREC, PUBREL, PUBCOMP, SUBACK, UNSUBACK) and len(body) >= 2:
        return (ptype, struct.unpack_from("!H", body, 0)[0])
    return (ptype, -1)


def fake_connack(level: int) -> bytes:
    return packet(CONNACK, 0, b"\x00\x00\x00" if level == 5 else b"\x00\x00")


# --------------------------------------------------------------------------
# Vendor application protocol (Adlar/Dotel, learned from real traffic)
#
#   module -> /<pk>/<dk>/upraw/post        {"method":M,"id":ID,"params":{...},"version":"1.0"}
#   cloud  -> /<pk>/<dk>/upraw/post_reply  {"method":M,"crc":999,"id":ID,"params":{"code":"200"},"version":"2.0"}
#   and for M == "thing.time.sync" also
#   cloud  -> /<pk>/<dk>/module/post       {"code":"200","method":"thing.time.sync","crc":C,"id":ID,
#              "params":{"temp":9999,"week":W,"zonetime":LOCAL_EPOCH,"time":"Y-m-d H:M:S",
#                        "zonetype":2,"cloud_status":0,"timestamp":UTC_EPOCH},"version":"1.0"}
#   crc = byte sum of the compact "params" JSON text.
# --------------------------------------------------------------------------

def _dumps(obj) -> str:
    return json.dumps(obj, separators=(",", ":"), ensure_ascii=False)


def _crc(params_text: str) -> int:
    return sum(params_text.encode())


def _msg(head: dict, params: dict, tail: dict) -> bytes:
    """Build a message with the vendor's key order and a correct crc."""
    ptext = _dumps(params)
    head = dict(head)
    head["crc"] = _crc(ptext)
    body = _dumps(head)[:-1] + f',"params":{ptext},' + _dumps(tail)[1:]
    return body.encode()


class CloudEmulator:
    """Answers the module's application messages the way the cloud does."""

    def __init__(self):
        # Learned from the last real time-sync reply; defaults are what the cloud sent on 2026-12-01.
        self.time_template = {"temp": 9999, "week": 0, "zonetime": 0, "time": "", "zonetype": 2,
                              "cloud_status": 0, "timestamp": 0}
        self.utc_offset = None  # seconds, zonetime - timestamp as the cloud reports it
        self._load()

    # The container has no timezone data, so the cloud's last time-sync reply is
    # saved to LOG_DIR and reused after a restart during an outage.
    def _path(self):
        return os.path.join(LOG_DIR, "cloud_time_template.json") if LOG_DIR else None

    def _load(self):
        try:
            with open(self._path()) as f:
                saved = json.load(f)
            self.time_template, self.utc_offset = saved["params"], saved["utc_offset"]
        except Exception:
            pass

    def _save(self):
        try:
            if self._path():
                with open(self._path(), "w") as f:
                    json.dump({"params": self.time_template, "utc_offset": self.utc_offset}, f)
        except OSError:
            pass

    def learn(self, topic: str, payload: bytes):
        if not topic.endswith("/module/post"):
            return
        try:
            d = json.loads(payload)
            if d.get("method") == "thing.time.sync" and isinstance(d.get("params"), dict):
                prm = d["params"]
                self.time_template = dict(prm)
                if "zonetime" in prm and "timestamp" in prm:
                    self.utc_offset = int(prm["zonetime"]) - int(prm["timestamp"])
                self._save()
        except Exception:
            pass

    def replies(self, topic: str, payload: bytes):
        """[(topic, payload)] the cloud would send for this module publish."""
        if not topic.endswith("/upraw/post"):
            return []
        try:
            d = json.loads(payload)
            method, mid = d["method"], d["id"]
        except Exception:
            return []
        out = [(topic + "_reply", _msg({"method": method}, {"code": "200"}, {"version": "2.0"})
                .replace(b',"params"', b',"id":' + json.dumps(mid).encode() + b',"params"', 1))]
        if method == "thing.time.sync":
            now = int(time.time())
            off = self.utc_offset if self.utc_offset is not None else (time.localtime().tm_gmtoff or 0)
            local = now + off
            prm = dict(self.time_template)
            prm.update({
                "week": int(time.strftime("%w", time.gmtime(local))),  # 0 = Sunday (cloud sent 2 on a Tuesday)
                "zonetime": local,
                "time": time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(local)),
                "timestamp": now,
            })
            ptext = _dumps(prm)
            # %-format keeps the vendor's exact byte layout readable (no brace escaping)
            body = ('{"code":"200","method":"thing.time.sync","crc":%d,"id":%s,"params":%s,"version":"1.0"}'  # noqa: UP031
                    % (_crc(ptext), json.dumps(mid), ptext))
            out.append((topic.rsplit("/upraw/post", 1)[0] + "/module/post", body.encode()))
        return out


emulator = CloudEmulator()


# --------------------------------------------------------------------------
# Upstream address resolution (bypasses the Pi-hole override)
# --------------------------------------------------------------------------

def _dns_query_a(name: str, server: str, timeout: float = 3.0):
    qid = random.randint(0, 0xFFFF)
    q = struct.pack("!HHHHHH", qid, 0x0100, 1, 0, 0, 0)
    for label in name.rstrip(".").split("."):
        q += bytes([len(label)]) + label.encode()
    q += b"\x00" + struct.pack("!HH", 1, 1)
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        s.settimeout(timeout)
        s.sendto(q, (server, 53))
        resp, _ = s.recvfrom(4096)
    rid, rflags, qd, an, _, _ = struct.unpack_from("!HHHHHH", resp, 0)
    if rid != qid or rflags & 0x000F:
        return []

    def skip_name(i):
        while True:
            ln = resp[i]
            if ln == 0:
                return i + 1
            if ln & 0xC0 == 0xC0:
                return i + 2
            i += ln + 1

    i = 12
    for _ in range(qd):
        i = skip_name(i) + 4
    ips = []
    for _ in range(an):
        i = skip_name(i)
        rtype, _, _, rdlen = struct.unpack_from("!HHIH", resp, i)
        i += 10
        if rtype == 1 and rdlen == 4:
            ips.append(socket.inet_ntoa(resp[i:i + 4]))
        i += rdlen
    return ips


async def resolve_upstream() -> str:
    loop = asyncio.get_running_loop()
    for server in PUBLIC_DNS:
        try:
            ips = await loop.run_in_executor(None, _dns_query_a, REAL_HOSTNAME, server)
            if ips:
                return random.choice(ips)
        except Exception as e:
            log.debug("public DNS %s failed: %s", server, e)
    return UPSTREAM_FALLBACK  # resolved by the system resolver on connect


# --------------------------------------------------------------------------
# Local mirror (minimal QoS0 publisher, no dependencies)
# --------------------------------------------------------------------------

class Mirror:
    def __init__(self):
        self.writer = None
        self.lock = asyncio.Lock()

    async def _connect(self):
        r, w = await asyncio.wait_for(asyncio.open_connection(MIRROR_HOST, MIRROR_PORT), 5)
        body = enc_str(b"MQTT") + b"\x04\x02" + struct.pack("!H", 0) + enc_str(b"heatpump-proxy-mirror")
        w.write(packet(CONNECT, 0, body))
        await w.drain()
        ptype, _, b, _ = await asyncio.wait_for(read_packet(r), 5)
        if ptype != CONNACK or b[1] != 0:
            w.close()
            raise ConnectionError("mirror broker refused connection")
        self.writer = w
        log.info("mirror: connected to %s:%d", MIRROR_HOST, MIRROR_PORT)

    async def publish(self, topic: str, payload: bytes, retain: bool = True):
        if not MIRROR_HOST:
            return
        async with self.lock:
            for attempt in (1, 2):
                try:
                    if self.writer is None or self.writer.is_closing():
                        await self._connect()
                    self.writer.write(packet(PUBLISH, 1 if retain else 0, enc_str(topic.encode()) + payload))
                    await self.writer.drain()
                    return
                except Exception as e:
                    self.writer = None
                    if attempt == 2:
                        log.debug("mirror: publish failed: %s", e)


mirror = Mirror()


# --------------------------------------------------------------------------
# Traffic log (daily JSONL files) and statistics
# --------------------------------------------------------------------------

class Hub:
    """Recent records + live subscribers (Server-Sent Events) for the web UI."""

    def __init__(self):
        self.recent = collections.deque(maxlen=RECENT_MAX)
        self.subscribers = set()

    def push(self, rec: dict):
        self.recent.append(rec)
        for q in list(self.subscribers):
            try:
                q.put_nowait(rec)
            except asyncio.QueueFull:
                self.subscribers.discard(q)


hub = Hub()
SESSIONS = set()
CONTROL = {"force_offline": False,
           # Answer the module's application messages (post_reply, time sync) while the cloud is away.
           "emulate_replies": env("EMULATE_REPLIES", "1").lower() not in ("0", "false", "no", "off")}


class TrafficLog:
    """One JSON object per line in LOG_DIR/traffic-YYYY-MM-DD.jsonl.

    Events: connect / disconnect / cloud (online|offline) / publish.
    Publish payloads are stored as text when they are UTF-8, else as hex.
    """

    def __init__(self):
        self.day = None
        self.fh = None

    def _file(self):
        today = datetime.date.today().isoformat()
        if today != self.day:
            if self.fh:
                self.fh.close()
            os.makedirs(LOG_DIR, exist_ok=True)
            self.fh = open(os.path.join(LOG_DIR, f"traffic-{today}.jsonl"), "a", buffering=1)
            self.day = today
            self._prune()
        return self.fh

    def _prune(self):
        cutoff = (datetime.date.today() - datetime.timedelta(days=LOG_KEEP_DAYS)).isoformat()
        for name in os.listdir(LOG_DIR):
            if name.startswith("traffic-") and name[8:18] < cutoff:
                try:
                    os.remove(os.path.join(LOG_DIR, name))
                except OSError:
                    pass

    def write(self, event: str, **fields):
        rec = {"ts": datetime.datetime.now().astimezone().isoformat(timespec="milliseconds"), "event": event}
        rec.update(fields)
        hub.push(rec)
        if not LOG_DIR:
            return
        try:
            self._file().write(json.dumps(rec, ensure_ascii=False) + "\n")
        except OSError as e:
            log.warning("traffic log write failed: %s", e)


traffic = TrafficLog()


def payload_field(payload: bytes) -> dict:
    try:
        return {"payload": payload.decode("utf-8")}
    except UnicodeDecodeError:
        return {"payload_hex": payload.hex()}


# --------------------------------------------------------------------------
# Message format catalogue
# --------------------------------------------------------------------------

def _jtype(v) -> str:
    if isinstance(v, bool):
        return "bool"
    return {int: "int", float: "float", str: "str", list: "list", dict: "dict"}.get(type(v), "null")


def topic_shape(topic: str) -> str:
    """Vendor topics are /<productKey>/<deviceKey>/...; keep only the generic part."""
    parts = topic.split("/")
    if len(parts) >= 4 and parts[0] == "":
        parts[1], parts[2] = "<pk>", "<dk>"
    return "/".join(parts)


def message_shape(direction: str, topic: str, payload: bytes) -> dict:
    """What identifies a message format: everything except the values."""
    shape = {"dir": direction, "topic": topic_shape(topic)}
    try:
        d = json.loads(payload)
    except (ValueError, UnicodeDecodeError):
        try:
            payload.decode("utf-8")
            shape["kind"] = "text"
        except UnicodeDecodeError:
            shape["kind"] = "binary"
        return shape
    if not isinstance(d, dict):
        shape["kind"] = "json-" + _jtype(d)
        return shape
    shape["kind"] = "json"
    shape["method"] = d.get("method")
    shape["envelope"] = [f"{k}:{_jtype(v)}" for k, v in d.items()]  # order matters: the vendor's is fixed
    if isinstance(d.get("params"), dict):
        shape["params"] = sorted(f"{k}:{_jtype(v)}" for k, v in d["params"].items())
    return shape


class FormatCatalog:
    """Every distinct message format seen, saved to LOG_DIR/formats.json.

    A format not seen before is flagged as new until it is marked reviewed
    in the web UI. On first start the catalogue is filled from the existing
    traffic logs, and those formats count as already known.
    """

    EXAMPLE_MAX = 4000

    def __init__(self):
        self.formats = {}   # id -> entry
        self.dirty = False

    def _path(self):
        return os.path.join(LOG_DIR, "formats.json") if LOG_DIR else None

    @staticmethod
    def shape_id(shape: dict) -> str:
        return hashlib.sha1(json.dumps(shape, sort_keys=True).encode()).hexdigest()[:10]

    def load(self):
        path = self._path()
        if not path:
            return
        if os.path.exists(path):
            try:
                with open(path) as f:
                    self.formats = {e["id"]: e for e in json.load(f)["formats"]}
                log.info("message formats: %d known (%d new)", len(self.formats), self.new_count())
            except (OSError, ValueError, KeyError) as e:
                log.warning("could not read %s (%s); starting an empty catalogue", path, e)
            return
        self.bootstrap()

    def bootstrap(self):
        """Build the baseline from the traffic logs already on disk."""
        if not os.path.isdir(LOG_DIR):
            return
        t0, n = time.monotonic(), 0
        for name in sorted(os.listdir(LOG_DIR)):
            if not LOG_NAME.match(name):
                continue
            try:
                with open(os.path.join(LOG_DIR, name), encoding="utf-8", errors="replace") as f:
                    for line in f:
                        try:
                            rec = json.loads(line)
                        except ValueError:
                            continue
                        if rec.get("event") != "publish" or rec.get("emulated"):
                            continue
                        pl = (rec["payload"].encode() if "payload" in rec
                              else bytes.fromhex(rec.get("payload_hex", "")))
                        self.observe(rec.get("dir", "?"), rec.get("topic", ""), pl, ts=rec.get("ts"), live=False)
                        n += 1
            except OSError as e:
                log.warning("format bootstrap: %s: %s", name, e)
        self.save()
        log.info("message formats: baseline of %d formats from %d logged messages (%.1fs)",
                 len(self.formats), n, time.monotonic() - t0)

    def save(self):
        path = self._path()
        if not path:
            return
        try:
            os.makedirs(LOG_DIR, exist_ok=True)
            tmp = path + ".tmp"
            with open(tmp, "w") as f:
                json.dump({"version": 1, "formats": list(self.formats.values())}, f, ensure_ascii=False, indent=1)
            os.replace(tmp, path)
            self.dirty = False
        except OSError as e:
            log.warning("could not save %s: %s", path, e)

    def new_count(self) -> int:
        return sum(1 for e in self.formats.values() if e.get("new"))

    def _closest(self, shape: dict):
        """The most similar known format (same direction, topic and method) and how this one differs."""
        mine = set(shape.get("params", []))
        best, best_score = None, -1.0
        for e in self.formats.values():
            s = e["shape"]
            if (s["dir"], s["topic"], s.get("method")) != (shape["dir"], shape["topic"], shape.get("method")):
                continue
            theirs = set(s.get("params", []))
            score = len(mine & theirs) / (len(mine | theirs) or 1)
            if score > best_score:
                best, best_score = e, score
        if not best:
            return None
        theirs = set(best["shape"].get("params", []))
        diff = {"id": best["id"], "added": sorted(mine - theirs), "removed": sorted(theirs - mine)}
        if best["shape"].get("envelope") != shape.get("envelope"):
            diff["envelope"] = best["shape"].get("envelope")
        return diff

    def observe(self, direction: str, topic: str, payload: bytes, ts: str = None, live: bool = True):
        """Count a message; returns (entry, created) where created is True for a format not seen before."""
        shape = message_shape(direction, topic, payload)
        fid = self.shape_id(shape)
        ts = ts or datetime.datetime.now().astimezone().isoformat(timespec="milliseconds")
        example = payload.decode("utf-8", errors="replace")[:self.EXAMPLE_MAX]
        e = self.formats.get(fid)
        if e:
            e["count"] += 1
            e["last_seen"] = ts
            e["example_last"] = example
            self.dirty = True
            return e, False
        e = {"id": fid, "shape": shape, "count": 1, "first_seen": ts, "last_seen": ts,
             "new": live, "note": "", "source": "live" if live else "logs",
             "closest": self._closest(shape) if live else None,
             "example_first": example, "example_last": example}
        self.formats[fid] = e
        self.dirty = True
        if live:
            self.announce(e)
        return e, True

    def announce(self, e: dict):
        s, c = e["shape"], e["closest"]
        detail = ""
        if c:
            added, removed = ",".join(c["added"]) or "none", ",".join(c["removed"]) or "none"
            detail = f" (vs {c['id']}: +{added} -{removed})"
        log.warning("NEW message format %s: %s %s %s%s", e["id"], s["dir"], s["topic"], s.get("method") or s["kind"], detail)
        traffic.write("format", id=e["id"], dir=s["dir"], topic=s["topic"], method=s.get("method"),
                      kind=s["kind"], params=s.get("params"), closest=c)
        if MIRROR_HOST:
            asyncio.ensure_future(mirror.publish(f"{MIRROR_PREFIX}/proxy/new_format",
                                                 json.dumps({k: e[k] for k in ("id", "shape", "first_seen", "closest",
                                                                               "example_first")}).encode(),
                                                 retain=False))
        self.save()

    def review(self, fid: str, action: str, note: str = None) -> dict:
        targets = list(self.formats.values()) if fid == "all" else [self.formats[fid]]  # KeyError -> 404
        for e in targets:
            if action == "ack":
                e["new"] = False
            elif action == "unack":
                e["new"] = True
            elif action == "note":
                e["note"] = (note or "").strip()[:500]
            else:
                raise KeyError(action)
        self.save()
        return {"ok": True, "updated": len(targets), "new": self.new_count()}


catalog = FormatCatalog()


class Stats:
    def __init__(self):
        self.started = time.time()
        self.cloud = "unknown"
        self.cloud_since = time.time()
        self.offline_seconds = 0.0
        self.module_connected = False
        self.counts = {"up": 0, "down": 0, "faked_acks": 0, "emulated_replies": 0, "cloud_drops": 0, "module_connects": 0}
        self.last = {"up": None, "down": None}

    def set_cloud(self, state: str):
        if state == self.cloud:
            return
        now = time.time()
        if self.cloud == "offline":
            self.offline_seconds += now - self.cloud_since
        if state == "offline":
            self.counts["cloud_drops"] += 1
        self.cloud, self.cloud_since = state, now
        traffic.write("cloud", state=state)
        asyncio.ensure_future(mirror.publish(f"{MIRROR_PREFIX}/proxy/cloud", state.encode()))

    def snapshot(self) -> dict:
        now = time.time()
        off = self.offline_seconds + (now - self.cloud_since if self.cloud == "offline" else 0)

        def iso(t):
            return datetime.datetime.fromtimestamp(t).astimezone().isoformat(timespec="seconds") if t else None

        return {
            "cloud": self.cloud,
            "cloud_since": iso(self.cloud_since),
            "module_connected": self.module_connected,
            "messages_up": self.counts["up"],
            "messages_down": self.counts["down"],
            "last_up": iso(self.last["up"]),
            "last_down": iso(self.last["down"]),
            "faked_acks": self.counts["faked_acks"],
            "emulated_replies": self.counts["emulated_replies"],
            "cloud_drops": self.counts["cloud_drops"],
            "module_connects": self.counts["module_connects"],
            "offline_seconds_total": round(off),
            "uptime_seconds": round(now - self.started),
        }


stats = Stats()


async def stats_publisher():
    while True:
        await asyncio.sleep(STATS_INTERVAL)
        if catalog.dirty:
            catalog.save()  # counts and last-seen times; new formats are saved at once
        snap = stats.snapshot()
        await mirror.publish(f"{MIRROR_PREFIX}/proxy/stats", json.dumps(snap).encode())
        log.info("stats: cloud=%s module=%s up=%d down=%d faked_acks=%d",
                 snap["cloud"], "connected" if snap["module_connected"] else "disconnected",
                 snap["messages_up"], snap["messages_down"], snap["faked_acks"])


# --------------------------------------------------------------------------
# One module connection
# --------------------------------------------------------------------------

class Session:
    def __init__(self, reader, writer, tls: bool):
        self.cr, self.cw = reader, writer
        self.tls = tls
        self.peer = writer.get_extra_info("peername")
        self.level = 4
        self.connect_raw = b""
        self.sub_packets = []          # raw SUBSCRIBE/UNSUBSCRIBE in order, for replay
        self.up_r = self.up_w = None   # upstream streams when online
        self.up_task = None
        self.swallow = set()           # (ptype, pid) of acks for replayed packets
        # Requests forwarded to the cloud and not yet answered:
        # (ack type, packet id) -> (time sent, fake answer to give if the cloud stays silent)
        self.pending = {}
        self.closed = False
        self.online_event = asyncio.Event()
        self.kick = asyncio.Event()
        self.upstream_addr = None

    # ---- upstream management ----

    async def open_upstream(self):
        host = await resolve_upstream()
        port = UPSTREAM_TLS_PORT if self.tls else UPSTREAM_PLAIN_PORT
        ctx = None
        if self.tls:
            # The vendor's certificate is expired, so verification is disabled.
            ctx = ssl.create_default_context()
            ctx.check_hostname = False
            ctx.verify_mode = ssl.CERT_NONE
        r, w = await asyncio.wait_for(
            asyncio.open_connection(host, port, ssl=ctx,
                                    server_hostname=REAL_HOSTNAME if self.tls else None),
            CONNECT_TIMEOUT)
        sock = w.get_extra_info("socket")
        if sock is not None:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
        w.write(self.connect_raw)
        await w.drain()
        ptype, _, body, raw = await asyncio.wait_for(read_packet(r), CONNECT_TIMEOUT)
        if ptype != CONNACK:
            w.close()
            raise ConnectionError(f"expected CONNACK, got {NAMES.get(ptype)}")
        return r, w, body, raw, host, port

    def go_offline(self, reason: str):
        if self.up_w is None or self.closed:
            return
        log.warning("%s: cloud connection lost (%s) -> emulating broker", self.peer, reason)
        try:
            self.up_w.close()
        except Exception:
            pass
        self.up_r = self.up_w = None
        self.online_event.clear()
        stats.set_cloud("offline")
        # Answer everything the cloud left unanswered, so the module never waits.
        flushed = 0
        for _, reply in self.pending.values():
            self.cw.write(reply)
            flushed += 1
        self.pending.clear()
        if flushed:
            stats.counts["faked_acks"] += flushed
            log.info("%s: answered %d request(s) the cloud left open", self.peer, flushed)

    def go_online(self, r, w):
        self.up_r, self.up_w = r, w
        self.online_event.set()
        self.up_task = asyncio.ensure_future(self.upstream_reader(r, w))
        stats.set_cloud("online")

    def close(self, reason: str):
        """Close this session from outside (it ends via its own read loop)."""
        self.closed = True
        self.close_reason = reason
        SESSIONS.discard(self)
        for w in (self.up_w, self.cw):
            if w:
                try:
                    w.close()
                except Exception:
                    pass
        self.up_r = self.up_w = None

    async def upstream_reader(self, r, w):
        try:
            while True:
                ptype, flags, body, raw = await read_packet(r)
                self.pending.pop(ack_key(ptype, body), None)
                if ptype in (SUBACK, UNSUBACK):
                    key = (ptype, struct.unpack_from("!H", body, 0)[0])
                    if key in self.swallow:
                        self.swallow.discard(key)
                        continue
                if ptype == PUBLISH:
                    self.record_publish("down", flags, body)
                    try:
                        t, _, _, pl = parse_publish(flags, body, self.level)
                        emulator.learn(t.decode(errors="replace"), pl)
                    except Exception:
                        pass
                log.debug("%s: cloud -> module %s", self.peer, NAMES.get(ptype))
                self.cw.write(raw)
                await self.cw.drain()
        except (asyncio.IncompleteReadError, ConnectionError, OSError, ValueError) as e:
            if self.up_w is w:
                self.go_offline(type(e).__name__)

    async def reconnector(self):
        delay = RETRY_MIN
        while not self.closed:
            if self.up_w is not None:
                await asyncio.sleep(1)
                delay = RETRY_MIN
                continue
            try:
                await asyncio.wait_for(self.kick.wait(), delay)
            except TimeoutError:
                pass
            self.kick.clear()
            if self.closed:
                return
            if CONTROL["force_offline"]:
                delay = 1
                continue
            try:
                r, w, body, _, host, port = await self.open_upstream()
                if self.closed:
                    w.close()
                    return
                if len(body) < 2 or body[1] != 0:
                    w.close()
                    raise ConnectionError(f"cloud refused CONNECT (code {body[1] if len(body) > 1 else '?'})")
                for raw in self.sub_packets:
                    ptype = raw[0] >> 4
                    _, _, b, _ = await read_packet(_bytes_reader(raw))
                    pid = struct.unpack_from("!H", b, 0)[0]
                    self.swallow.add((SUBACK if ptype == SUBSCRIBE else UNSUBACK, pid))
                    w.write(raw)
                await w.drain()
                log.info("%s: cloud reachable again (%s:%d) -> relaying, replayed %d subscription packet(s)",
                         self.peer, host, port, len(self.sub_packets))
                self.upstream_addr = f"{host}:{port}"
                self.go_online(r, w)
            except Exception as e:
                log.info("%s: cloud still unreachable: %s (retry in %.0fs)", self.peer, e or type(e).__name__,
                         min(delay * 2, RETRY_MAX))
                delay = min(delay * 2, RETRY_MAX)

    async def ack_watchdog(self):
        while not self.closed:
            await asyncio.sleep(0.5)
            now = time.monotonic()
            late = [k for k, (t, _) in self.pending.items() if now - t > PING_TIMEOUT]
            if late and self.up_w is not None:
                self.go_offline(f"no {NAMES[late[0][0]]} from cloud within {PING_TIMEOUT:.0f}s")
                await self.cw.drain()

    def emulate_cloud(self, flags: int, body: bytes):
        """Send the application-level replies the cloud would have sent."""
        if not CONTROL["emulate_replies"]:
            return
        try:
            topic, _, _, payload = parse_publish(flags, body, self.level)
        except Exception:
            return
        for t, pl in emulator.replies(topic.decode(errors="replace"), payload):
            tb = t.encode()
            pub_body = enc_str(tb) + (b"\x00" if self.level == 5 else b"") + pl
            self.cw.write(packet(PUBLISH, 0, pub_body))
            stats.counts["emulated_replies"] += 1
            traffic.write("publish", dir="down", topic=t, qos=0, retain=False, cloud=stats.cloud,
                          emulated=True, payload=pl.decode())

    # ---- logging / mirroring ----

    def record_publish(self, direction: str, flags: int, body: bytes):
        try:
            topic, qos, _, payload = parse_publish(flags, body, self.level)
        except Exception as e:
            log.debug("publish parse failed: %s", e)
            return
        t = topic.decode(errors="replace")
        stats.counts[direction] += 1
        stats.last[direction] = time.time()
        fmt = {}
        try:
            # Before the publish record, so a "format" event precedes the first message of a new format.
            fmt = {"fmt": catalog.observe(direction, t, payload)[0]["id"]}
        except Exception as e:  # never let bookkeeping break the relay
            log.warning("format catalogue: %s", e)
        traffic.write("publish", dir=direction, topic=t, qos=qos, retain=bool(flags & 1),
                      cloud=stats.cloud, **fmt, **payload_field(payload))
        log.debug("%s: %s %s %r", self.peer, direction, t, payload[:200])
        if MIRROR_HOST:
            asyncio.ensure_future(mirror.publish(f"{MIRROR_PREFIX}/{direction}/{t.lstrip('/')}", payload))

    # ---- main ----

    async def run(self):
        tasks = []
        try:
            ptype, _, body, raw = await asyncio.wait_for(read_packet(self.cr), 30)
            if ptype != CONNECT:
                log.warning("%s: first packet was %s, closing", self.peer, NAMES.get(ptype))
                return
            info = parse_connect(body)
            self.level, self.connect_raw = info["level"], raw
            # Like a real broker: a new CONNECT with the same client id takes over,
            # the older session (usually a dead TCP connection) is closed. Otherwise
            # both sessions log in to the cloud and keep kicking each other off.
            for old in [o for o in SESSIONS if getattr(o, "client_id", None) == info["client_id"]]:
                log.info("%s: replaces older session from %s for the same client id", self.peer, old.peer)
                old.close("replaced by a new connection")
            stats.module_connected = True
            SESSIONS.add(self)
            self.client_id = info["client_id"]
            self.connected_at = time.time()
            stats.counts["module_connects"] += 1
            traffic.write("connect", peer=str(self.peer[0]), tls=self.tls, client_id=info["client_id"],
                          protocol=f'{info["proto"]} v{info["level"]}', keepalive=info["keepalive"])
            log.info("%s: module CONNECT via %s (client_id=%s, %s v%d, keepalive=%ds, user=%s)",
                     self.peer, "TLS" if self.tls else "plain", info["client_id"], info["proto"],
                     info["level"], info["keepalive"], info["has_user"])

            try:
                if CONTROL["force_offline"]:
                    raise ConnectionError("offline mode forced from the web UI")
                r, w, _, connack, host, port = await self.open_upstream()
                self.upstream_addr = f"{host}:{port}"
                log.info("%s: relaying to cloud %s:%d", self.peer, host, port)
                self.cw.write(connack)
                self.go_online(r, w)
            except Exception as e:
                log.warning("%s: cloud unreachable (%s) -> emulating broker", self.peer, e or type(e).__name__)
                self.cw.write(fake_connack(self.level))
                stats.set_cloud("offline")
            await self.cw.drain()

            tasks = [asyncio.ensure_future(self.reconnector()),
                     asyncio.ensure_future(self.ack_watchdog())]

            # MQTT 3.1.1 §3.1.2.10: drop a client that is silent for 1.5x its keepalive.
            idle_limit = info["keepalive"] * 1.5 if info["keepalive"] else None
            while True:
                try:
                    ptype, flags, body, raw = await asyncio.wait_for(read_packet(self.cr), idle_limit)
                except TimeoutError:
                    self.close_reason = f"module silent for {idle_limit:.0f}s"
                    log.info("%s: %s, closing", self.peer, self.close_reason)
                    return
                log.debug("%s: module -> %s %s", self.peer, "cloud" if self.up_w else "proxy", NAMES.get(ptype))
                if ptype == PUBLISH:
                    self.record_publish("up", flags, body)
                elif ptype in (SUBSCRIBE, UNSUBSCRIBE):
                    self.sub_packets.append(raw)
                    _, subs = topics_of(ptype, body, self.level)
                    log.info("%s: module %s %s", self.peer, NAMES[ptype],
                             ", ".join(t.decode(errors="replace") for t, _ in subs))
                elif ptype == DISCONNECT:
                    log.info("%s: module sent DISCONNECT", self.peer)
                    if self.up_w:
                        self.up_w.write(raw)
                        await self.up_w.drain()
                    return

                if self.up_w is not None:
                    try:
                        reply = fake_reply(ptype, flags, body, self.level)
                        if reply:
                            self.pending[ack_key(reply[0] >> 4, reply[2:])] = (time.monotonic(), reply)
                        self.up_w.write(raw)
                        await self.up_w.drain()
                        continue
                    except (ConnectionError, OSError) as e:
                        self.go_offline(type(e).__name__)
                reply = fake_reply(ptype, flags, body, self.level)
                if reply:
                    self.cw.write(reply)
                    if ptype != PINGREQ:
                        stats.counts["faked_acks"] += 1
                if ptype == PUBLISH:
                    self.emulate_cloud(flags, body)
                await self.cw.drain()
        except (TimeoutError, asyncio.IncompleteReadError, ConnectionError, OSError) as e:
            log.info("%s: module disconnected (%s)", self.peer, type(e).__name__)
        except Exception:
            log.exception("%s: unexpected error", self.peer)
        finally:
            self.closed = True
            SESSIONS.discard(self)
            stats.module_connected = bool(SESSIONS)
            if self.connect_raw:  # ignore port scans / connections that never sent CONNECT
                traffic.write("disconnect", peer=str(self.peer[0]),
                              reason=getattr(self, "close_reason", None))
            for t in tasks + ([self.up_task] if self.up_task else []):
                t.cancel()
            for w in (self.up_w, self.cw):
                if w:
                    try:
                        w.close()
                    except Exception:
                        pass


# --------------------------------------------------------------------------
# Web UI / HTTP API (stdlib, LAN use only, no authentication)
# --------------------------------------------------------------------------

def status_payload() -> dict:
    snap = stats.snapshot()
    snap["force_offline"] = CONTROL["force_offline"]
    snap["emulate_replies"] = CONTROL["emulate_replies"]
    snap["upstream_host"] = REAL_HOSTNAME
    snap["sessions"] = [{
        "peer": str(s.peer[0]),
        "client_id": getattr(s, "client_id", None),
        "tls": s.tls,
        "connected_since": datetime.datetime.fromtimestamp(s.connected_at).astimezone().isoformat(timespec="seconds")
        if getattr(s, "connected_at", None) else None,
        "cloud": "relaying" if s.up_w else "emulated",
        "upstream": s.upstream_addr if s.up_w else None,
        "subscriptions": len(s.sub_packets),
    } for s in SESSIONS]
    snap["mirror"] = f"{MIRROR_HOST}:{MIRROR_PORT}" if MIRROR_HOST else None
    snap["log_dir"] = LOG_DIR or None
    snap["formats_known"] = len(catalog.formats)
    snap["formats_new"] = catalog.new_count()
    return snap


def control(action: str) -> str:
    if action == "offline":
        CONTROL["force_offline"] = True
        for s in list(SESSIONS):
            s.go_offline("offline mode forced from the web UI")
        traffic.write("control", action="force_offline")
        return "offline mode forced"
    if action == "online":
        CONTROL["force_offline"] = False
        for s in list(SESSIONS):
            s.kick.set()
        traffic.write("control", action="resume_cloud")
        return "relaying to cloud again (reconnecting)"
    if action in ("emulation-on", "emulation-off"):
        CONTROL["emulate_replies"] = action == "emulation-on"
        traffic.write("control", action=action.replace("-", "_"))
        log.info("reply emulation %s", "enabled" if CONTROL["emulate_replies"] else "disabled")
        return f"reply emulation {'on' if CONTROL['emulate_replies'] else 'off'}"
    if action == "reconnect":
        for s in list(SESSIONS):
            s.kick.set()
        return "reconnect requested"
    raise KeyError(action)


LOG_NAME = re.compile(r"^traffic-\d{4}-\d{2}-\d{2}\.jsonl$")


async def http_handler(reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
    def respond(code: int, body, ctype="application/json", extra=""):
        if not isinstance(body, (bytes, bytearray)):
            body = (json.dumps(body) if ctype == "application/json" else str(body)).encode()
        reason = {200: "OK", 400: "Bad Request", 404: "Not Found", 405: "Method Not Allowed"}.get(code, "OK")
        writer.write(f"HTTP/1.1 {code} {reason}\r\nContent-Type: {ctype}\r\nContent-Length: {len(body)}\r\n"
                     f"Cache-Control: no-store\r\nConnection: close\r\n{extra}\r\n".encode() + body)

    try:
        head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 10)
        method, target, _ = head.split(b"\r\n", 1)[0].decode("latin-1").split(" ", 2)
        path, _, query = target.partition("?")
        params = dict(kv.partition("=")[::2] for kv in query.split("&") if kv)

        if method == "GET" and path in ("/", "/index.html"):
            with open(os.path.join(WEB_DIR, "index.html"), "rb") as f:
                respond(200, f.read(), "text/html; charset=utf-8")
        elif method == "GET" and path == "/api/status":
            respond(200, status_payload())
        elif method == "GET" and path == "/api/recent":
            n = min(int(params.get("n", "500") or 500), RECENT_MAX)
            respond(200, list(hub.recent)[-n:])
        elif method == "GET" and path == "/api/events":
            writer.write(b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nCache-Control: no-store\r\n"
                         b"Connection: keep-alive\r\nX-Accel-Buffering: no\r\n\r\n: connected\n\n")
            await writer.drain()
            q = asyncio.Queue(maxsize=1000)
            hub.subscribers.add(q)
            try:
                while True:
                    try:
                        rec = await asyncio.wait_for(q.get(), 15)
                        writer.write(b"data: " + json.dumps(rec, ensure_ascii=False).encode() + b"\n\n")
                    except TimeoutError:
                        writer.write(b": keepalive\n\n")
                    await writer.drain()
                    if q not in hub.subscribers:
                        return  # too slow, client will reconnect
            finally:
                hub.subscribers.discard(q)
        elif path.startswith("/api/cloud/"):
            if method != "POST":
                respond(405, {"error": "use POST"})
            else:
                try:
                    respond(200, {"ok": True, "message": control(path.rsplit("/", 1)[1])})
                except KeyError:
                    respond(404, {"error": "unknown action"})
        elif method == "GET" and path == "/api/formats":
            fs = sorted(catalog.formats.values(), key=lambda e: e["first_seen"], reverse=True)
            respond(200, {"known": len(fs), "new": catalog.new_count(), "formats": fs})
        elif path.startswith("/api/formats/"):
            # POST /api/formats/<id|all>/<ack|unack|note>; a note is the request body (plain text)
            parts = path.split("/")
            if method != "POST" or len(parts) != 5:
                respond(405 if method != "POST" else 404, {"error": "use POST /api/formats/<id>/<action>"})
            else:
                m = re.search(rb"(?i)\r\ncontent-length:\s*(\d+)", head)
                n = min(int(m.group(1)), 2000) if m else 0
                body = (await reader.readexactly(n)).decode("utf-8", errors="replace") if n else ""
                try:
                    respond(200, catalog.review(parts[3], parts[4], body))
                except KeyError:
                    respond(404, {"error": "unknown format or action"})
        elif method == "GET" and path == "/api/logs":
            files = []
            if LOG_DIR and os.path.isdir(LOG_DIR):
                for name in sorted(os.listdir(LOG_DIR), reverse=True):
                    if LOG_NAME.match(name):
                        files.append({"name": name, "bytes": os.path.getsize(os.path.join(LOG_DIR, name))})
            respond(200, files)
        elif method == "GET" and path.startswith("/api/logs/"):
            name = path.rsplit("/", 1)[1]
            fp = os.path.join(LOG_DIR, name) if LOG_DIR else ""
            if not LOG_NAME.match(name) or not os.path.isfile(fp):
                respond(404, {"error": "no such log"})
            else:
                with open(fp, "rb") as f:
                    respond(200, f.read(), "application/x-ndjson",
                            f'Content-Disposition: attachment; filename="{name}"\r\n')
        else:
            respond(404, {"error": "not found"})
        await writer.drain()
    except (TimeoutError, asyncio.IncompleteReadError, asyncio.LimitOverrunError, ConnectionError, OSError, ValueError):
        pass
    finally:
        try:
            writer.close()
        except Exception:
            pass


def _bytes_reader(data: bytes) -> asyncio.StreamReader:
    r = asyncio.StreamReader()
    r.feed_data(data)
    r.feed_eof()
    return r


async def main():
    servers = []
    catalog.load()

    async def plain(r, w):
        await Session(r, w, tls=False).run()

    async def tls(r, w):
        await Session(r, w, tls=True).run()

    servers.append(await asyncio.start_server(plain, "0.0.0.0", LISTEN_PLAIN_PORT))
    log.info("listening on :%d (plain MQTT)", LISTEN_PLAIN_PORT)

    if LISTEN_TLS_PORT and os.path.exists(TLS_CERT):
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.minimum_version = ssl.TLSVersion.TLSv1  # small embedded TLS stacks
        try:
            ctx.set_ciphers("DEFAULT:@SECLEVEL=0")
        except ssl.SSLError:
            pass
        ctx.load_cert_chain(TLS_CERT, TLS_KEY)
        servers.append(await asyncio.start_server(tls, "0.0.0.0", LISTEN_TLS_PORT, ssl=ctx))
        log.info("listening on :%d (MQTT over TLS)", LISTEN_TLS_PORT)
    else:
        log.warning("TLS listener disabled (no cert at %s)", TLS_CERT)

    log.info("reply emulation: %s", "on" if CONTROL["emulate_replies"] else "off")
    log.info("upstream: %s (fallback %s), mirror: %s", REAL_HOSTNAME, UPSTREAM_FALLBACK,
             f"{MIRROR_HOST}:{MIRROR_PORT}/{MIRROR_PREFIX}" if MIRROR_HOST else "disabled")
    if WEB_PORT:
        servers.append(await asyncio.start_server(http_handler, "0.0.0.0", WEB_PORT))
        log.info("web UI on :%d", WEB_PORT)
    log.info("traffic log: %s", f"{LOG_DIR}/traffic-YYYY-MM-DD.jsonl (kept {LOG_KEEP_DAYS} days)" if LOG_DIR else "disabled")
    await asyncio.gather(stats_publisher(), *(s.serve_forever() for s in servers))


if __name__ == "__main__":
    asyncio.run(main())
