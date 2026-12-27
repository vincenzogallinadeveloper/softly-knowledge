"""The invariants the build enforces (docs/ATOM_SCHEMA.md §4 + EDITORIAL_POLICY).

Each check appends to ``errors`` (fatal — build fails) or ``warnings`` (surfaced
but non-fatal; promotable to errors with --strict). The functions here decide
*policy*; loading/parsing lives in ``loader.py`` and schema-shape in
``schema_validator.py``.

Relation resolution rule (agreed): a ``published`` atom's relations MUST resolve
to another ``published`` atom (fatal); a ``draft`` may point anywhere (warning).
Only ``published`` atoms are compiled into the database.
"""

from __future__ import annotations

from datetime import date
from typing import List, Tuple

from .loader import Atom, Corpus
from .schema_validator import validate


class Report:
    def __init__(self) -> None:
        self.errors: List[str] = []
        self.warnings: List[str] = []

    def error(self, msg: str) -> None:
        self.errors.append(msg)

    def warn(self, msg: str) -> None:
        self.warnings.append(msg)

    @property
    def ok(self) -> bool:
        return not self.errors


def check(corpus: Corpus, schema: dict, path_schema: dict | None = None,
          today: date | None = None) -> Report:
    report = Report()
    today = today or date.today()
    atoms = corpus.atoms
    by_id = {}
    status_by_id = {}

    # --- id uniqueness + id/filename agreement -----------------------------
    for atom in atoms:
        if not atom.id:
            report.error(f"{atom.path}: frontmatter is missing 'id'")
            continue
        if atom.id in by_id:
            report.error(
                f"duplicate id '{atom.id}': {atom.path} and {by_id[atom.id].path}"
            )
        else:
            by_id[atom.id] = atom
        status_by_id[atom.id] = atom.status
        if atom.id != atom.slug:
            report.error(
                f"{atom.path}: id '{atom.id}' must equal the filename slug "
                f"'{atom.slug}'"
            )

    # --- per-atom checks ---------------------------------------------------
    for atom in atoms:
        _check_schema(atom, schema, report)
        _check_category(atom, corpus, report)
        _check_renditions(atom, report)
        _check_relations(atom, status_by_id, report)
        _check_review(atom, today, report)

    # --- graph reachability (orphans) --------------------------------------
    _check_orphans(atoms, report)

    # --- moments -----------------------------------------------------------
    _check_moments(corpus, status_by_id, report)
    _check_reading_order(corpus, status_by_id, report)

    # --- learning paths ----------------------------------------------------
    _check_paths(corpus, path_schema, status_by_id, report)

    # --- safety helplines --------------------------------------------------
    _check_helplines(corpus, report)

    return report


def _check_helplines(corpus: Corpus, report: Report) -> None:
    """Emergency/anti-violence numbers are safety-critical: each needs a country
    code and an emergency number, codes are unique, and any dv_helpline URL is
    https. A `medical` (ambulance) number is digits only and must cite an https
    `medical_source`. A `mental_health` line and any `other_lines` need a name, a
    number and an https `source`."""
    seen = set()
    for i, h in enumerate(corpus.helplines):
        where = f"helplines.yaml[{i}] ({h.get('code', '?')})"
        code = h.get("code")
        if not isinstance(code, str) or not code:
            report.error(f"{where}: missing 'code'")
        elif code in seen:
            report.error(f"helplines.yaml: duplicate country code '{code}'")
        else:
            seen.add(code)
        if not isinstance(h.get("emergency"), str) or not h.get("emergency"):
            report.error(f"{where}: missing 'emergency' number (must be a string)")
        medical = h.get("medical")
        if medical is not None:
            if not isinstance(medical, str) or not medical.isdigit():
                report.error(f"{where}: 'medical' must be a quoted string of digits")
            src = h.get("medical_source")
            if not isinstance(src, str) or not src.startswith("https://"):
                report.error(f"{where}: 'medical' needs an https 'medical_source'")
        # Crisis lines and other national numbers the apps carry in code: each needs a number and the
        # https page it was checked against, so a number is never shown without a recorded source.
        lines = []
        if h.get("mental_health") is not None:
            lines.append(("mental_health", h["mental_health"]))
        for j, other in enumerate(h.get("other_lines") or []):
            lines.append((f"other_lines[{j}]", other))
        for label, entry in lines:
            if not isinstance(entry, dict) or not entry.get("number") or not entry.get("name"):
                report.error(f"{where}: {label} needs a 'name' and a 'number'")
                continue
            src = entry.get("source")
            if not isinstance(src, str) or not src.startswith("https://"):
                report.error(f"{where}: {label} needs an https 'source'")
        dv = h.get("dv_helpline")
        if dv is not None:
            if not dv.get("number"):
                report.error(f"{where}: dv_helpline is missing 'number'")
            url = dv.get("url")
            if url and not str(url).startswith("https://"):
                report.error(f"{where}: dv_helpline url must be https")


