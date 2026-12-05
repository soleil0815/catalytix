"""English user manual (3.6.0): docs/manual/manual.en.html is a translation of the German manual with the labels
of the English interface, built into docs/Manual-Catalytix.pdf by tools/build_manual.py."""
import html
import json
import re
import sys
import unittest
from html.parser import HTMLParser
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
MANUAL = ROOT / "docs" / "manual"
DE = MANUAL / "handbuch.de.html"
EN = MANUAL / "manual.en.html"
PDF = ROOT / "docs" / "Manual-Catalytix.pdf"
CATALOG = ROOT / "catalytix" / "translations" / "en.json"

# <span class="ui"> texts that are not a translated string of their own:
#   DE / EN  – the language switch (language codes, not translated)
#   ?        – the help button in the top bar (an icon)
#   CSV      – the export button in the catalogue (a literal in books/index.html)
#   + Book   – the "Buch" button in the top bar, drawn with a plus icon
# Composed menu paths ("Settings → Lending") are written as <span class="path">, which is not checked here.
UI_EXCEPTIONS = {"DE", "EN", "?", "CSV", "+ Book"}


class _Collect(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.marks, self.ui, self.images = [], [], []
        self._ui_depth = 0          # > 0 while inside a <span class="ui">
        self._buf = []

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if "data-mark" in a:
            self.marks.append(a["data-mark"])
        if tag == "img" and a.get("src"):
            self.images.append(a["src"])
        if tag == "span":
            if self._ui_depth:
                self._ui_depth += 1
            elif "ui" in (a.get("class") or "").split():
                self._ui_depth, self._buf = 1, []

    def handle_endtag(self, tag):
        if tag == "span" and self._ui_depth:
            self._ui_depth -= 1
            if not self._ui_depth:
                self.ui.append(re.sub(r"\s+", " ", "".join(self._buf)).strip())

    def handle_data(self, data):
        if self._ui_depth:
            self._buf.append(data)


def parse(path):
    p = _Collect()
    p.feed(path.read_text(encoding="utf-8"))
    return p


def english_labels():
    """Every English UI text, and every text segment between tags of a translation that contains markup
    ('No account yet? <a href="{url}">Register now</a>' gives "Register now")."""
    labels = set()
    for value in json.loads(CATALOG.read_text(encoding="utf-8")).values():
        labels.add(html.unescape(value).strip())
        for part in re.split(r"<[^>]+>", value):
            part = html.unescape(part).strip()
            if part:
                labels.add(part)
    return labels


class EnglishManualTests(unittest.TestCase):
    def test_source_exists(self):
        self.assertTrue(EN.is_file(), "docs/manual/manual.en.html is missing")
        text = EN.read_text(encoding="utf-8")
        self.assertIn('<html lang="en">', text)
        self.assertIn("Program version 3.6", text)

    def test_same_chapters_as_german_manual(self):
        de, en = parse(DE), parse(EN)
        self.assertTrue(de.marks)
        self.assertEqual(sorted(set(en.marks)), sorted(set(de.marks)))
        self.assertEqual(en.marks, de.marks, "chapters/sections are in a different order")
        self.assertEqual(len(en.marks), len(set(en.marks)), "a data-mark key is used twice")

    def test_toc_keys_have_headings(self):
        text = EN.read_text(encoding="utf-8")
        toc = re.findall(r'data-toc="([a-z][a-z0-9-]*)"', text)
        self.assertTrue(toc)
        self.assertLessEqual(set(toc), set(parse(EN).marks))

    def test_ui_labels_are_english_ui_strings(self):
        labels = english_labels()
        ui = parse(EN).ui
        self.assertGreater(len(ui), 50)
        unknown = sorted({t for t in ui if t not in labels and t not in UI_EXCEPTIONS})
        self.assertEqual(unknown, [], "labels not found in catalytix/translations/en.json")

    def test_english_screenshots_exist(self):
        images = parse(EN).images
        self.assertTrue(images)
        missing = [src for src in images if not (MANUAL / src).is_file()]
        self.assertEqual(missing, [])
        self.assertTrue(all(src.startswith("img/en/") for src in images))
        # one English counterpart for every German screenshot
        german = {Path(src).name for src in parse(DE).images}
        self.assertEqual({Path(src).name for src in images}, german)

    def test_pdf_exists(self):
        self.assertTrue(PDF.is_file())
        data = PDF.read_bytes()
        self.assertTrue(data.startswith(b"%PDF-"))
        self.assertGreater(len(data), 100_000)

    def test_build_script_knows_both_manuals(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location("build_manual", ROOT / "tools" / "build_manual.py")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        self.assertEqual(mod.MANUALS["de"], (DE, ROOT / "docs" / "Handbuch-Catalytix.pdf"))
        self.assertEqual(mod.MANUALS["en"], (EN, PDF))
        with self.assertRaises(SystemExit):
            mod.main(["fr"])

    def test_help_links_the_english_manual(self):
        from catalytix.views.help import MANUALS
        self.assertEqual(MANUALS["en"], PDF.name)


if __name__ == "__main__":
    unittest.main()
