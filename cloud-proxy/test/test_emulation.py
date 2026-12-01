"""Module-side check: while the proxy is in offline mode, send vendor messages
and count the cloud-style replies. Usage: test_emulation.py host port expect_replies(0|1)"""
import asyncio
import json
import struct
import sys

sys.path.insert(0, "/app")
from proxy import CONNECT, PUBLISH, SUBSCRIBE, enc_str, packet, parse_publish, read_packet

host, port, expect = sys.argv[1], int(sys.argv[2]), sys.argv[3] == "1"
PK, DK = "PRODKEY1", "AABBCCDDEEFF"  # placeholders, not a real device

async def main():
    r, w = await asyncio.open_connection(host, port)
    w.write(packet(CONNECT, 0, enc_str(b"MQTT") + b"\x04\x02" + struct.pack("!H", 60) + enc_str(f"{PK}|{DK}".encode())))
    w.write(packet(SUBSCRIBE, 2, struct.pack("!H", 1) + enc_str(f"/{PK}/{DK}/#".encode()) + b"\x00"))
    for i, m in enumerate(["thing.time.sync", "thing.property.post"]):
        body = json.dumps({"method": m, "id": str(100 + i), "params": {}, "version": "1.0"}, separators=(",", ":"))
        w.write(packet(PUBLISH, 0, enc_str(f"/{PK}/{DK}/upraw/post".encode()) + body.encode()))
    await w.drain()
    got = []
    try:
        while True:
            ptype, flags, body, _ = await asyncio.wait_for(read_packet(r), 2)
            if ptype == PUBLISH:
                t, _, _, pl = parse_publish(flags, body, 4)
                got.append(t.decode().rsplit("/", 2)[-2] + "/" + t.decode().rsplit("/", 1)[-1])
                print("  reply", t.decode(), pl.decode()[:140])
    except TimeoutError:
        pass
    ok = (len(got) == 3) if expect else (len(got) == 0)
    print(f"  {len(got)} replies, expected {'3' if expect else '0'}: {'PASS' if ok else 'FAIL'}")
    sys.exit(0 if ok else 1)

asyncio.run(main())