def _check_schema(atom: Atom, schema: dict, report: Report) -> None:
    for err in validate(atom.frontmatter, schema, path=f"{atom.path}::frontmatter"):
        report.error(err)


def _check_category(atom: Atom, corpus: Corpus, report: Report) -> None:
    cat = atom.frontmatter.get("category")
    if cat and cat not in corpus.category_ids:
        report.error(
            f"{atom.path}: category '{cat}' is not defined in categories.yaml"
        )


def _check_renditions(atom: Atom, report: Report) -> None:
    for heading in atom.unknown_headings:
        report.warn(f"{atom.path}: unrecognised body section '## {heading}'")
    if atom.status == "published":
        if not atom.renditions.get("glance"):
            report.error(f"{atom.path}: published atom needs a non-empty '## Glance'")
        if not atom.renditions.get("overview"):
            report.error(f"{atom.path}: published atom needs a non-empty '## Overview'")
        glance = atom.renditions.get("glance", "")
        if len(glance) > 160:
            report.warn(
                f"{atom.path}: Glance is {len(glance)} chars (guideline ≤ 160)"
            )


def _check_relations(atom: Atom, status_by_id: dict, report: Report) -> None:
    published = atom.status == "published"
    for rel in atom.relations:
        target = rel.get("target")
        if target == atom.id:
            report.warn(f"{atom.path}: relation targets itself ('{target}')")
            continue
        if target not in status_by_id:
            msg = (f"{atom.path}: relation target '{target}' "
                   f"({rel.get('type')}) does not resolve to any atom")
            report.error(msg) if published else report.warn(msg)
        elif published and status_by_id[target] != "published":
            report.error(
                f"{atom.path}: published atom links to non-published target "
                f"'{target}' — publish the target or drop the relation"
            )


def _check_review(atom: Atom, today: date, report: Report) -> None:
    review = atom.frontmatter.get("review") or {}
    due = review.get("nextReviewDue")
    if isinstance(due, str):
        try:
            if date.fromisoformat(due) < today and atom.status == "published":
                report.warn(f"{atom.path}: review overdue (nextReviewDue {due})")
        except ValueError:
            pass  # schema validation already flags a malformed date


