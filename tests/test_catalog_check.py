"""Tests for the translation-catalog checks run by `pipeline.build --strict` (stdlib only)."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from pipeline import build
from pipeline.catalog_check import check_catalogs, check_entry

EN = {
    "title": "Getting help",
    "aliases": ["helplines", "who to call"],
    "glance": "Call **1522** or **112** in an emergency.",
    "overview": "What to do:\n- call\n- write\n- go",
    "deep": "",
}


def good(**changes):
    entry = {
        "title": "Dove trovare aiuto",
        "aliases": ["numeri utili", "chi chiamare"],
        "glance": "Chiama il **1522** o il **112** in emergenza.",
        "overview": "Cosa fare:\n- chiama\n- scrivi\n- vai",
    }
    entry.update(changes)
    return entry


class CheckEntryTests(unittest.TestCase):

    def problems(self, target, lang="it", entry_id="getting-help"):
        return check_entry(lang, "atom", entry_id, EN, target)

    def test_a_faithful_translation_passes(self):
        self.assertEqual(self.problems(good()), [])

    def test_missing_entry_and_empty_fields(self):
        self.assertIn("missing from the catalog", self.problems(None)[0])
        self.assertTrue(any("overview is missing" in p for p in self.problems(good(overview="  "))))
        # A field empty in English isn't required.
        self.assertEqual(self.problems(good(deep="")), [])

    def test_numbers_must_match(self):
        found = self.problems(good(glance="Chiama il **1523** o il **112**."))
        self.assertTrue(any("numbers" in p for p in found))
        # Native digits are the same number.
        self.assertEqual(self.problems(good(glance="اتصلي **١٥٢٢** أو **١١٢**."), lang="ar"), [])

    def test_a_reviewed_number_localisation_is_allowed(self):
        # ko period-pain: "a quarter" became the 500-won coin (listed in NUMBER_OK); only that number.
        en = {"title": "Period pain", "when_to_see_doctor": "A clot larger than a coin."}
        ko = {"title": "생리통", "when_to_see_doctor": "500원짜리 동전보다 큰 혈전."}
        self.assertEqual(check_entry("ko", "atom", "period-pain", en, ko), [])
        other = {"title": "생리통", "when_to_see_doctor": "600원짜리 동전보다 큰 혈전."}
        self.assertTrue(any("numbers" in p for p in check_entry("ko", "atom", "period-pain", en, other)))
        self.assertTrue(any("numbers" in p for p in check_entry("ko", "atom", "other-atom", en, ko)))

    def test_bullets_and_bold_markers(self):
        self.assertTrue(any("bullet" in p for p in self.problems(good(overview="Cosa fare:\n- chiama\n- scrivi"))))
        self.assertTrue(any("unpaired" in p for p in self.problems(good(glance="Chiama il **1522 o il **112** ora."))))
        self.assertTrue(any("bold span" in p for p in self.problems(good(glance="Chiama il 1522 o il **112**."))))

    def test_aliases_must_be_non_empty_strings(self):
        self.assertTrue(any("aliases" in p for p in self.problems(good(aliases=[]))))
        self.assertTrue(any("aliases" in p for p in self.problems(good(aliases=["ok", " "]))))

    def test_identical_title_is_flagged_unless_allowlisted(self):
        self.assertTrue(any("identical to English" in p for p in self.problems(good(title="Getting help"))))
        pcos_en = dict(EN, title="PCOS")
        self.assertEqual(check_entry("it", "atom", "pcos", pcos_en, good(title="PCOS")), [])


class CatalogDirectoryTests(unittest.TestCase):

    def write(self, root: Path, lang: str, atoms: dict):
        (root / lang).mkdir(parents=True)
        (root / lang / f"catalog.{lang}.json").write_text(
            json.dumps({"_meta": {"lang": lang}, "atoms": atoms, "categories": {}, "paths": {}}), "utf-8")

    def test_every_target_language_is_checked(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.write(root, "en", {"getting-help": EN})
            self.write(root, "it", {"getting-help": good()})
            self.write(root, "de", {})
            problems = check_catalogs(root)
            self.assertEqual(problems, ["de: atom getting-help: missing from the catalog"])

    def test_strict_check_fails_on_catalog_problems(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.write(root, "en", {"getting-help": EN})
            self.write(root, "it", {"getting-help": good(title="Getting help")})
            code = build.main(["--check", "--strict", "--quiet", "--i18n-dir", str(root)])
            self.assertEqual(code, 1)
            self.assertEqual(build.main(["--check", "--quiet", "--i18n-dir", str(root)]), 0)


if __name__ == "__main__":
    unittest.main()
