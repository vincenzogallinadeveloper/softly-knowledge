"""Compile the validated, published atoms into build/knowledge.sqlite.

Language-neutral graph (atoms, relations, sources, categories) is separated from
localized text (*_text tables keyed by lang), so translations become overlays,
never a second graph. Only ``published`` atoms ship. Full-text search is a
standalone FTS5 index over title + aliases + body.

The database is built to a temporary file and atomically moved into place, so a
failed build never leaves a half-written artifact.
"""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import List

from .loader import Atom, Corpus, SOURCE_LANG

DB_SCHEMA_VERSION = 2  # v2 adds paths / path_text / path_steps
PIPELINE_VERSION = 1

_DDL = """
CREATE TABLE meta (
  key   TEXT PRIMARY KEY,
  value TEXT
);

CREATE TABLE languages (
  code      TEXT PRIMARY KEY,
  name      TEXT NOT NULL,
  is_source INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE categories (
  id              TEXT PRIMARY KEY,
  ord             INTEGER NOT NULL,
  color_token     TEXT NOT NULL,
  illustration_id TEXT
);

CREATE TABLE category_text (
  category_id TEXT NOT NULL REFERENCES categories(id),
  lang        TEXT NOT NULL REFERENCES languages(code),
  title       TEXT NOT NULL,
  summary     TEXT,
  PRIMARY KEY (category_id, lang)
);

CREATE TABLE atoms (
  id              TEXT PRIMARY KEY,
  type            TEXT NOT NULL,
  category        TEXT NOT NULL REFERENCES categories(id),
  illustration_id TEXT,
  status          TEXT NOT NULL,
  content_version INTEGER NOT NULL,
  reviewed_by     TEXT NOT NULL,
  reviewed_on     TEXT,
  next_review_due TEXT NOT NULL,
  checksum        TEXT NOT NULL
);

CREATE TABLE atom_text (
  rid                INTEGER PRIMARY KEY,  -- stable row id: the FTS index points at it (VACUUM keeps it)
  atom_id            TEXT NOT NULL REFERENCES atoms(id),
  lang               TEXT NOT NULL REFERENCES languages(code),
  title              TEXT NOT NULL,
  aliases            TEXT,
  glance             TEXT,
  overview           TEXT,
  deep               TEXT,
  when_to_see_doctor TEXT,
  red_flags          TEXT,
  UNIQUE (atom_id, lang)
);

CREATE TABLE atom_phases (
  atom_id TEXT NOT NULL REFERENCES atoms(id),
  phase   TEXT NOT NULL,
  PRIMARY KEY (atom_id, phase)
);

CREATE TABLE moment_atoms (
  moment  TEXT NOT NULL,
  ord     INTEGER NOT NULL,        -- editorial priority inside the moment
  atom_id TEXT NOT NULL REFERENCES atoms(id),
  PRIMARY KEY (moment, atom_id)
);

CREATE TABLE category_atoms (
  category TEXT NOT NULL REFERENCES categories(id),
  ord      INTEGER NOT NULL,       -- editorial reading order inside the category
  atom_id  TEXT NOT NULL REFERENCES atoms(id),
  PRIMARY KEY (category, atom_id)
);

CREATE TABLE relations (
  source_id TEXT NOT NULL REFERENCES atoms(id),
  type      TEXT NOT NULL,
  target_id TEXT NOT NULL REFERENCES atoms(id),
  PRIMARY KEY (source_id, type, target_id)
);
CREATE INDEX idx_relations_target ON relations(target_id);

CREATE TABLE sources (
  id        INTEGER PRIMARY KEY,
  atom_id   TEXT NOT NULL REFERENCES atoms(id),
  ord       INTEGER NOT NULL,
  org       TEXT NOT NULL,
  title     TEXT NOT NULL,
  url       TEXT NOT NULL,
  published TEXT,
  accessed  TEXT NOT NULL,
  license   TEXT NOT NULL
);
CREATE INDEX idx_sources_atom ON sources(atom_id);

CREATE TABLE paths (
  id              TEXT PRIMARY KEY,
  ord             INTEGER NOT NULL,
  illustration_id TEXT,
  status          TEXT NOT NULL
);

CREATE TABLE path_text (
  path_id TEXT NOT NULL REFERENCES paths(id),
  lang    TEXT NOT NULL REFERENCES languages(code),
  title   TEXT NOT NULL,
  summary TEXT,
  PRIMARY KEY (path_id, lang)
);

CREATE TABLE path_steps (
  path_id  TEXT NOT NULL REFERENCES paths(id),
  position INTEGER NOT NULL,
  atom_id  TEXT NOT NULL REFERENCES atoms(id),
  PRIMARY KEY (path_id, position)
);
CREATE INDEX idx_path_steps_atom ON path_steps(atom_id);

CREATE TABLE helplines (
  code            TEXT PRIMARY KEY,   -- ISO country code, or 'EU'
  country         TEXT NOT NULL,
  emergency       TEXT NOT NULL,      -- number to call in immediate danger
  emergency_notes TEXT,
  dv_name         TEXT,               -- national anti-violence helpline (optional)
  dv_number       TEXT,
  dv_hours        TEXT,
  dv_languages    TEXT,               -- JSON array
  dv_url          TEXT,
  dv_chat         INTEGER             -- 0/1
);

-- Search reads the text straight from atom_text through this view (an external-content FTS
-- table), instead of keeping a second full copy of every article in every language.
CREATE VIEW atom_fts_src AS
SELECT rid, title,
       replace(replace(replace(coalesce(aliases, ''), '["', ''), '"]', ''), '", "', ' ') AS aliases,
       trim(coalesce(glance, '') || ' ' || coalesce(overview, '') || ' ' || coalesce(deep, '') || ' ' ||
            coalesce(when_to_see_doctor, '') || ' ' || coalesce(red_flags, '')) AS body,
       atom_id, lang
FROM atom_text;

CREATE VIRTUAL TABLE atom_fts USING fts5 (
  title,
  aliases,
  body,
  atom_id UNINDEXED,
  lang    UNINDEXED,
  tokenize = "unicode61 remove_diacritics 2",
  content = 'atom_fts_src',
  content_rowid = 'rid'
);
"""

