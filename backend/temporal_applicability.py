"""Resolve a question's calendar anchor and check authorized SQL sources at that date."""
import calendar
from collections import OrderedDict
from datetime import date, timedelta
import hashlib
import re
from threading import Lock

import request_timing
import sources
import source_cache
import temporal_evidence

# Only decoded declaration metadata is retained. Authorizations and publication
# eligibility are queried from SQL in each transaction.
_CATALOG_CACHE = OrderedDict()
_CATALOG_LOCK = Lock()


_YEAR = re.compile(r'(?<!\d)(\d{4})年(?![\d〇零一二三四五六七八九十])')
_DATE = re.compile(temporal_evidence.DATE)
_OFFSET = re.compile(r'(\d{1,4}|[一二两三四五六七八九十百]{1,6})(?:个)?(月|年)(之?前)')
_QUARTER = re.compile(r'(本|这|上)(?:个)?季度(首日|第一天|末日|末|初)?')
_CURRENT = re.compile(r'现在|目前|现行|今年|当前|今天|如今')
_FAMILY = re.compile(r'^\s*(?:制度名称|文件名称|Policy name)\s*[:：]\s*(.+?)\s*$', re.I)
_TITLE = re.compile(r'^#\s+(.+)$')
_TITLE_VERSION = re.compile(r'\s*(?:第?\d+(?:\.\d+)*版|[vV]\d+(?:\.\d+)*)\s*$')


def _shift_months(point, offset):
    year, month = divmod(point.year * 12 + point.month - 1 + offset, 12)
    month += 1
    return date(year, month, min(point.day, calendar.monthrange(year, month)[1]))


