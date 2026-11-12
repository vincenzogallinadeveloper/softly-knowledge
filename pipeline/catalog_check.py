"""Checks the translation catalogs (i18n/<lang>/catalog.<lang>.json) against the English one.

Run by `pipeline.build --strict` (every problem is a warning, so --strict fails on it); read-only.

Per article, category and path, in every target language:
- every field the English entry has (non-empty) is there and non-empty;
- numbers of 3+ digits (helplines, "1522", "112", doses) are the same numbers as in English;
- the same number of bullet lines and of `**` markers (bold pairs) as English, and the `**` even;
- aliases: a non-empty list of non-empty strings;
- a title identical to English is flagged, unless allowlisted (`IDENTICAL_TITLE_OK`): it usually
  means the string was never translated.
"""

from __future__ import annotations

import json
import re
import unicodedata
from pathlib import Path

SOURCE_LANG = "en"

# Titles that are rightly the same as English in some languages (an acronym, a Latin name, a
# brand). Per language, or "*" for all.
IDENTICAL_TITLE_OK: dict[str, set[str]] = {
    "*": {"pcos", "lh", "fsh", "hpv", "pmdd"},
}

_NUMBER = re.compile(r"\d{3,}")
_BULLET = re.compile(r"^\s*(?:[-*•]|\d+[.)])\s+", re.MULTILINE)


def _ascii_digits(text: str) -> str:
    """Native digits (Arabic-Indic, Devanagari, Bengali…) as 0-9, so numbers compare across scripts."""
    out = []
    for ch in text:
        if ch.isdigit():
            try:
                out.append(str(unicodedata.digit(ch)))
                continue
            except (TypeError, ValueError):
                pass
        out.append(ch)
    return "".join(out)


def _numbers(text: str) -> list[str]:
    return sorted(_NUMBER.findall(_ascii_digits(text)))


def _bullets(text: str) -> int:
    return len(_BULLET.findall(text))


def _bold_markers(text: str) -> int:
    return text.count("**")


def _filled(value) -> bool:
    if isinstance(value, str):
        return bool(value.strip())
    if isinstance(value, list):
        return bool(value)
    return value is not None


def check_entry(lang: str, kind: str, entry_id: str, source: dict, target: dict | None) -> list[str]:
    """Problems of one translated entry (an atom, category or path) against its English source."""
    where = f"{lang}: {kind} {entry_id}"
    if target is None:
        return [f"{where}: missing from the catalog"]
    problems: list[str] = []
    for field, english in source.items():
        if not _filled(english):
            continue
        value = target.get(field)
        if not _filled(value):
            problems.append(f"{where}: {field} is missing or empty")
            continue
        if field == "aliases":
            if not isinstance(value, list) or not all(isinstance(a, str) and a.strip() for a in value):
                problems.append(f"{where}: aliases must be a list of non-empty strings")
            continue
        if not isinstance(value, str) or not isinstance(english, str):
            continue
        if _numbers(value) != _numbers(english):
            problems.append(f"{where}: {field} numbers {_numbers(value)} differ from English {_numbers(english)}")
        if _bullets(value) != _bullets(english):
            problems.append(f"{where}: {field} has {_bullets(value)} bullet(s), English {_bullets(english)}")
        if _bold_markers(value) % 2:
            problems.append(f"{where}: {field} has an unpaired ** marker")
        elif _bold_markers(value) != _bold_markers(english):
            problems.append(f"{where}: {field} has {_bold_markers(value) // 2} bold span(s), "
                            f"English {_bold_markers(english) // 2}")
    title, english_title = target.get("title"), source.get("title")
    if (lang != SOURCE_LANG and isinstance(title, str) and isinstance(english_title, str)
            and title.strip() and title.strip().casefold() == english_title.strip().casefold()
            and entry_id not in IDENTICAL_TITLE_OK.get("*", set()) | IDENTICAL_TITLE_OK.get(lang, set())):
        problems.append(f"{where}: title is identical to English (\"{title}\") — untranslated?")
    return problems


def check_catalog(lang: str, catalog: dict, source: dict) -> list[str]:
    problems: list[str] = []
    for kind, section in (("atom", "atoms"), ("category", "categories"), ("path", "paths")):
        targets = catalog.get(section) or {}
        for entry_id, english in sorted((source.get(section) or {}).items()):
            problems += check_entry(lang, kind, entry_id, english, targets.get(entry_id))
    return problems


def check_catalogs(i18n_dir: Path, source_lang: str = SOURCE_LANG) -> list[str]:
    """Every problem in every target catalog under `i18n_dir`, sorted by language."""
    source_file = i18n_dir / source_lang / f"catalog.{source_lang}.json"
    if not source_file.exists():
        return []
    source = json.loads(source_file.read_text("utf-8"))
    problems: list[str] = []
    for sub in sorted(p for p in i18n_dir.iterdir() if p.is_dir() and p.name != source_lang):
        f = sub / f"catalog.{sub.name}.json"
        if f.exists():
            problems += check_catalog(sub.name, json.loads(f.read_text("utf-8")), source)
    return problems
