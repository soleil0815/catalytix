"""The German manual names only buttons, fields and menu entries that the program really has: every
<span class="ui"> and every part of a <span class="path"> is a German interface string (like test_manual_en_360 for
the English manual). Keeps the manual up to date when a label in the program changes."""
import html
import json
import re
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tests"))

from test_manual_en_360 import DE, UI_EXCEPTIONS, parse  # noqa: E402

CATALOG = ROOT / "catalytix" / "translations" / "en.json"
EXCEPTIONS = UI_EXCEPTIONS | {"+ Buch"}      # "+ Book" in English: the plus is an icon


def german_labels() -> set[str]:
    labels = set()
    for msgid in json.loads(CATALOG.read_text("utf-8")):
        text = re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", "", msgid))).strip()
        labels.add(text)
        labels.update(html.unescape(t).strip() for t in re.findall(r"<a[^>]*>(.*?)</a>", msgid))   # link texts
    return labels


class GermanManualLabelTests(unittest.TestCase):
    def test_ui_labels_exist_in_the_program(self):
        labels = german_labels()
        ui = parse(DE).ui
        self.assertGreater(len(ui), 50)
        self.assertEqual(sorted({t for t in ui if t not in labels and t not in EXCEPTIONS}), [])

    def test_menu_paths_exist_in_the_program(self):
        labels = german_labels() | {"Administration"}         # heading of the admin menu group
        source = DE.read_text("utf-8")
        missing = []
        for m in re.finditer(r'<span class="path">(.*?)</span>', source, re.S):
            for part in html.unescape(re.sub(r"<[^>]+>", "", m.group(1))).split("→"):
                if part.strip() not in labels:
                    missing.append(part.strip())
        self.assertEqual(sorted(set(missing)), [])


if __name__ == "__main__":
    unittest.main()
