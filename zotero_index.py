#!/usr/bin/env python3
"""Query the Zotero SQLite database and write zotero_field_index.md to the repo root."""

import argparse
import shutil
import sqlite3
import tempfile
from pathlib import Path

ZOTERO_DB = Path("~/Zotero/zotero.sqlite").expanduser()
SCRIPT_DIR = Path(__file__).parent
OUTPUT_FILE = SCRIPT_DIR / "zotero_field_index.md"

ANNOTATION_TYPE_NAME = {1: "highlight", 2: "note", 3: "underline", 4: "image", 5: "ink"}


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


def _item_types(conn: sqlite3.Connection) -> list[dict]:
    rows = conn.execute("""
        SELECT it.typeName, COUNT(i.itemID) AS count
        FROM itemTypes it
        LEFT JOIN items i ON it.itemTypeID = i.itemTypeID
        GROUP BY it.typeName
        ORDER BY count DESC, it.typeName
    """).fetchall()
    return [dict(r) for r in rows]


def _fields_summary(conn: sqlite3.Connection) -> list[dict]:
    count_rows = conn.execute("""
        SELECT f.fieldName,
               COUNT(DISTINCT CASE WHEN idv.value IS NOT NULL AND idv.value != ''
                                   THEN id.itemID END) AS count
        FROM fieldsCombined f
        LEFT JOIN itemData id ON f.fieldID = id.fieldID
        LEFT JOIN itemDataValues idv ON id.valueID = idv.valueID
        GROUP BY f.fieldName
        ORDER BY count DESC, f.fieldName
    """).fetchall()

    type_rows = conn.execute("""
        SELECT DISTINCT f.fieldName, it.typeName
        FROM fieldsCombined f
        JOIN itemData id ON f.fieldID = id.fieldID
        JOIN itemDataValues idv ON id.valueID = idv.valueID
        JOIN items i ON id.itemID = i.itemID
        JOIN itemTypes it ON i.itemTypeID = it.itemTypeID
        WHERE idv.value IS NOT NULL AND idv.value != ''
        ORDER BY f.fieldName, it.typeName
    """).fetchall()

    types_by_field: dict[str, list[str]] = {}
    for r in type_rows:
        types_by_field.setdefault(r["fieldName"], []).append(r["typeName"])

    return [
        {
            "field": r["fieldName"],
            "count": r["count"],
            "types": ", ".join(types_by_field.get(r["fieldName"], [])),
        }
        for r in count_rows
    ]


def _creator_types(conn: sqlite3.Connection) -> list[dict]:
    rows = conn.execute("""
        SELECT ct.creatorType, COUNT(*) AS count
        FROM itemCreators ic
        JOIN creatorTypes ct ON ic.creatorTypeID = ct.creatorTypeID
        GROUP BY ct.creatorType
        ORDER BY count DESC
    """).fetchall()
    return [dict(r) for r in rows]


def _annotation_types(conn: sqlite3.Connection) -> list[dict]:
    rows = conn.execute("""
        SELECT type, COUNT(*) AS count
        FROM itemAnnotations
        GROUP BY type
        ORDER BY type
    """).fetchall()
    return [
        {"name": ANNOTATION_TYPE_NAME.get(r["type"], f"type_{r['type']}"), "count": r["count"]}
        for r in rows
    ]


def _md_table(headers: list[str], rows: list[list]) -> str:
    sep = "|" + "|".join("---|" for _ in headers)
    header_row = "| " + " | ".join(headers) + " |"
    data_rows = ["| " + " | ".join(str(c) for c in row) + " |" for row in rows]
    return "\n".join([header_row, sep] + data_rows)


def _render(item_types, fields, creator_types, annotation_types) -> str:
    parts = [
        "# Zotero Field Index",
        "",
        "## Item Types",
        "",
        _md_table(["Type", "Count"], [[r["typeName"], r["count"]] for r in item_types]),
        "",
        "## Fields",
        "",
        _md_table(
            ["Field", "Items with Value", "Used By"],
            [[r["field"], r["count"], r["types"]] for r in fields],
        ),
        "",
        "## Creator Types",
        "",
        _md_table(["Creator Type", "Count"], [[r["creatorType"], r["count"]] for r in creator_types]),
        "",
        "## Annotation Types",
        "",
        _md_table(["Annotation Type", "Count"], [[r["name"], r["count"]] for r in annotation_types]),
        "",
    ]
    return "\n".join(parts)


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Write a Markdown field index for the Zotero library."
    )
    parser.add_argument(
        "--db", type=Path, default=ZOTERO_DB, metavar="PATH",
        help="Path to zotero.sqlite (default: ~/Zotero/zotero.sqlite)",
    )
    args = parser.parse_args()

    conn = _open_db(args.db)
    try:
        md = _render(
            _item_types(conn),
            _fields_summary(conn),
            _creator_types(conn),
            _annotation_types(conn),
        )
    finally:
        conn.close()

    OUTPUT_FILE.write_text(md, encoding="utf-8")
    print(f"Written: {OUTPUT_FILE}")


if __name__ == "__main__":
    main()
