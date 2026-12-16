"""Publication-only validity proof from SQL source text, never vector payload.

Only labelled declarations in the document preamble are authoritative here.
Names, filename years, quoted examples and ordinary body prose are not rules.
Unknown or unstructured applicability remains a separate unresolved problem.
"""
from datetime import date, datetime, timedelta, timezone
import re

import sources
import source_cache

VERSION = 'source-validity-v1'
DATE = r'(?:\d{4}[-/]\d{1,2}[-/]\d{1,2}|\d{4}年\d{1,2}月\d{1,2}日)'
DECLARATION = re.compile(r'^\s*(?:版本状态|效力状态|有效状态|有效期至|失效日期|废止日期|生效日期|Status|Valid until|Expires|Effective from)\s*[:：]\s*(.+)$', re.I)
RETIRED = re.compile(r'^(?:已废止|已失效|已过期|已被[^。；;\n]{1,80}(?:替代|取代)|superseded\b|expired\b|repealed\b|obsolete\b)', re.I)
END = re.compile(rf'(?:有效期至|失效日期|废止日期|valid until|expires)\s*[:：]?\s*({DATE})|(?:于|on)\s*({DATE})\s*(?:废止|失效|到期|repealed|expired)', re.I)
START = re.compile(rf'(?:生效日期|effective from)\s*[:：]?\s*({DATE})|(?:自|from)\s*({DATE})\s*(?:起)?(?:生效|实施|effective)', re.I)


def today():
    return datetime.now(timezone(timedelta(hours=8))).date().isoformat()


def parsed_date(value):
    numbers = [int(item) for item in re.findall(r'\d+', value)]
    return date(*numbers)


def inspect(filename, raw, as_of):
    return _inspect_sections(sources.sections(filename, raw), as_of)


def _inspect_sections(sections, as_of):
    point = date.fromisoformat(as_of)
    declarations = []
    for section in sections:
        # The preamble ends at the first body section; quoted policies in body
        # text must not retire their enclosing document.
        if re.search(r'^\s*#{2,6}\s+', section.text, re.M):
            break
        for line in section.text.splitlines():
            match = DECLARATION.match(line)
            if match:
                declarations.append((line.strip(), match.group(1)))
    for line, value in declarations:
        end_match = END.search(line)
        start_match = START.search(line)
        try:
            end = parsed_date(next(item for item in end_match.groups() if item)) if end_match else None
            start = parsed_date(next(item for item in start_match.groups() if item)) if start_match else None
        except ValueError:
            return dict(blocked=True, reason='uncertain_validity_date', source_quote=line, as_of=as_of)
        inclusive_end = bool(re.search(r'有效期至|valid until', line, re.I))
        expired = end is not None and (point > end if inclusive_end else point >= end)
        if expired:
            return dict(blocked=True, reason='expired_source', source_quote=line, as_of=as_of, boundary=end.isoformat())
        if RETIRED.match(value) and (end is None or expired):
            return dict(blocked=True, reason='superseded_source', source_quote=line, as_of=as_of)
        if start is not None and point < start:
            return dict(blocked=True, reason='not_yet_effective_source', source_quote=line, as_of=as_of, boundary=start.isoformat())
    return dict(blocked=False, reason=None, as_of=as_of)


def for_document(connection, document_id, as_of):
    # Caller first performs existing SQL authorization and citation verification.
    cached = source_cache.cached_sections(connection, document_id)
    if cached is not None:
        return dict(_inspect_sections(cached, as_of), document_id=document_id)
    row = connection.execute('SELECT filename,content FROM documents WHERE id=?', (document_id,)).fetchone()
    if row is None:
        return dict(blocked=True, reason='source_missing', document_id=document_id, as_of=as_of)
    return dict(inspect(row['filename'], row['content'], as_of), document_id=document_id)
