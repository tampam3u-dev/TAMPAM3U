"""Regression tests for WATC The Loop's official November 2026 weekly grid."""
import gzip
import tempfile
import unittest
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch
import build_playlist as builder
from loop_schedule import CHANNEL_ID, slots_for_day, programmes
from guide_health import parse_time


class LoopScheduleTests(unittest.TestCase):
    def test_all_seven_days_are_complete(self):
        for weekday in range(7):
            self.assertEqual(len(slots_for_day(weekday)), 48)
            self.assertTrue(all(slots_for_day(weekday)))

    def test_official_november_schedule_names(self):
        self.assertEqual(slots_for_day(0)[0], "Ozzie and Harriet")
        self.assertEqual(slots_for_day(0)[2], "The Jack Benny Show")
        self.assertEqual(slots_for_day(6)[0], "Colonel March")
        self.assertEqual(slots_for_day(5)[28], "iShine KNECT")
        self.assertEqual(slots_for_day(5)[44], "Password")

    def test_xmltv_is_continuous_and_timezone_aware(self):
        rows = list(programmes(now=datetime(2026, 12, 4, 12, tzinfo=timezone.utc), days=8))
        self.assertTrue(rows)
        for row in rows:
            self.assertEqual(row.get("channel"), CHANNEL_ID)
            self.assertTrue(row.findtext("title"))
            self.assertIsNone(row.find("sub-title"))
            self.assertLess(parse_time(row.get("start")), parse_time(row.get("stop")))
        for a, b in zip(rows, rows[1:]):
            self.assertEqual(parse_time(a.get("stop")), parse_time(b.get("start")))

    def test_builder_injects_loop_only_when_missing(self):
        empty = b"<tv></tv>"
        with tempfile.TemporaryDirectory() as tmp, patch.object(builder, "fetch_bytes_cached", return_value=empty):
            out = str(Path(tmp) / "epg.xml.gz")
            _, covered = builder.build_epg(["mock://guide"], {CHANNEL_ID}, out,
                                            {CHANNEL_ID: "The Loop"})
            root = ET.parse(gzip.open(out, "rb")).getroot()
            self.assertIn(CHANNEL_ID, covered)
            self.assertGreater(len(root.findall("programme")), 100)
            self.assertEqual(root.find("channel").get("id"), CHANNEL_ID)

    def test_builder_does_not_override_real_guide(self):
        upstream = f'''<tv><programme channel="{CHANNEL_ID}" start="20261204120000 +0000"
          stop="20261204130000 +0000"><title>Upstream program</title></programme></tv>'''.encode()
        with tempfile.TemporaryDirectory() as tmp, patch.object(builder, "fetch_bytes_cached", return_value=upstream):
            out = str(Path(tmp) / "epg.xml.gz")
            builder.build_epg(["mock://guide"], {CHANNEL_ID}, out)
            root = ET.parse(gzip.open(out, "rb")).getroot()
        self.assertEqual([x.findtext("title") for x in root.findall("programme")],
                         ["Upstream program"])


if __name__ == "__main__":
    unittest.main()
