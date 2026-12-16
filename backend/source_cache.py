"""Versioned parsed SQL originals. Callers retain their existing access checks."""

from dataclasses import dataclass
from pathlib import Path
import sqlite3
from sys import getsizeof

import snapshot_cache
import sources


@dataclass(frozen=True)
class ParsedSource:
    sections: tuple
    legacy: tuple = ()


_parsed = snapshot_cache.BoundedCache(128, 16 * 1024 * 1024)


def _weight(source):
    def size(value):
        if isinstance(value, dict):
            return getsizeof(value) + sum(size(k) + size(v) for k, v in value.items())
        if isinstance(value, tuple):
            return getsizeof(value) + sum(size(child) for child in value)
        if isinstance(value, sources.Section):
            return getsizeof(value) + size(vars(value))
        return getsizeof(value)

    return getsizeof(source) + size(source.sections) + size(source.legacy)


def _identity(connection, document_id, filename=None):
    guard = 'JOIN snapshot_cache_ready a ON a.id=1' if getattr(connection, 'is_mysql', False) else ''
    try:
        row = connection.execute(f"""SELECT d.filename,d.version,r.revision
            FROM documents d JOIN document_parse_revisions r ON r.id=d.id {guard} WHERE d.id=?""",
                                 (document_id,)).fetchone()
    except sqlite3.OperationalError:
        return None
    if row is None:
        return None
    name = filename if filename is not None else row['filename']
    return document_id, row['version'], row['revision'], name


def cached_sections(connection, document_id):
    """Reuse checked sections without forcing eager parsing for a preamble read."""
    parsed = _parsed.peek(_identity(connection, document_id))
    return parsed.sections if parsed is not None else None


def _get(connection, document_id, filename=None):
    key = _identity(connection, document_id, filename)
    if key is None:
        return None
    _, _, revision, name = key

    def load():
        current = connection.execute("""SELECT d.content FROM documents d
            JOIN document_parse_revisions r ON r.id=d.id WHERE d.id=? AND r.revision=?""",
                                     (document_id, revision)).fetchone()
        if current is None:
            return None
        raw = current['content']
        canonical = tuple(sources.sections(name, raw))
        legacy = ()
        if Path(name).suffix.lower() in {'.txt', '.md', '.markdown'} and b'\r' in raw:
            legacy = tuple(sources.sections(name, raw, legacy_text=True))
        return ParsedSource(canonical, legacy)

    return _parsed.get(key, load, weight=_weight)


def document_sections(connection, document_id):
    parsed = _get(connection, document_id)
    if parsed is not None:
        return parsed.sections
    row = connection.execute('SELECT filename,content FROM documents WHERE id=?', (document_id,)).fetchone()
    return tuple(sources.sections(row['filename'],row['content'])) if row else ()


def context(connection, document_id, filename, locator, expected):
    try:
        parsed = _get(connection, document_id, filename)
    except Exception:
        # The legacy reader can succeed before a malformed later page is parsed.
        parsed = None
    if parsed is not None:
        result = sources._section_context(iter(parsed.sections), locator, expected)
        if result is None and parsed.legacy:
            return sources._section_context(iter(parsed.legacy), locator, expected)
        return result
    row = connection.execute('SELECT content FROM documents WHERE id=?', (document_id,)).fetchone()
    return sources.source_context(filename, row['content'], locator, expected) if row else None
