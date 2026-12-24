#!/usr/bin/env python3
"""Sync Zotero items to an Obsidian vault by reading from the local SQLite database."""

from __future__ import annotations

import argparse
import html
import re
import shutil
import sqlite3
import sys
import tempfile
from datetime import date, datetime, timezone
from pathlib import Path

import yaml

# ── Constants ──────────────────────────────────────────────────────────────────
SCRIPT_DIR = Path(__file__).parent

# Sentinel returned by _resolve_value to signal "omit this field from frontmatter".
# Distinct from None, which represents an explicit YAML null (e.g. `read:`).
_OMIT = object()

# Render None as a blank YAML null ("key:") rather than the word "null".
# Obsidian treats blank-value keys as boolean checkboxes.
yaml.add_representer(
    type(None),
    lambda dumper, _: dumper.represent_scalar("tag:yaml.org,2002:null", ""),
)

IMPORT_TYPES = frozenset({
    "journalArticle", "conferencePaper", "preprint",
    "book", "bookSection", "report",
})

COLOR_EMOJI = {
    "#ffd400": "🟡",  # yellow
    "#facd5a": "🟡",  # light yellow
    "#f19837": "🟡",  # orange (no orange block emoji)
    "#ff6666": "🔴",  # red
    "#5fb236": "🟢",  # green
    "#2ea8e5": "🔵",  # blue
    "#a28ae5": "🟣",  # purple
    "#e56eee": "🟣",  # magenta -> purple (closest)
    "#aaaaaa": "⬜",  # gray
}

ANNOTATION_TYPE_NAME = {1: "highlight", 2: "note", 3: "underline", 4: "image", 5: "ink"}

_PMID_RE = re.compile(r"PMID:\s*(\d+)")


# ── ZoteroReader ───────────────────────────────────────────────────────────────

