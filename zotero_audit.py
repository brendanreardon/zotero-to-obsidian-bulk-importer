#!/usr/bin/env python3
"""Run configurable data-quality audits on Zotero items."""

from __future__ import annotations

import argparse
import re
import shutil
import sqlite3
import sys
import tempfile
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Callable

ZOTERO_DB = Path("~/Zotero/zotero.sqlite").expanduser()
SCRIPT_DIR = Path(__file__).parent
OUTPUT_FILE = SCRIPT_DIR / "zotero_audit_report.md"

IMPORT_TYPES = frozenset({
    "journalArticle", "conferencePaper", "preprint",
    "book", "bookSection", "report",
})

_PMID_RE = re.compile(r"PMID:\s*(\d+)")


# ── Custom Checks ─────────────────────────────────────────────────────────────
# A check is a function (item: dict) -> bool that returns True when an item
# should be flagged (i.e. it fails the check).
#
# Available item dict keys:
#   key       (str) — Zotero item key, e.g. "ABC12345"
#   title     (str) — item title
#   year      (str) — 4-digit year extracted from date, or ""
#   date      (str) — raw date string from Zotero
#   doi       (str) — DOI value, or ""
#   pmid      (str) — PubMed ID from the extra field, or ""
#   abstract  (str) — abstract text, or ""
#   typeName  (str) — Zotero item type, e.g. "journalArticle"
#   _fields   (dict[str, str]) — all raw Zotero field values for the item
#                                (field names are case-sensitive, e.g. "DOI", "abstractNote")
#
# To add a custom check:
#   1. Define a function:
#      def my_check(item: dict) -> bool:
#          return not item["doi"].startswith("10.")
#
#   2. Register it in CUSTOM_CHECKS:
#      CUSTOM_CHECKS["bad_doi"] = Check("bad_doi", "Non-standard DOI format", my_check)
#
#   3. Run it: python zotero_audit.py --check bad_doi
# ──────────────────────────────────────────────────────────────────────────────

@dataclass
class Check:
    name: str
    label: str
    fn: Callable[[dict], bool]


CUSTOM_CHECKS: dict[str, Check] = {
    # Add custom checks here.
}


# ── Built-in Checks ────────────────────────────────────────────────────────────

def _invalid_date(item: dict) -> bool:
    # Same test as the sync, which omits dates that don't parse. Zotero stores
    # unknown parts as 00 (e.g. 2024-05-00), so partial dates fail too.
    try:
        date.fromisoformat(item["date"])
    except ValueError:
        return True
    return False


BUILTIN_CHECKS: dict[str, Check] = {
    "date": Check(
        "date",
        "Invalid or partial date (not a full YYYY-MM-DD)",
        _invalid_date,
    ),
    "pmid": Check(
        "pmid",
        "Missing: pmid",
        lambda item: not item["pmid"],
    ),
    "doi": Check(
        "doi",
        "Missing: doi",
        lambda item: not item["doi"],
    ),
    "abstract": Check(
        "abstract",
        "Missing: abstract",
        lambda item: not item["abstract"],
    ),
}


def _missing_check(field: str) -> Check:
    """Return a Check that flags items where the given Zotero field is null or empty."""
    return Check(
        name=f"missing:{field}",
        label=f"Missing: {field}",
        fn=lambda item, f=field: not item["_fields"].get(f, "").strip(),
    )


# ── Database ───────────────────────────────────────────────────────────────────

def _open_db(db_path: Path) -> sqlite3.Connection:
    # Zotero locks its database while open and keeps recent changes in a
    # -wal file, so read a temporary copy of both, loaded into memory.
    with tempfile.TemporaryDirectory() as tmp:
        snapshot = Path(tmp) / db_path.name
        shutil.copy2(db_path, snapshot)
        wal = Path(f"{db_path}-wal")
        if wal.exists():
            shutil.copy2(wal, f"{snapshot}-wal")
        source = sqlite3.connect(snapshot)
        conn = sqlite3.connect(":memory:")
        source.backup(conn)
        source.close()
    conn.row_factory = sqlite3.Row
    return conn