def _check_reading_order(corpus: Corpus, status_by_id: dict, report) -> None:
    """The editorial order of the articles inside each category: every listed article is published
    and belongs to that category, none twice — and once a category is listed, all of its published
    articles are, so a new one cannot land in a random place."""
    category_by_id = {a.id: a.frontmatter.get("category") for a in corpus.atoms}
    seen = set()
    for category_id, atom_ids in corpus.reading_order:
        where = f"reading-order.yaml::{category_id or '<no category>'}"
        if category_id not in corpus.category_ids:
            report.error(f"{where}: " + "unknown category")
        elif category_id in seen:
            report.error(f"{where}: " + "category listed twice")
        seen.add(category_id)
        if len(set(atom_ids)) != len(atom_ids):
            report.error(f"{where}: " + "an atom is listed twice")
        for atom_id in atom_ids:
            if status_by_id.get(atom_id) != "published":
                report.error(f"{where}: " + f"'{atom_id}' is not a published atom")
            elif category_by_id.get(atom_id) != category_id:
                report.error(f"{where}: " + f"'{atom_id}' belongs to another category")
        listed = set(atom_ids)
        for atom_id, category in sorted(category_by_id.items()):
            if category == category_id and status_by_id.get(atom_id) == "published" and atom_id not in listed:
                report.error(f"{where}: " + f"published atom '{atom_id}' has no place in the order")


# Categories and articles that must never be offered because of a moment of life.
_NEVER_IN_MOMENTS_CATEGORIES = {"safety-and-support", "for-partners"}
_NEVER_IN_MOMENTS_ATOMS = {"miscarriage", "stillbirth", "ectopic-pregnancy"}


def _check_moments(corpus: Corpus, status_by_id: dict, report) -> None:
    category_by_id = {a.id: a.frontmatter.get("category") for a in corpus.atoms}
    seen = set()
    for moment_id, atom_ids in corpus.moments:
        where = f"moments.yaml::{moment_id or '<no id>'}"
        if not moment_id:
            report.error(f"{where}: " + "a moment has no id")
        elif moment_id in seen:
            report.error(f"{where}: " + f"duplicate moment id '{moment_id}'")
        seen.add(moment_id)
        if not atom_ids:
            report.error(f"{where}: " + "moment lists no atoms")
        if len(set(atom_ids)) != len(atom_ids):
            report.error(f"{where}: " + "moment lists an atom twice")
        for atom_id in atom_ids:
            if status_by_id.get(atom_id) != "published":
                report.error(f"{where}: " + f"'{atom_id}' is not a published atom")
            elif (category_by_id.get(atom_id) in _NEVER_IN_MOMENTS_CATEGORIES
                    or atom_id in _NEVER_IN_MOMENTS_ATOMS):
                report.error(f"{where}: " + f"'{atom_id}' must never be offered by a moment")


def _check_paths(corpus: Corpus, path_schema, status_by_id: dict,
                 report: Report) -> None:
    seen: dict = {}
    for path in corpus.paths:
        where = f"paths.yaml::{path.id or '<no id>'}"
        if path_schema is not None:
            for err in validate(path.data, path_schema, path=where):
                report.error(err)
        if not path.id:
            continue
        if path.id in seen:
            report.error(f"duplicate path id '{path.id}' in paths.yaml")
        seen[path.id] = path

        published = path.status == "published"
        for pos, step in enumerate(path.steps):
            if step not in status_by_id:
                msg = f"{where}: step {pos} '{step}' does not resolve to any atom"
                report.error(msg) if published else report.warn(msg)
            elif published and status_by_id[step] != "published":
                report.error(
                    f"{where}: published path includes non-published atom "
                    f"'{step}' — publish it or drop the step"
                )


def _check_orphans(atoms: List[Atom], report: Report) -> None:
    """Every published atom must be reachable — from its category (always true,
    since `category` is required and validated) or via a graph relation. An atom
    with no relations at all is reachable by category browse but isolated in the
    graph, which starves 'Related' / 'Keep exploring', so we warn."""
    published = {a.id for a in atoms if a.status == "published"}
    linked: set = set()
    for atom in atoms:
        if atom.status != "published":
            continue
        for rel in atom.relations:
            tgt = rel.get("target")
            if tgt in published and tgt != atom.id:
                linked.add(atom.id)
                linked.add(tgt)
    for atom_id in sorted(published - linked):
        report.warn(
            f"atom '{atom_id}': isolated in the graph (no relations to/from "
            f"another published atom)"
        )