class ZoteroReader:
    """Read-only access to the Zotero SQLite database."""

    def __init__(self, db_path: Path) -> None:
        # Zotero locks its database while open and keeps recent changes in a
        # -wal file, so read a temporary copy of both, loaded into memory.
        with tempfile.TemporaryDirectory() as tmp:
            snapshot = Path(tmp) / db_path.name
            shutil.copy2(db_path, snapshot)
            wal = Path(f"{db_path}-wal")
            if wal.exists():
                shutil.copy2(wal, f"{snapshot}-wal")
            source = sqlite3.connect(snapshot)
            self.conn = sqlite3.connect(":memory:")
            source.backup(self.conn)
            source.close()
        self.conn.row_factory = sqlite3.Row

    def close(self) -> None:
        self.conn.close()

    def get_qualifying_items(self, key: str | None = None) -> list[dict]:
        placeholders = ",".join("?" * len(IMPORT_TYPES))
        params: list = list(IMPORT_TYPES)
        extra = ""
        if key:
            extra = " AND i.key = ?"
            params.append(key)
        rows = self.conn.execute(f"""
            SELECT i.itemID, i.key, it.typeName
            FROM items i
            JOIN itemTypes it ON i.itemTypeID = it.itemTypeID
            WHERE it.typeName IN ({placeholders}){extra}
            ORDER BY i.itemID
        """, params).fetchall()
        return [dict(r) for r in rows]

    def _get_fields(self, item_id: int) -> dict:
        rows = self.conn.execute("""
            SELECT f.fieldName, idv.value
            FROM itemData id
            JOIN fieldsCombined f ON id.fieldID = f.fieldID
            JOIN itemDataValues idv ON id.valueID = idv.valueID
            WHERE id.itemID = ?
        """, (item_id,)).fetchall()
        return {r[0]: r[1] for r in rows}

    def _get_authors(self, item_id: int) -> list[dict]:
        rows = self.conn.execute("""
            SELECT c.firstName, c.lastName, ct.creatorType, ic.orderIndex
            FROM itemCreators ic
            JOIN creators c ON ic.creatorID = c.creatorID
            JOIN creatorTypes ct ON ic.creatorTypeID = ct.creatorTypeID
            WHERE ic.itemID = ?
            ORDER BY ic.orderIndex
        """, (item_id,)).fetchall()
        return [dict(r) for r in rows]

    def _get_annotations(self, item_id: int) -> list[dict]:
        # Annotations live on PDF attachments; traverse attachment -> paper chain.
        rows = self.conn.execute("""
            SELECT ia.type, ia.text, ia.comment, ia.color, ia.pageLabel
            FROM itemAnnotations ia
            JOIN itemAttachments att ON ia.parentItemID = att.itemID
            WHERE att.parentItemID = ?
            ORDER BY ia.sortIndex
        """, (item_id,)).fetchall()
        return [dict(r) for r in rows]

    def has_tag(self, item_id: int, tag: str) -> bool:
        row = self.conn.execute("""
            SELECT 1
            FROM itemTags itg
            JOIN tags t ON itg.tagID = t.tagID
            WHERE itg.itemID = ? AND t.name = ?
        """, (item_id, tag)).fetchone()
        return row is not None

    def _get_notes(self, item_id: int) -> list[str]:
        rows = self.conn.execute(
            "SELECT note FROM itemNotes WHERE parentItemID = ?", (item_id,)
        ).fetchall()
        return [r[0] for r in rows if r[0]]

    def _get_extra(self, item_id: int) -> str:
        """Parse PMID from the free-text extra field (e.g. 'PMID: 12345678')."""
        row = self.conn.execute("""
            SELECT idv.value
            FROM itemData id
            JOIN fieldsCombined f ON id.fieldID = f.fieldID
            JOIN itemDataValues idv ON id.valueID = idv.valueID
            WHERE id.itemID = ? AND f.fieldName = 'extra'
        """, (item_id,)).fetchone()
        if not row:
            return ""
        m = _PMID_RE.search(row[0])
        return m.group(1) if m else ""

    def build_item(self, item_id: int, key: str, type_name: str) -> dict:
        fields = self._get_fields(item_id)
        date_str = fields.get("date", "").split()[0] if fields.get("date") else ""
        m = re.search(r"\b(\d{4})\b", date_str)
        year = m.group(1) if m else ""
        try:
            date_val: date | str = date.fromisoformat(date_str)
        except ValueError:
            date_val = ""
        # Direct PMID field takes priority; fall back to parsing the extra field.
        pmid = fields.get("PMID", "") or self._get_extra(item_id)
        return {
            "itemID":      item_id,
            "key":         key,
            "typeName":    type_name,
            "title":       fields.get("title", ""),
            "abstract":    fields.get("abstractNote", ""),
            "doi":         fields.get("DOI", ""),
            "url":         fields.get("url", ""),
            "journal":     fields.get("publicationTitle", ""),
            "date":        date_val,
            "year":        year,
            "volume":      fields.get("volume", ""),
            "issue":       fields.get("issue", ""),
            "pages":       fields.get("pages", ""),
            "pmid":        pmid,
            "authors":     self._get_authors(item_id),
            "annotations": self._get_annotations(item_id),
            "notes":       self._get_notes(item_id),
        }


# ── NoteBuilder ────────────────────────────────────────────────────────────────