def _get_items(conn: sqlite3.Connection) -> list[dict]:
    placeholders = ",".join("?" * len(IMPORT_TYPES))
    params = list(IMPORT_TYPES)

    item_rows = conn.execute(f"""
        SELECT i.itemID, i.key, it.typeName
        FROM items i
        JOIN itemTypes it ON i.itemTypeID = it.itemTypeID
        WHERE it.typeName IN ({placeholders})
        ORDER BY i.itemID
    """, params).fetchall()

    if not item_rows:
        return []

    field_rows = conn.execute(f"""
        SELECT id.itemID, f.fieldName, idv.value
        FROM itemData id
        JOIN fieldsCombined f ON id.fieldID = f.fieldID
        JOIN itemDataValues idv ON id.valueID = idv.valueID
        JOIN items i ON id.itemID = i.itemID
        JOIN itemTypes it ON i.itemTypeID = it.itemTypeID
        WHERE it.typeName IN ({placeholders})
    """, params).fetchall()

    fields_by_item: dict[int, dict[str, str]] = {}
    for r in field_rows:
        fields_by_item.setdefault(r["itemID"], {})[r["fieldName"]] = r["value"]

    items = []
    for r in item_rows:
        item_id = r["itemID"]
        fields = fields_by_item.get(item_id, {})
        date_str = fields.get("date", "").split()[0] if fields.get("date") else ""
        year_m = re.search(r"\b(\d{4})\b", date_str)
        extra = fields.get("extra", "")
        pmid_m = _PMID_RE.search(extra) if extra else None

        items.append({
            "key":      r["key"],
            "typeName": r["typeName"],
            "title":    fields.get("title", ""),
            "date":     date_str,
            "year":     year_m.group(1) if year_m else "",
            "doi":      fields.get("DOI", ""),
            "pmid":     fields.get("PMID", "") or (pmid_m.group(1) if pmid_m else ""),
            "abstract": fields.get("abstractNote", ""),
            "_fields":  fields,
        })

    return items


# ── Report ─────────────────────────────────────────────────────────────────────

def _run_checks(items: list[dict], checks: list[Check]) -> list[tuple[Check, list[dict]]]:
    return [(check, [item for item in items if check.fn(item)]) for check in checks]


def _render_report(results: list[tuple[Check, list[dict]]]) -> str:
    if not results:
        return "No checks ran.\n"

    parts = []
    for check, failed in results:
        n = len(failed)
        parts.append(f"## {check.label}")
        parts.append(f"{n} item{'s' if n != 1 else ''} affected")
        parts.append("")
        if failed:
            parts.append("| Key | Title | Year |")
            parts.append("|-----|-------|------|")
            for item in failed:
                title = item["title"].replace("|", "\\|")
                parts.append(f"| {item['key']} | {title} | {item['year']} |")
        parts.append("")

    return "\n".join(parts)


# ── CLI ────────────────────────────────────────────────────────────────────────

def main() -> None:
    all_checks = {**BUILTIN_CHECKS, **CUSTOM_CHECKS}

    parser = argparse.ArgumentParser(
        description="Audit Zotero item data quality.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=f"Built-in checks: {', '.join(BUILTIN_CHECKS)}",
    )
    parser.add_argument(
        "--check", action="append", dest="checks", metavar="NAME",
        help="Run a named check. Repeatable. Omit to run all built-in checks.",
    )
    parser.add_argument(
        "--field", action="append", dest="fields", metavar="FIELD",
        help=(
            "Check for missing values in FIELD (equivalent to --check missing FIELD). "
            "Repeatable. Field names are case-sensitive (e.g. DOI, abstractNote)."
        ),
    )
    parser.add_argument(
        "--output", action="store_true",
        help=f"Write report to {OUTPUT_FILE.name} in addition to stdout.",
    )
    parser.add_argument(
        "--db", type=Path, default=ZOTERO_DB, metavar="PATH",
        help="Path to zotero.sqlite (default: ~/Zotero/zotero.sqlite)",
    )
    args = parser.parse_args()

    checks_to_run: list[Check] = []

    if args.checks:
        for name in args.checks:
            if name not in all_checks:
                print(
                    f"Unknown check: {name!r}. Available: {', '.join(all_checks)}",
                    file=sys.stderr,
                )
                sys.exit(1)
            checks_to_run.append(all_checks[name])

    if args.fields:
        checks_to_run.extend(_missing_check(f) for f in args.fields)

    if not checks_to_run:
        checks_to_run = list(BUILTIN_CHECKS.values())

    conn = _open_db(args.db)
    try:
        items = _get_items(conn)
    finally:
        conn.close()

    report = _render_report(_run_checks(items, checks_to_run))

    print(report, end="")

    if args.output:
        OUTPUT_FILE.write_text(report, encoding="utf-8")
        print(f"Written: {OUTPUT_FILE}", file=sys.stderr)


if __name__ == "__main__":
    main()
