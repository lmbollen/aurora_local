"""Message format catalogue: shapes, discovery, baseline from logs, review, persistence.
Usage: python3 test/test_formats.py   (no Docker needed)"""
import json
import os
import sys
import tempfile
import unittest

TMP = tempfile.mkdtemp()
os.environ.update(LOG_DIR=TMP, MIRROR_HOST="")
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
import proxy  # noqa: E402

UP, CMD = "/PK/AABBCCDDEEFF/upraw/post", "/PK/AABBCCDDEEFF/service/post"


def msg(method, params, **head):
    return json.dumps({"method": method, **head, "params": params, "version": "1.0"}, separators=(",", ":")).encode()


class Catalog(unittest.TestCase):
    def setUp(self):
        for n in os.listdir(TMP):
            os.remove(os.path.join(TMP, n))
        proxy.catalog = self.c = proxy.FormatCatalog()

    def test_values_do_not_matter_keys_and_types_do(self):
        a = proxy.message_shape("up", UP, msg("thing.property.post", {"deviceKey": "X", "temp": 1}, id="1"))
        b = proxy.message_shape("up", "/OTHER/112233445566/upraw/post",
                                msg("thing.property.post", {"temp": 7, "deviceKey": "Y"}, id="99"))
        self.assertEqual(proxy.FormatCatalog.shape_id(a), proxy.FormatCatalog.shape_id(b))
        c = proxy.message_shape("up", UP, msg("thing.property.post", {"deviceKey": "X", "temp": "1"}, id="1"))
        self.assertNotEqual(proxy.FormatCatalog.shape_id(a), proxy.FormatCatalog.shape_id(c))
        self.assertEqual(a["topic"], "/<pk>/<dk>/upraw/post")
        self.assertEqual(proxy.message_shape("up", "t", b"\xff\x00")["kind"], "binary")

    def test_discovery_reports_difference_to_closest_known(self):
        first, created = self.c.observe("down", CMD, msg("thing.service.post", {"deviceKey": "X", "onoff1": 1}))
        self.assertTrue(created)
        same, created = self.c.observe("down", CMD, msg("thing.service.post", {"deviceKey": "X", "onoff1": 0}))
        self.assertEqual((same["id"], same["count"], created), (first["id"], 2, False))
        e, created = self.c.observe("down", CMD, msg("thing.service.post", {"deviceKey": "X", "hot": 1}))
        self.assertTrue(created and e["new"])
        self.assertEqual(e["closest"]["added"], ["hot:int"])
        self.assertEqual(e["closest"]["removed"], ["onoff1:int"])
        self.assertEqual(self.c.new_count(), 2)
        self.assertTrue(any(r.get("event") == "format" for r in proxy.hub.recent))

    def test_baseline_from_logs_is_known_and_skips_emulated(self):
        with open(os.path.join(TMP, "traffic-2026-01-01.jsonl"), "w") as f:
            for rec in ({"event": "publish", "dir": "up", "topic": UP, "payload": msg("thing.time.sync", {}).decode()},
                        {"event": "publish", "dir": "up", "topic": UP, "payload": msg("thing.time.sync", {}).decode()},
                        {"event": "publish", "dir": "down", "topic": UP + "_reply", "emulated": True,
                         "payload": msg("thing.time.sync", {"code": "200"}).decode()},
                        {"event": "cloud", "state": "online"}):
                f.write(json.dumps({"ts": "2026-01-01T00:00:00+00:00", **rec}) + "\n")
            f.write("not json\n")
        self.c.load()
        self.assertEqual(len(self.c.formats), 1)
        (e,) = self.c.formats.values()
        self.assertEqual((e["count"], e["new"], e["source"]), (2, False, "logs"))
        self.assertTrue(os.path.exists(os.path.join(TMP, "formats.json")))

    def test_review_and_reload(self):
        e, _ = self.c.observe("down", CMD, msg("thing.service.post", {"holiday": 1}))
        self.c.review(e["id"], "note", "holiday mode on/off")
        self.c.review("all", "ack")
        with self.assertRaises(KeyError):
            self.c.review("nope", "ack")
        with self.assertRaises(KeyError):
            self.c.review(e["id"], "explode")
        again = proxy.FormatCatalog()
        again.load()
        self.assertEqual(again.formats[e["id"]]["note"], "holiday mode on/off")
        self.assertEqual(again.new_count(), 0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