class NoteBuilder:
    """Render Markdown notes from a Zotero item dict using external templates and config."""

    def __init__(self, color_emojis: bool = True) -> None:
        self.color_emojis = color_emojis

    def _author_names(self, authors: list[dict]) -> list[str]:
        out = []
        for a in authors:
            first, last = (a.get("firstName") or "").strip(), (a.get("lastName") or "").strip()
            if first and last:
                out.append(f"{first} {last}")
            elif last:
                out.append(last)
            elif first:
                out.append(first)
        return out

    def _authors_wikilink(self, authors: list[dict]):
        """First and last author as [[wikilink]] strings; _OMIT if no authors."""
        if not authors:
            return _OMIT
        selected = [authors[0]] if len(authors) == 1 else [authors[0], authors[-1]]
        out = []
        for a in selected:
            first = (a.get("firstName") or "").strip()
            last  = (a.get("lastName")  or "").strip()
            name  = f"{first} {last}".strip() if first else last
            if name:
                out.append(f"[[{name}]]")
        return out if out else _OMIT

    def _journal_wikilink(self, journal: str):
        return f"[[{journal}]]" if journal else _OMIT

    def _strip_html(self, text: str) -> str:
        text = html.unescape(text)
        text = re.sub(r"<[^>]+>", "", text)
        return re.sub(r"\s+", " ", text).strip()

    def _annotation_emoji(self, color: str | None) -> str:
        return COLOR_EMOJI.get((color or "").lower(), "⬜")

    def _format_annotation(self, ann: dict) -> str:
        text    = (ann.get("text") or "").strip()
        comment = (ann.get("comment") or "").strip()
        if not text and not comment:
            return ""
        page     = ann.get("pageLabel") or ""
        page_str = f" (p. {page})" if page else ""
        lines = []
        if text:
            if self.color_emojis:
                emoji = self._annotation_emoji(ann.get("color"))
                lines.append(f"> {emoji} {text}{page_str}")
            else:
                lines.append(f"> {text}{page_str}")
        if comment:
            lines.append(f"> *{comment}*")
        return "\n".join(lines)

    def _dump_frontmatter(self, data: dict) -> str:
        clean = {k: v for k, v in data.items() if v is not None and v != ""}
        return yaml.dump(clean, allow_unicode=True, default_flow_style=False, sort_keys=False)

    def _resolve_value(self, value, item: dict):
        """
        Resolve a config frontmatter value to its final form:
          - list               → each element resolved; _OMIT elements dropped
          - None               → kept as-is (explicit YAML null, e.g. `read:`)
          - "today"            → today's date as YYYY-MM-DD
          - "authors_wikilink" → first/last authors as [[Name]] wikilinks
          - "journal_wikilink" → journal wrapped in [[...]]
          - "import_wikilink"  → [[key + import filename_suffix]], links to the highlights file
          - "reading_wikilink" → [[key + reading filename_suffix]]; _OMIT if no reading note
          - other string matching an item dict key → looked-up value (_OMIT if empty)
          - other string       → static value returned as-is
        """
        if isinstance(value, list):
            resolved = [self._resolve_value(v, item) for v in value]
            result = [r for r in resolved if r is not _OMIT]
            return result if result else _OMIT
        if not isinstance(value, str):
            return value  # None passes through as explicit YAML null
        if value == "today":
            return datetime.now(timezone.utc).strftime("%Y-%m-%d")
        if value == "authors_wikilink":
            return self._authors_wikilink(item["authors"])
        if value == "journal_wikilink":
            return self._journal_wikilink(item.get("journal", ""))
        if value == "import_wikilink":
            return f"[[{item['_import_name']}]]"
        if value == "reading_wikilink":
            # Omit rather than link to a reading note that doesn't exist.
            if not item.get("_has_reading", True):
                return _OMIT
            return f"[[{item['_reading_name']}]]"
        if value in item:
            result = item[value]
            # Empty variable lookups are omitted so the field doesn't clutter the FM.
            if isinstance(result, str) and not result:
                return _OMIT
            return result
        # Static string — returned as-is (no special meaning).
        return value

    def _build_frontmatter(self, fm_config: dict, item: dict) -> str:
        fm = {k: self._resolve_value(v, item) for k, v in fm_config.items()}
        # Drop _OMIT (empty variable lookups); keep None (explicit config nulls like `read:`).
        clean = {k: v for k, v in fm.items() if v is not _OMIT}
        return yaml.dump(clean, allow_unicode=True, default_flow_style=False, sort_keys=False)

    def _render_body(self, body: str, item: dict) -> str:
        abstract = item.get("abstract", "") or ""

        ann_blocks = [self._format_annotation(a) for a in item["annotations"]]
        ann_blocks = [b for b in ann_blocks if b]
        highlights = "\n\n".join(ann_blocks)

        note_parts = []
        for note_html in item["notes"]:
            plain = self._strip_html(note_html)
            if plain:
                note_parts.append(plain)
        notes = "\n\n".join(note_parts)

        body = body.replace("{{ABSTRACT}}", abstract)
        body = body.replace("{{HIGHLIGHTS}}", highlights)
        body = body.replace("{{NOTES FROM ZOTERO}}", notes)
        return body

    def render(self, item: dict, note_type: str, config: dict, script_dir: Path) -> str:
        section       = config[note_type]
        template_path = script_dir / section["template"]
        template      = template_path.read_text(encoding="utf-8")

        # Split on --- to separate the template's placeholder frontmatter from the body.
        parts = template.split("---", 2)
        body  = parts[2] if len(parts) >= 3 else "\n"

        # Inject computed filenames so import_wikilink / reading_wikilink can resolve them.
        imp_suffix  = config["import_note"].get("filename_suffix", "")
        read_suffix = config["reading_note"].get("filename_suffix", "")
        item = {**item,
                "_import_name":  item["key"] + imp_suffix,
                "_reading_name": item["key"] + read_suffix}

        fm_str = self._build_frontmatter(section["frontmatter"], item)

        if note_type == "import_note":
            body = self._render_body(body, item)

        return f"---\n{fm_str.rstrip()}\n---{body}"


