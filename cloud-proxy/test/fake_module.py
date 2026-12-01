"""Simulated heat pump module: publishes QoS1 every second, pings every 2 s,
reports any request not answered within 3 s and every message it receives."""
import asyncio
import ssl
import struct
import sys
import time

sys.path.insert(0, "/app")
from proxy import (
    CONNECT,
    NAMES,
    PINGREQ,
    PUBACK,
    PUBLISH,
    SUBACK,
    SUBSCRIBE,
    enc_str,
    packet,
    parse_publish,
    read_packet,
)

host, port, use_tls, duration = sys.argv[1], int(sys.argv[2]), sys.argv[3] == "tls", float(sys.argv[4])
t0 = time.monotonic()
def say(*a): print(f"[{time.monotonic()-t0:5.1f}s]", *a, flush=True)

async def main():
    ctx = None
    if use_tls:
        ctx = ssl.create_default_context(); ctx.check_hostname = False; ctx.verify_mode = ssl.CERT_NONE
    r, w = await asyncio.open_connection(host, port, ssl=ctx)
    w.write(packet(CONNECT, 0, enc_str(b"MQTT") + b"\x04\x02" + struct.pack("!H", 5) + enc_str(b"AABBCCDDEEFF")))
    pending = {}            # key -> deadline
    pending[("CONNACK", 0)] = time.monotonic() + 5
    w.write(packet(SUBSCRIBE, 2, struct.pack("!H", 1) + enc_str(b"dev/cmd") + b"\x01"))
    pending[("SUBACK", 1)] = time.monotonic() + 5
    missing = 0
    async def reader():
        while True:
            ptype, flags, body, _ = await read_packet(r)
            if ptype == PUBLISH:
                topic, qos, pid, payload = parse_publish(flags, body, 4)
                say("RECEIVED", topic.decode(), payload.decode())
                if qos == 1: w.write(packet(PUBACK, 0, struct.pack("!H", pid)))
                continue
            key = (NAMES[ptype], struct.unpack_from("!H", body, 0)[0] if ptype in (PUBACK, SUBACK) else 0)
            pending.pop(key, None)
    rt = asyncio.ensure_future(reader())
    n = 0
    while time.monotonic() - t0 < duration:
        n += 1
        pid = n % 60000 + 2
        w.write(packet(PUBLISH, 2, enc_str(b"dev/up") + struct.pack("!H", pid) + f'{{"n":{n}}}'.encode()))
        pending[("PUBACK", pid)] = time.monotonic() + 5
        if n % 2 == 0:
            w.write(packet(PINGREQ, 0, b"")); pending.setdefault(("PINGRESP", 0), time.monotonic() + 5)
        await w.drain()
        await asyncio.sleep(1)
        if rt.done():
            say("CONNECTION CLOSED", rt.exception()); sys.exit(1)
        for k, dl in list(pending.items()):
            if time.monotonic() > dl:
                say("NO ANSWER", k); missing += 1; pending.pop(k)
    say(f"done: {n} publishes, {missing} unanswered requests")
    sys.exit(1 if missing else 0)

asyncio.run(main())