_BODY_FIELDS = ("glance", "overview", "deep", "when_to_see_doctor", "red_flags")


def _atom_text_fields(atom: Atom) -> dict:
    """The source-language (English) display strings for one atom."""
    fm = atom.frontmatter
    r = atom.renditions
    return {
        "title": fm["title"],
        "aliases": fm.get("aliases") or [],
        "glance": r.get("glance"),
        "overview": r.get("overview"),
        "deep": r.get("deep"),
        "when_to_see_doctor": r.get("when_to_see_doctor"),
        "red_flags": r.get("red_flags"),
    }


def _overlay_value(field: str, translated: dict, english: dict):
    """Pick a translated value, falling back to English. Returns
    (value, applicable, translated_present) where `applicable` means the source
    has this string at all (so it counts toward coverage)."""
    ev = english.get(field)
    tv = translated.get(field)
    if field == "aliases":
        ev = ev or []
        if not ev:
            return (tv or [], False, False)
        return (tv or ev, True, bool(tv))
    if ev:
        return (tv or ev, True, bool(tv))
    return (tv or ev, False, bool(tv))


def _content_checksum(published: List[Atom], categories_checksum: str,
                      paths_checksum: str = "", helplines_checksum: str = "",
                      moments_checksum: str = "", reading_order_checksum: str = "") -> str:
    h = hashlib.sha256()
    for atom in sorted(published, key=lambda a: a.id):
        h.update(atom.id.encode("utf-8"))
        h.update(b"\0")
        h.update(atom.checksum.encode("utf-8"))
        h.update(b"\n")
    h.update(b"categories\0")
    h.update(categories_checksum.encode("utf-8"))
    h.update(b"\npaths\0")
    h.update(paths_checksum.encode("utf-8"))
    h.update(b"\nhelplines\0")
    h.update(helplines_checksum.encode("utf-8"))
    if moments_checksum:
        h.update(b"\nmoments\0")
        h.update(moments_checksum.encode("utf-8"))
    if reading_order_checksum:
        h.update(b"\nreading-order\0")
        h.update(reading_order_checksum.encode("utf-8"))
    return h.hexdigest()