# ── ObsidianWriter ─────────────────────────────────────────────────────────────

class ObsidianWriter:
    """Handle all Obsidian vault file I/O."""

    def __init__(self, output_directory: Path, lit_dir: str, reading_dir: str) -> None:
        self.lit_path     = output_directory / lit_dir
        self.reading_path = output_directory / reading_dir
        self._key_cache: dict[str, Path] | None = None

    def _build_key_cache(self) -> dict[str, Path]:
        cache: dict[str, Path] = {}
        if not self.reading_path.exists():
            return cache
        for md_file in self.reading_path.rglob("*.md"):
            try:
                fm = _parse_frontmatter(md_file.read_text(encoding="utf-8"))
                key = fm.get("zotero_key")
                if key:
                    cache[str(key)] = md_file
            except Exception:
                pass
        return cache

    def _cache(self) -> dict[str, Path]:
        if self._key_cache is None:
            self._key_cache = self._build_key_cache()
        return self._key_cache

    def reading_note_exists(self, key: str) -> bool:
        return key in self._cache()

    def write_import_note(self, path: Path, content: str) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")

    def write_reading_note(self, path: Path, content: str, key: str) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
        self._cache()[key] = path

    def import_path(self, filename: str) -> Path:
        return self.lit_path / f"{filename}.md"

    def reading_path_for(self, filename: str) -> Path:
        return self.reading_path / f"{filename}.md"


# ── Helpers ────────────────────────────────────────────────────────────────────

def _parse_frontmatter(content: str) -> dict:
    """Extract and parse YAML frontmatter from the block between the first two --- delimiters."""
    parts = content.split("---", 2)
    if len(parts) < 3:
        return {}
    try:
        result = yaml.safe_load(parts[1])
        return result if isinstance(result, dict) else {}
    except yaml.YAMLError:
        return {}


def _load_config(config_path: Path) -> dict:
    with config_path.open(encoding="utf-8") as f:
        return yaml.safe_load(f)



# ── main ───────────────────────────────────────────────────────────────────────

