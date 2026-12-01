"""Two connections with the same client id: the first must be closed by the proxy.
A third connection with keepalive 2 that stays silent must be closed after ~3 s."""
import asyncio
import struct
import sys
import time

sys.path.insert(0, "/app")
from proxy import CONNECT, enc_str, packet, read_packet

host, port = sys.argv[1], int(sys.argv[2])
def connect_pkt(cid, ka): return packet(CONNECT, 0, enc_str(b"MQTT") + b"\x04\x02" + struct.pack("!H", ka) + enc_str(cid))

async def closed_within(r, secs):
    try:
        while True:
            await asyncio.wait_for(read_packet(r), secs)
    except TimeoutError:
        return False
    except (asyncio.IncompleteReadError, ConnectionError):
        return True

async def main():
    ok = True
    r1, w1 = await asyncio.open_connection(host, port); w1.write(connect_pkt(b"same", 60)); await w1.drain()
    await asyncio.sleep(1)
    r2, w2 = await asyncio.open_connection(host, port); w2.write(connect_pkt(b"same", 60)); await w2.drain()
    a = await closed_within(r1, 3); print("old session closed on takeover:", a); ok &= a
    b = not await closed_within(r2, 2); print("new session stays open:", b); ok &= b
    r3, w3 = await asyncio.open_connection(host, port); w3.write(connect_pkt(b"quiet", 2)); await w3.drain()
    t = time.monotonic(); c = await closed_within(r3, 6); print(f"silent session closed: {c} after {time.monotonic()-t:.1f}s"); ok &= c
    print("PASS" if ok else "FAIL"); sys.exit(0 if ok else 1)
asyncio.run(main())
