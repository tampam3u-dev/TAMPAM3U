import gzip
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from guide_health import audit, parse_time, report, category_gap_report

class HealthTests(unittest.TestCase):
    def test_timezone_offsets(self):
        self.assertEqual(parse_time('20261204060000 +0100'), datetime(2026, 12, 4, 5, tzinfo=timezone.utc))
        self.assertIsNone(parse_time('invalid timestamp'))

    def test_blank_slots_and_unmatched_programmes(self):
        with tempfile.TemporaryDirectory() as tmp:
            m3u, epg = Path(tmp) / 'list.m3u', Path(tmp) / 'guide.xml.gz'
            m3u.write_text('#EXTM3U\n#EXTINF:-1 tvg-id="one",Channel One\nhttp://test\n#EXTINF:-1 tvg-id="two",Channel Two\nhttp://test2\n')
            xml = '<tv><programme channel="one" start="20261204050000 +0000" stop="20261204053000 +0000"><title>One</title></programme><programme channel="one" start="20261204054500 +0000" stop="20261204060000 +0000"><title>Two</title></programme><programme channel="missing" start="20261204050000 +0000" stop="20261204060000 +0000"><title>Wrong ID</title></programme></tv>'
            with gzip.open(epg, 'wb') as f:
                f.write(xml.encode())
            now = datetime(2026, 12, 4, 5, tzinfo=timezone.utc)
            channels, stats, problems, gaps = audit(str(m3u), str(epg), now, 1)
            self.assertEqual(stats['no_listings'], 1)
            self.assertEqual(stats['no_upcoming'], 1)
            self.assertEqual(stats['channels_with_gaps'], 1)
            self.assertEqual(problems['unmatched_programmes'], 1)
            self.assertIn('Channel One', report(channels, stats, problems, gaps, 1))

    def test_all_gaps_are_grouped_without_losing_channels(self):
        with tempfile.TemporaryDirectory() as tmp:
            m3u, epg = Path(tmp) / 'list.m3u', Path(tmp) / 'guide.xml.gz'
            m3u.write_text('#EXTM3U\n'
                           '#EXTINF:-1 tvg-id="a" group-title="Movies",Movie A\nhttp://a\n'
                           '#EXTINF:-1 tvg-id="b" group-title="News",News B\nhttp://b\n'
                           '#EXTINF:-1 tvg-id="c" group-title="Movies",Movie C\nhttp://c\n')
            data = ('<tv><programme channel="a" start="20261204050000 +0000" '
                    'stop="20261204053000 +0000"><title>Show</title></programme>'
                    '<programme channel="c" start="20261204050000 +0000" '
                    'stop="20261204060000 +0000"><title>Show</title></programme></tv>')
            with gzip.open(epg, 'wb') as f:
                f.write(data.encode())
            channels, _, _, gaps = audit(str(m3u), str(epg),
                                          datetime(2026, 12, 4, 5, tzinfo=timezone.utc), 1)
            output = category_gap_report(str(m3u), channels, gaps, 1)
            self.assertIn('| Movies | 2 | 0 | 1 | 1 |', output)
            self.assertIn('| News | 1 | 1 | 0 | 0 |', output)
            self.assertIn('Movie A', output)
            self.assertIn('News B', output)
            self.assertNotIn('Movie C |', output)

    def test_full_window_and_bad_timestamp(self):
        with tempfile.TemporaryDirectory() as tmp:
            m3u, epg = Path(tmp) / 'list.m3u', Path(tmp) / 'guide.xml.gz'
            m3u.write_text('#EXTM3U\n#EXTINF:-1 tvg-id="one",Channel One\nhttp://test\n')
            xml = '<tv><programme channel="one" start="20261204050000 +0000" stop="20261204060000 +0000"><title>One</title></programme><programme channel="one" start="bad" stop="bad"><title>Bad</title></programme></tv>'
            with gzip.open(epg, 'wb') as f:
                f.write(xml.encode())
            _, stats, problems, _ = audit(str(m3u), str(epg), datetime(2026,12,4,5,tzinfo=timezone.utc), 1)
            self.assertEqual(stats['full_window'], 1)
            self.assertEqual(problems['invalid_timestamps'], 1)

if __name__ == '__main__':
    unittest.main()
