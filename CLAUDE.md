# CLAUDE.md

Three standalone Python scripts that read Zotero's local SQLite database. The README covers setup, config keys, frontmatter value expressions, and template tokens; update it when any of those change.

- `zotero_to_obsidian.py`: writes Markdown notes to an Obsidian vault, driven by `config.yaml` and `templates/`
- `zotero_audit.py`: reports items with missing or malformed metadata; `--output` also writes `zotero_audit_report.md`
- `zotero_index.py`: writes `zotero_field_index.md`, the item types and fields in use. Read it (or regenerate it) before guessing Zotero field names

## Running

Use the `zotero-obsidian` conda env (Python 3.13, PyYAML is the only dependency).

```bash
conda run -n zotero-obsidian python zotero_to_obsidian.py --dry-run
conda run -n zotero-obsidian python zotero_to_obsidian.py --dry-run --key RUBUMN2A
conda run -n zotero-obsidian python zotero_audit.py --check date
```

There are no tests or linter. Check sync changes with `--dry-run`. It doesn't render notes, so for rendering changes call `NoteBuilder.render()` from a throwaway script and inspect the string.

**Without `--dry-run`, the sync writes to the user's real vault.** The gitignored `config.local.yaml` overrides `output_directory`, and no flag redirects output. Ask before a real run, including one with `--key`.

## Invariants

- Zotero's database is read-only to us. Query only the in-memory snapshot, which includes the `-wal` file so it works while Zotero is open. Never open the live database directly.
- Reading notes hold the user's own writing: never overwrite, move, or delete an existing one. They are matched by `zotero_key` in frontmatter, so a renamed note is still recognized (though the import note keeps linking to the original name). A file already at the target path also counts as existing, in case its frontmatter is broken.
- Import notes are disposable and overwritten on every run.
- An item gets an import note if it has annotations with text or a comment, or has `include_tag`. It gets a reading note only if it has the tag.

## Gotchas

- `IMPORT_TYPES`, the database snapshot code, and PMID/date parsing are duplicated across scripts because each one is standalone. Apply a change to every copy.
- In frontmatter resolution, `_OMIT` drops the field, while `None` writes a blank `key:`, which Obsidian shows as a checkbox (used by `read:`).
- A config string that matches any key in the `build_item` dict is looked up, not used literally. Adding a key there can change the meaning of existing configs.
- Zotero stores dates as `YYYY-MM-DD original text`, with `00` for unknown parts (`2024-05-00`). Those partial dates don't parse, so the sync omits `date` and the audit's `date` check flags them. Keep the two in agreement.
- Annotations belong to the PDF attachment, not the paper: join `itemAnnotations` → `itemAttachments` → parent item.
- `Papers.base` depends on frontmatter names and on the `[[Papers]]` category in `config.yaml`; rename them together.
- `Papers/` holds committed example output, not the user's vault.

## Style

Match the existing code, even where personal skills differ: `from pathlib import Path` imports, methods in logical rather than alphabetical order, short docstrings only where useful, aligned assignments, and `# ── Section ──` dividers.