def main() -> None:
    parser = argparse.ArgumentParser(
        description="Sync Zotero items to an Obsidian vault."
    )
    parser.add_argument(
        "--dry-run", action="store_true",
        help="Print what would be written without touching any files.",
    )
    parser.add_argument(
        "--key", metavar="KEY",
        help="Process only the Zotero item with this key (useful for testing).",
    )
    args = parser.parse_args()

    config   = _load_config(SCRIPT_DIR / "config.yaml")
    settings = config["settings"]

    # Machine-specific output path, kept out of git.
    local_config = SCRIPT_DIR / "config.local.yaml"
    if local_config.exists():
        settings["output_directory"] = _load_config(local_config)["output_directory"]

    zotero_db      = Path(settings["zotero_db"]).expanduser()
    output_directory = Path(settings["output_directory"]).expanduser()
    literature_dir = settings["literature_dir"]
    reading_dir    = settings["reading_dir"]
    color_emojis   = bool(settings.get("color_emojis", True))
    include_tag    = settings.get("include_tag", "obsidian")

    reader  = ZoteroReader(zotero_db)
    builder = NoteBuilder(color_emojis=color_emojis)
    writer  = ObsidianWriter(output_directory, literature_dir, reading_dir)

    items_meta = reader.get_qualifying_items(key=args.key)
    if args.key and not items_meta:
        print(f"No qualifying item found with key: {args.key}", file=sys.stderr)
        sys.exit(1)

    import_written   = 0
    reading_created  = 0
    reading_skipped  = 0
    items_skipped    = 0

    for meta in items_meta:
        item        = reader.build_item(meta["itemID"], meta["key"], meta["typeName"])
        imp_name    = item["key"] + config["import_note"].get("filename_suffix", "")
        read_name   = item["key"] + config["reading_note"].get("filename_suffix", "")
        imp_path    = writer.import_path(imp_name)
        read_path   = writer.reading_path_for(read_name)
        # Also check the path: a note with broken frontmatter has no readable zotero_key.
        read_exists = writer.reading_note_exists(item["key"]) or read_path.exists()

        # Highlights note: item has annotations or the include tag.
        # Reading note: item has the include tag (existing reading notes are never touched).
        tagged          = reader.has_tag(meta["itemID"], include_tag)
        has_annotations = any(builder._format_annotation(a) for a in item["annotations"])
        write_import    = has_annotations or tagged
        create_reading  = tagged and not read_exists
        item["_has_reading"] = read_exists or create_reading

        if not write_import:
            items_skipped += 1
            if args.dry_run and args.key:
                print(f"[{item['key']}] SKIP (no annotations and no '{include_tag}' tag)")
            continue

        if args.dry_run:
            print(f"[{item['key']}] import={imp_name!r}  reading={read_name!r}")
            print(f"  Import note:  {imp_path}  → WRITE")
            if read_exists:
                print(f"  Reading note: SKIP (already exists)")
            elif create_reading:
                print(f"  Reading note: {read_path}  → CREATE")
            else:
                print(f"  Reading note: SKIP (no '{include_tag}' tag)")
        else:
            writer.write_import_note(imp_path, builder.render(item, "import_note", config, SCRIPT_DIR))
            if create_reading:
                writer.write_reading_note(
                    read_path,
                    builder.render(item, "reading_note", config, SCRIPT_DIR),
                    item["key"],
                )

        import_written += 1
        if create_reading:
            reading_created += 1
        else:
            reading_skipped += 1

    reader.close()

    if args.dry_run:
        print(f"\n--- Dry run summary ---")
        print(f"Items found:           {len(items_meta)}")
        print(f"Items skipped:         {items_skipped} (no annotations or '{include_tag}' tag)")
        print(f"Import notes:          {import_written}")
        print(f"Reading notes created: {reading_created}")
        print(f"Reading notes skipped: {reading_skipped}")
    else:
        print(f"Items skipped:         {items_skipped}")
        print(f"Import notes written:  {import_written}")
        print(f"Reading notes created: {reading_created}")
        print(f"Reading notes skipped: {reading_skipped}")


if __name__ == "__main__":
    main()
