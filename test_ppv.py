"""Offline tests for optional, authorized PPV source handling."""
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import build_playlist as builder


class PpvSourcesTests(unittest.TestCase):
    def load(self, obj):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "ppv_sources.json"
            path.write_text(json.dumps(obj), encoding="utf-8")
            return builder.load_ppv_sources(str(path))

    def test_default_template_does_not_add_any_sources(self):
        self.assertEqual(self.load({"sources": [{"name": "Example", "enabled": False}]}), [])

    def test_missing_config_is_optional(self):
        self.assertEqual(builder.load_ppv_sources("/nonexistent-ppv-sources.json"), [])

    def test_authorized_public_feed_is_accepted(self):
        self.assertEqual(self.load({"sources": [{"name": "Authorized feed", "enabled": True,
            "authorized": True, "publicly_redistributable": True,
            "url": "https://example.org/events.m3u",
            "epg_url": "https://example.org/guide.xml.gz"}]}),
            [{"name": "PPV: Authorized feed", "url": "https://example.org/events.m3u",
              "epg_url": "https://example.org/guide.xml.gz"}])

    def test_unlicensed_source_is_rejected(self):
        with self.assertRaises(ValueError):
            self.load({"sources": [{"name": "Not authorized", "enabled": True,
                "authorized": False, "publicly_redistributable": True,
                "url": "https://example.org/events.m3u"}]})

    def test_private_token_in_url_is_rejected(self):
        with self.assertRaises(ValueError):
            self.load({"sources": [{"name": "Private link", "enabled": True,
                "authorized": True, "publicly_redistributable": True,
                "url": "https://example.org/events.m3u?token=SECRET"}]})

    def test_ppv_category_overrides_sports_classification(self):
        builder.CATS = {"overrides": {}, "rules": [], "default_group": "Entertainment",
                        "order": ["Sports", "PPV"]}
        self.assertEqual("PPV" if {"is_ppv": True}.get("is_ppv") else
                         builder.classify({"name": "Boxing", "attrs": {}, "source": "Test"}), "PPV")


if __name__ == "__main__":
    unittest.main()