def compile_db(corpus: Corpus, out_path: Path, lang: str = SOURCE_LANG,
               target_catalogs: dict = None) -> dict:
    """Build the SQLite artifact. Returns a small stats dict for reporting.

    `target_catalogs` maps a language code to that language's translation catalog
    (the shape pipeline.i18n_extract emits). Each one is overlaid into the *_text
    and FTS tables for its language, falling back to the English source for any
    string not yet translated, so a partial translation still yields a complete,
    usable database."""
    published = [a for a in corpus.atoms if a.status == "published"]
    published.sort(key=lambda a: a.id)

    out_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = out_path.with_suffix(out_path.suffix + ".tmp")
    if tmp_path.exists():
        tmp_path.unlink()

    conn = sqlite3.connect(tmp_path)
    try:
        conn.execute("PRAGMA foreign_keys = ON")
        conn.executescript(_DDL)

        conn.execute(
            "INSERT INTO languages(code, name, is_source) VALUES (?, ?, 1)",
            (lang, "English"),
        )

        # Categories (sorted by display order for deterministic output).
        for cat in sorted(corpus.categories, key=lambda c: (c.order, c.id)):
            conn.execute(
                "INSERT INTO categories(id, ord, color_token, illustration_id) "
                "VALUES (?, ?, ?, ?)",
                (cat.id, cat.order, cat.color_token, cat.illustration_id),
            )
            conn.execute(
                "INSERT INTO category_text(category_id, lang, title, summary) "
                "VALUES (?, ?, ?, ?)",
                (cat.id, lang, cat.title, cat.summary),
            )

        # Atoms + localized text + phases + sources.
        for atom in published:
            fm = atom.frontmatter
            review = fm.get("review") or {}
            conn.execute(
                "INSERT INTO atoms(id, type, category, illustration_id, status, "
                "content_version, reviewed_by, reviewed_on, next_review_due, "
                "checksum) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    atom.id, fm["type"], fm["category"], fm.get("illustrationId"),
                    atom.status, review.get("contentVersion", 1),
                    review.get("reviewedBy", "unreviewed"), review.get("reviewedOn"),
                    review.get("nextReviewDue"), atom.checksum,
                ),
            )
            aliases = fm.get("aliases") or []
            r = atom.renditions
            conn.execute(
                "INSERT INTO atom_text(atom_id, lang, title, aliases, glance, "
                "overview, deep, when_to_see_doctor, red_flags) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    atom.id, lang, fm["title"], json.dumps(aliases, ensure_ascii=False),
                    r.get("glance"), r.get("overview"), r.get("deep"),
                    r.get("when_to_see_doctor"), r.get("red_flags"),
                ),
            )
            for phase in fm.get("phases") or []:
                conn.execute(
                    "INSERT INTO atom_phases(atom_id, phase) VALUES (?, ?)",
                    (atom.id, phase),
                )
            for ord_, src in enumerate(fm.get("sources") or []):
                conn.execute(
                    "INSERT INTO sources(atom_id, ord, org, title, url, published, "
                    "accessed, license) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        atom.id, ord_, src["org"], src["title"], src["url"],
                        src.get("published"), src["accessed"], src["license"],
                    ),
                )

        # Relations — only edges where both endpoints ship (validated for
        # published atoms, but we guard again so a stray draft edge can't leak).
        published_ids = {a.id for a in published}
        rel_rows = set()
        for atom in published:
            for rel in atom.relations:
                tgt = rel.get("target")
                if tgt in published_ids and tgt != atom.id:
                    rel_rows.add((atom.id, rel["type"], tgt))
        for source_id, rtype, target_id in sorted(rel_rows):
            conn.execute(
                "INSERT INTO relations(source_id, type, target_id) VALUES (?, ?, ?)",
                (source_id, rtype, target_id),
            )

        for moment_id, atom_ids in corpus.moments:
            for ord_, atom_id in enumerate(a for a in atom_ids if a in published_ids):
                conn.execute(
                    "INSERT INTO moment_atoms(moment, ord, atom_id) VALUES (?, ?, ?)",
                    (moment_id, ord_, atom_id),
                )

        for category_id, atom_ids in corpus.reading_order:
            for ord_, atom_id in enumerate(a for a in atom_ids if a in published_ids):
                conn.execute(
                    "INSERT INTO category_atoms(category, ord, atom_id) VALUES (?, ?, ?)",
                    (category_id, ord_, atom_id),
                )

        # Learning paths — only published paths, whose steps are all published
        # atoms (validated; guarded again so a stray draft step can't leak).
        published_paths = sorted(
            (p for p in corpus.paths if p.status == "published"),
            key=lambda p: (p.order, p.id),
        )
        for path in published_paths:
            conn.execute(
                "INSERT INTO paths(id, ord, illustration_id, status) "
                "VALUES (?, ?, ?, ?)",
                (path.id, path.order, path.illustration_id, path.status),
            )
            conn.execute(
                "INSERT INTO path_text(path_id, lang, title, summary) "
                "VALUES (?, ?, ?, ?)",
                (path.id, lang, path.title, path.summary),
            )
            pos = 0
            for step in path.steps:
                if step in published_ids:
                    conn.execute(
                        "INSERT INTO path_steps(path_id, position, atom_id) "
                        "VALUES (?, ?, ?)",
                        (path.id, pos, step),
                    )
                    pos += 1

        # Target-language overlays (translations). English came from the
        # Markdown source above; each target catalog fills the *_text + FTS
        # tables for its language, falling back to English for untranslated
        # strings so a partial translation still yields a complete database.
        coverage = {}
        for tgt_lang, catalog in (target_catalogs or {}).items():
            if tgt_lang == lang:
                continue
            conn.execute(
                "INSERT OR IGNORE INTO languages(code, name, is_source) "
                "VALUES (?, ?, 0)",
                (tgt_lang, (catalog.get("_meta") or {}).get("lang", tgt_lang)),
            )
            cat_atoms = catalog.get("atoms") or {}
            cat_cats = catalog.get("categories") or {}
            cat_paths = catalog.get("paths") or {}
            done = total = 0

            for atom in published:
                en = _atom_text_fields(atom)
                tr = cat_atoms.get(atom.id) or {}
                vals = {}
                for field in ("title", "aliases") + _BODY_FIELDS:
                    value, applicable, translated = _overlay_value(field, tr, en)
                    vals[field] = value
                    if applicable:
                        total += 1
                        done += 1 if translated else 0
                conn.execute(
                    "INSERT INTO atom_text(atom_id, lang, title, aliases, glance, "
                    "overview, deep, when_to_see_doctor, red_flags) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        atom.id, tgt_lang, vals["title"],
                        json.dumps(vals["aliases"], ensure_ascii=False),
                        vals["glance"], vals["overview"], vals["deep"],
                        vals["when_to_see_doctor"], vals["red_flags"],
                    ),
                )

            for cat in corpus.categories:
                tr = cat_cats.get(cat.id) or {}
                total += 1
                done += 1 if tr.get("title") else 0
                conn.execute(
                    "INSERT INTO category_text(category_id, lang, title, summary) "
                    "VALUES (?, ?, ?, ?)",
                    (cat.id, tgt_lang, tr.get("title") or cat.title,
                     tr.get("summary") or cat.summary),
                )

            for path in published_paths:
                tr = cat_paths.get(path.id) or {}
                total += 1
                done += 1 if tr.get("title") else 0
                conn.execute(
                    "INSERT INTO path_text(path_id, lang, title, summary) "
                    "VALUES (?, ?, ?, ?)",
                    (path.id, tgt_lang, tr.get("title") or path.title,
                     tr.get("summary") or path.summary),
                )

            coverage[tgt_lang] = (done, total)

        # Safety helplines (language-neutral reference data by country).
        for h in corpus.helplines:
            dv = h.get("dv_helpline") or {}
            langs = dv.get("languages")
            conn.execute(
                "INSERT INTO helplines(code, country, emergency, emergency_notes, "
                "dv_name, dv_number, dv_hours, dv_languages, dv_url, dv_chat) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    h["code"], h.get("country"), h["emergency"],
                    h.get("emergency_notes"),
                    dv.get("name"), dv.get("number"), dv.get("hours"),
                    json.dumps(langs, ensure_ascii=False) if langs else None,
                    dv.get("url"), 1 if dv.get("chat") else (0 if dv else None),
                ),
            )

        # Build metadata + semantic content version.
        checksum = _content_checksum(
            published, corpus.categories_checksum, corpus.paths_checksum,
            corpus.helplines_checksum, corpus.moments_checksum, corpus.reading_order_checksum,
        )
        meta = {
            "db_schema_version": str(DB_SCHEMA_VERSION),
            "pipeline_version": str(PIPELINE_VERSION),
            "built_at": datetime.now(timezone.utc).replace(microsecond=0).isoformat(),
            "default_lang": lang,
            "atom_count": str(len(published)),
            "category_count": str(len(corpus.categories)),
            "path_count": str(len(published_paths)),
            "helpline_count": str(len(corpus.helplines)),
            "languages": ",".join([lang] + list(coverage.keys())),
            "content_checksum": checksum,
        }
        for key, value in meta.items():
            conn.execute("INSERT INTO meta(key, value) VALUES (?, ?)", (key, value))

        # Index every atom_text row (all languages) in one pass, then compact the index.
        conn.execute("INSERT INTO atom_fts(atom_fts) VALUES ('rebuild')")
        conn.execute("INSERT INTO atom_fts(atom_fts) VALUES ('optimize')")
        conn.commit()
        conn.execute("VACUUM")
        conn.commit()
    finally:
        conn.close()

    os.replace(tmp_path, out_path)
    return {
        "published": len(published),
        "categories": len(corpus.categories),
        "relations": len(rel_rows),
        "paths": len(published_paths),
        "coverage": coverage,   # {lang: (translated_fields, total_fields)}
        "content_checksum": checksum,
        "out": str(out_path),
    }