def resolve(question, reference_date):
    """A missing point on a previous-edition request needs the family's current start."""
    import confidence
    reference = date.fromisoformat(reference_date)
    text = confidence.normalize(question)

    def answer(kind, match=None, point=reference):
        return dict(kind=kind, expression=match.group() if match else '',
                    point=point.isoformat() if point else None, question=question)

    match = re.search(r'上一(?:个)?版(?:本)?|前一版(?:本)?', text)
    if match:
        return answer('explicit_historical', match, None)
    try:
        match = _DATE.search(text)
        if match:
            return answer('explicit_historical', match, temporal_evidence.parsed_date(match.group()))
        match = _YEAR.search(text)
        if match:
            return answer('explicit_historical', match, _shift_months(reference, 12 * (int(match[1]) - reference.year)))
        match = re.search(r'去年|前年', text)
        if match:
            return answer('explicit_historical', match, _shift_months(reference, -12 if match.group() == '去年' else -24))
        match = _QUARTER.search(text)
        if match:
            start = reference.replace(month=3 * ((reference.month - 1) // 3) + 1, day=1)
            if match[1] == '上':
                start = _shift_months(start, -3)
            point = _shift_months(start, 3) - timedelta(days=1) if match[2] in {'末', '末日'} else start
            return answer('relative', match, point)
        match = re.search(r'上个?月', text)
        if match:
            return answer('relative', match, _shift_months(reference, -1))
        match = _OFFSET.search(text)
        # A deadline relative to a workflow event is not a calendar reference.
        event_relative = confidence.relative_timing(text) and not re.match(r'^\s*(?:在|按)?(?:\d|[一二两三四五六七八九十])', text)
        if match and not event_relative and not re.search(r'(?:提前|至少|至多|办理|申请|到期|登记|入职)\s*$', text[:match.start()]):
            months = int(confidence.measure_value(match[1])) * (12 if match[2] == '年' else 1)
            return answer('relative', match, _shift_months(reference, -months))
    except (ValueError, OverflowError):
        return dict(answer('current', match), fallback='invalid_date')
    match = _CURRENT.search(text)
    if match:
        return answer('current', match)
    if re.search(r'当时|过去|以前|某年|曾经|那年|那时|上次', text):
        return dict(answer('current'), fallback='unresolved')
    return answer('none')


def _preamble(sections):
    for section in sections:
        for line in section.text.splitlines():
            if re.match(r'^\s*#{2,6}\s+', line):
                return
            yield line.strip()


def source_policy(filename, raw):
    """Read labelled declarations only. Keep evidence and inclusive ISO boundaries."""
    return _policy_from_sections(sources.sections(filename, raw))


def _policy_from_sections(sections):
    family = title = None
    expense_basis = False
    declarations = []
    starts, ends = set(), set()
    retired = invalid = False
    for line in _preamble(sections):
        if re.fullmatch(r'(?:适用口径|适用日期|适用依据|适用时间)\s*[:：]\s*(?:按|以)?费用发生(?:日|日期)(?:为准)?[。.]?', line):
            expense_basis = True
        family_match = _FAMILY.match(line)
        if family_match:
            family = family_match[1]
        heading = _TITLE.match(line)
        if heading and not title:
            title = _TITLE_VERSION.sub('', heading[1]).strip()
        declaration = temporal_evidence.DECLARATION.match(line)
        if not declaration:
            continue
        declarations.append(line)
        retired |= bool(temporal_evidence.RETIRED.match(declaration[1]))
        try:
            for match in temporal_evidence.START.finditer(line):
                starts.add(temporal_evidence.parsed_date(match[1] or match[2]))
            for match in temporal_evidence.END.finditer(line):
                end = temporal_evidence.parsed_date(match[1] or match[2])
                if not re.search(r'有效期至|valid until', match.group(), re.I):
                    end -= timedelta(days=1)
                ends.add(end)
        except (ValueError, OverflowError):
            invalid = True
    start, end = max(starts, default=None), min(ends, default=None)
    invalid |= len(starts) > 1 or (start is not None and end is not None and end < start)
    status = 'invalid' if invalid else 'retired' if retired else 'dated' if start or end else 'unknown'
    return dict(**({'expense_basis': True} if expense_basis else {}), family=family or title, start=start.isoformat() if start else None,
                end=end.isoformat() if end else None, status=status, declarations=declarations)


def _reason(policy, point, require_known):
    if policy['status'] == 'invalid':
        return 'uncertain_validity_date'
    if policy['start'] and point < policy['start']:
        return 'not_yet_effective_source'
    if policy['end'] and point > policy['end']:
        return 'expired_source'
    if policy['status'] == 'retired' and not policy['end']:
        return 'superseded_source'
    if require_known and not policy['start']:
        return 'unproven_historical_applicability'
    return None


def _read_policy(connection, doc):
    cached = source_cache.cached_sections(connection, doc)
    if cached is not None:
        return _policy_from_sections(cached)
    row = connection.execute('SELECT filename,content FROM documents WHERE id=?', (doc,)).fetchone()
    if row is None:
        return None
    try:
        return source_policy(row['filename'], row['content'])
    except (ValueError, OSError, UnicodeError):
        return dict(family=None, start=None, end=None, status='invalid', declarations=[])


def visible_policies(connection, scope):
    import access
    import citations
    kb_id, role = scope
    permitted, params = access.predicate(role)
    rows = connection.execute(f"""
        SELECT d.id,d.filename,d.content_digest,{citations.PUBLICATION_FIELDS}
        FROM documents d {citations.PUBLICATION_JOINS}
        WHERE d.kb_id=? AND d.status='ready' AND d.source_indexed=1 AND {permitted}
    """, (kb_id, *params)).fetchall()
    policies = {}
    for row in rows:
        if citations.publication_reason(row):
            continue
        key = (row['filename'], row['content_digest'])
        with _CATALOG_LOCK:
            cached = _CATALOG_CACHE.get(key)
            if cached is not None:
                _CATALOG_CACHE.move_to_end(key)
        if cached is not None:
            policies[row['id']] = cached
            continue
        raw = connection.execute('SELECT content FROM documents WHERE id=?', (row['id'],)).fetchone()['content']
        try:
            policy = source_policy(row['filename'], raw)
        except (ValueError, OSError, UnicodeError):
            policy = dict(family=None, start=None, end=None, status='invalid', declarations=[])
        policies[row['id']] = policy
        if row['content_digest'] and hashlib.sha256(raw).hexdigest() == row['content_digest']:
            with _CATALOG_LOCK:
                _CATALOG_CACHE[key] = policy
                if len(_CATALOG_CACHE) > 2048:
                    _CATALOG_CACHE.popitem(last=False)
    return policies


@request_timing.measure('temporal_publication_ms')
def publication_proof(connection, document_id, point, require_known=False, *, scope=None):
    """Caller has already checked SQL authorization; reread declaration at publication."""
    policy = _read_policy(connection, document_id)
    if policy is None:
        return dict(blocked=True, reason='source_missing', document_id=document_id, as_of=point)
    reason = _reason(policy, point, require_known)
    if not reason and scope and policy['family'] and policy['start']:
        visible = visible_policies(connection, scope)
        if document_id not in visible:
            reason = 'source_missing'
        elif any(other['family'] == policy['family'] and not _reason(other, point, True)
                 and other['start'] > policy['start'] for other in visible.values()):
            reason = 'superseded_source'
    return dict(blocked=bool(reason), reason=reason, source_quote='\n'.join(policy['declarations']),
                as_of=point, document_id=document_id, **policy)


def edition_boundaries(connection, scope, relevant_ids):
    """Adjacent, unambiguous editions that are visible to this requester on both test dates."""
    policies = visible_policies(connection, scope)
    pairs = []
    for doc_id, policy in policies.items():
        if (not policy["family"] or not policy["start"] or policy["status"] != "dated"
                or not any(policies.get(ref, {}).get("family") == policy["family"] for ref in relevant_ids)):
            continue
        start = date.fromisoformat(policy["start"])
        if start == date.min:
            continue
        before = (start - timedelta(days=1)).isoformat()
        def current_at(point):
            eligible = [(p["start"], key) for key, p in policies.items()
                        if p["family"] == policy["family"] and not _reason(p, point, True)]
            latest = max((s for s, _ in eligible), default=None)
            return [key for s, key in eligible if s == latest]
        previous = current_at(before)
        if len(previous) == 1 and current_at(policy["start"]) == [doc_id]:
            pairs.append((policy, before, previous[0], doc_id))
    return sorted(pairs, key=lambda pair: (pair[0]["start"], pair[3]))


def _families_named(question, policies):
    names = {p['family'] for p in policies if p['family']}
    return {name for name in names if name in question or
            (len(stem := re.sub(r'(?:管理)?(?:制度|办法|规则|规定)$', '', name)) >= 2 and stem in question)}


@request_timing.measure('temporal_filter_ms')
def filter_candidates(connection, candidates, anchor, reference_date, *, scope=None):
    """Apply intervals after SQL authorization and before ranking/model selection."""
    if not candidates:
        return {}
    if scope:
        policies = visible_policies(connection, scope)
    else:
        docs = {item['document_id'] for item in candidates.values()}
        policies = {doc: policy for doc in docs if (policy := _read_policy(connection, doc))}
    point = anchor['point']
    past = anchor['kind'] == 'explicit_historical' or (anchor['kind'] == 'relative' and point < reference_date)
    named = _families_named(anchor['question'], policies.values()) if past else set()
    if past and not named:
        # Only a source whose identity can be tied to the named topic proves
        # a historical rule. A dated but unrelated policy cannot stand in.
        return {}
    if point is None:
        current = {p['family']: p for p in sorted(policies.values(), key=lambda x: x['start'] or '')
                   if p['family'] and (not named or p['family'] in named) and not _reason(p, reference_date, True)}
        if len(current) != 1:
            return {}
        family, policy = next(iter(current.items()))
        named = {family}
        point = (date.fromisoformat(policy['start']) - timedelta(days=1)).isoformat()
    latest = {}
    for policy in policies.values():
        if policy['family'] and not _reason(policy, point, True):
            name = policy['family']
            latest[name] = max(policy['start'], latest.get(name, ''))
    proven, unknown = {}, {}
    for number, candidate in candidates.items():
        policy = policies.get(candidate['document_id'])
        if not policy or _reason(policy, point, past):
            continue
        if named and policy['family'] not in named:
            continue
        if policy['start'] and policy['start'] < latest.get(policy['family'], ''):
            continue
        item = dict(candidate, _temporal_point=point, _temporal_require_known=past)
        if '_subject_context' in item:
            item['_subject_context'] = dict(item['_subject_context'], temporal_blocked=False)
        (proven if policy['start'] else unknown)[number] = item
    return {**proven, **unknown}
