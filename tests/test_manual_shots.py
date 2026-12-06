"""tools/manual_shots.py makes the manual screenshots (German and English): it covers every picture of both manuals,
uses only valid invented ISBNs and never real domains."""
import importlib.util
import os
import re
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))


def load():
    spec = importlib.util.spec_from_file_location("manual_shots", ROOT / "tools" / "manual_shots.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class ManualShotsTests(unittest.TestCase):
    def setUp(self):
        self.m = load()

    def test_every_manual_picture_has_a_shot(self):
        names = set()
        for f in ("handbuch.de.html", "manual.en.html"):
            names |= set(re.findall(r'src="img/(?:en/)?([^"]+\.jpg)"', (ROOT / "docs/manual" / f).read_text("utf-8")))
        src = (ROOT / "tools" / "manual_shots.py").read_text("utf-8")
        self.assertTrue(names)
        self.assertEqual(sorted(n for n in names if n not in src), [])

    def test_isbns_valid_and_unique(self):
        from catalytix.isbn import is_valid_isbn
        isbns = list(self.m.BOOKS_ISBN.values())
        self.assertEqual(len(isbns), len(set(isbns)))
        for isbn in isbns + [self.m.isbn13(9999)]:
            self.assertTrue(is_valid_isbn(isbn), isbn)

    def test_only_example_domains(self):
        src = (ROOT / "tools" / "manual_shots.py").read_text("utf-8")
        hosts = set(re.findall(r"[\w.-]+\.(?:local|de|com|org|net)\b", src))
        allowed = {h for h in hosts if h.endswith("firma.local") or h in ("github.com", "schule.de")}
        self.assertEqual(hosts - allowed, set())

    def test_no_outgoing_connections(self):
        src = (ROOT / "tools" / "manual_shots.py").read_text("utf-8")
        self.assertIn("setattr(requests.sessions.Session, \"request\", offline)", src)
        self.assertIn('CATALYTIX_SCHEDULER="0"', src)


if __name__ == "__main__":
    unittest.main()
