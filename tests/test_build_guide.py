import json
import tempfile
import unittest
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from pathlib import Path

from build_guide import process_source


class BuildGuideTests(unittest.TestCase):
    def test_keeps_only_exact_ids_and_overlapping_window(self):
        now = datetime(2026, 12, 7, 12, 0, tzinfo=timezone.utc)
        xml = '''<?xml version="1.0" encoding="UTF-8"?>
<tv>
  <channel id="Wanted.ID"><display-name>Wanted</display-name></channel>
  <channel id="Wanted.ID-extra"><display-name>Near match</display-name></channel>
  <programme start="20261207110000 +0000" stop="20261207120000 +0000" channel="Wanted.ID"><title>Inside window</title></programme>
  <programme start="20261207200000 +0000" stop="20261207210000 +0000" channel="Wanted.ID-extra"><title>Must not fuzzy-match</title></programme>
  <programme start="20261209000000 +0000" stop="20261209010000 +0000" channel="Wanted.ID"><title>Outside window</title></programme>
</tv>'''
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            source = root / "feed.xml"
            source.write_text(xml, encoding="utf-8")
            channel_fragment = root / "channels.part"
            programme_fragment = root / "programmes.part"
            stats = process_source(
                source,
                {"wanted.id"},
                now.replace(hour=6),
                now.replace(hour=18),
                channel_fragment,
                programme_fragment,
                set(),
            )
            self.assertEqual(stats["channels"], 1)
            self.assertEqual(stats["programmes"], 1)
            channels_xml = ET.fromstring("<tv>" + channel_fragment.read_text() + "</tv>")
            programmes_xml = ET.fromstring("<tv>" + programme_fragment.read_text() + "</tv>")
            self.assertEqual([item.attrib["id"] for item in channels_xml], ["Wanted.ID"])
            self.assertEqual([item.findtext("title") for item in programmes_xml], ["Inside window"])

    def test_parses_xmltv_offset_to_utc(self):
        from build_guide import parse_xmltv_time

        parsed = parse_xmltv_time("20261207080000 -0400")
        self.assertEqual(parsed, datetime(2026, 12, 7, 12, 0, tzinfo=timezone.utc))

    def test_default_window_covers_the_next_day(self):
        from build_guide import FUTURE_HOURS

        self.assertGreaterEqual(
            FUTURE_HOURS,
            30,
            "the guide must keep programmes for the whole next day",
        )

    def test_repairs_malformed_source_and_keeps_programme(self):
        """A bare '&' (as in ETVGUIDE.xml) must not lose the whole source."""
        now = datetime(2026, 12, 7, 12, 0, tzinfo=timezone.utc)
        xml = '''<?xml version=\"1.0\" encoding=\"UTF-8\"?>
<tv>
  <channel id="Wanted.ID"><display-name>Wanted</display-name></channel>
  <programme start="20261207130000 +0000" stop="20261207140000 +0000" channel="Wanted.ID"><title>Music & Throwbacks</title></programme>
</tv>'''
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            source = root / "feed.xml"
            source.write_text(xml, encoding="utf-8")
            channel_fragment = root / "channels.part"
            programme_fragment = root / "programmes.part"
            stats = process_source(
                source,
                {"wanted.id"},
                now.replace(hour=6),
                now.replace(hour=18),
                channel_fragment,
                programme_fragment,
                set(),
            )
            self.assertEqual(stats["channels"], 1)
            self.assertEqual(stats["programmes"], 1)
            programmes_xml = ET.fromstring("<tv>" + programme_fragment.read_text() + "</tv>")
            self.assertEqual(programmes_xml[0].findtext("title"), "Music & Throwbacks")

    def test_json_guide_publishes_xmltv_categories(self):
        from build_guide import write_json_guide

        now = datetime(2026, 12, 7, 12, 0, tzinfo=timezone.utc)
        xml = '''<?xml version=\"1.0\" encoding=\"UTF-8\"?>
<tv>
  <programme start="20261207130000 +0000" stop="20261207140000 +0000" channel="Wanted.ID"><title>Game</title><category lang="en">Sports</category><category lang="en">Football</category></programme>
  <programme start="20261207150000 +0000" stop="20261207160000 +0000" channel="Wanted.ID"><title>No genre</title></programme>
</tv>'''
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            xml_path = root / "guide.xml"
            xml_path.write_text(xml, encoding="utf-8")
            json_path = root / "guide.json"
            count = write_json_guide(xml_path, json_path, now)
            self.assertEqual(count, 2)
            programmes = json.loads(json_path.read_text(encoding="utf-8"))["programmes"]
            first, second = programmes
            self.assertEqual(first["category"], "Sports")
            self.assertEqual(first["categories"], ["Sports", "Football"])
            self.assertEqual(second["category"], "")
            self.assertEqual(second["categories"], [])


if __name__ == "__main__":
    unittest.main()
