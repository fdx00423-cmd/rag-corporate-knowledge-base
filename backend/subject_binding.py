"""Conservative subject/field binding over already authorized evidence.

This is a lexical, structural aid, not entity recognition: uncertain ownership
stays unknown. It neither retrieves documents nor invents missing answer facts.
"""
import re

import rag_features
import request_timing
import sources
import source_cache
import temporal_evidence

VERSION = 'subject-binding-v1'
CLAUSES = re.compile(r'[，,；;？?\n]+|以及|并且')
ASK = re.compile(r'需要|应该|应当|应|需|须|要|谁|能否|是否|如何|怎么|怎样|多久|多少|何时|重点|包含|包括|哪些|什么|'
                 r'\b(?:what|how|which|must|should|can)\b', re.I)
POINTER = re.compile(r'^(?:该|本|上述|其|这个|那个|它)(?:项|份|个|节|章节|制度|要求|流程)?')
LEAD = re.compile(r'^(?:请问|现在|目前|现行|办理|关于|对于|按照|遇到|发现|出现|发生|按|在|的|中)+')
HEADING = re.compile(r'^\s*#{1,6}\s+(.+)$', re.M)
ORDINAL = re.compile(r'^第[\d零一二三四五六七八九十百]+[章节条项]\s*')
MODAL = re.compile(r'的|应当|应该|必须|不得|不能|可以|须|应|需|要|提前|\b(?:must|shall|should)\b', re.I)


def enabled():
    return rag_features.boolean('KB_SUBJECT_BINDING_ENABLED', True)


def _terms(text, question=True):
    # Local import avoids a confidence/settings import cycle.
    import confidence
    return confidence.terms(text, question=question) - confidence.GENERIC_TERMS


def _clean(text):
    import confidence
    return LEAD.sub('', confidence.normalize(text).strip(' ：:。？?'))


def requests(question):
    """Split short topics with the existing normalizer, carrying explicit context.

    A leading 'X中的Y，字段是多少' carries Y into the next field, rather than
    mistaking the field for another subject. Unresolved pointers stay empty;
    callers supply question_memory.current_request for inherited questions.
    """
    import confidence
    topics = confidence.short_topic_parts(question) or [question]
    result, carried = [], ''
    for topic in topics:
        for clause in CLAUSES.split(confidence.normalize(topic)):
            clause = clause.strip()
            if not clause:
                continue
            explicit = re.split(r'中的|中关于|关于', clause)[-1]
            if explicit != clause:
                carried = _clean(ASK.split(explicit, maxsplit=1)[0])
                if not ASK.search(explicit):
                    continue
            match = ASK.search(clause)
            if not match:
                continue
            prefix, rest = _clean(clause[:match.start()]), clause[match.start():]
            subject = carried or prefix
            # Time circumstances are not entities. Keep actual noun characters
            # (including the 请 in 请假) rather than applying question fillers
            # to an already extracted subject.
            timed = re.fullmatch(r'(.+?)在.+(?:之前|之后|前|后|时|期间)', subject)
            if timed:
                subject = timed[1]
            remaining = confidence.FILLER.sub('', subject)
            remaining = re.sub(r'之前|之后|以前|以后|期间|前|后|时', '', remaining)
            if not _terms(remaining,question=False):
                subject = ''
            subject = re.sub(r'(?:之前|之后|前|后|时|期间)$','',subject)
            if POINTER.match(subject):
                subject = ''
            # Long, grammatically unresolved descriptions are not safe anchors.
            if not _terms(subject,question=False) or len(subject) > 28:
                subject = ''
            field = _terms(re.sub(r'(?:什么|哪些|哪种)(?:内容|信息|事项|事情)?','',rest))
            # "X填哪些内容" names a topic, not a separate field label. Use
            # that topic only when no named field remains; never substitute it
            # for an explicit field such as a retention period or a voucher.
            if not field and subject:
                field = _terms(subject,question=False)
            if carried:
                field |= _terms(prefix)
            result.append(dict(question=clause, subject=subject,
                               subject_terms=sorted(_terms(subject,question=False)), field_terms=sorted(field)))
    return result


def attach_context(connection, candidates):
    """Attach only structural context from the candidates' checked SQL sources.

    Reading source headings does not extend retrieval or the selectable spans.
    All candidates have already passed SQL authorization and usable() checks.
    """
    if not enabled():
        return candidates
    with request_timing.measure('subject_binding_context_ms'):
        documents = {}
        result = {}
        for number, item in candidates.items():
            doc = item['document_id']
            if doc not in documents:
                try:
                    documents[doc] = source_cache.document_sections(connection, doc)
                except (ValueError, sources.DocumentContentError):
                    documents[doc] = []
            locator = item.get('locator', {})
            key = {k: v for k, v in locator.items() if k not in {'start', 'end', 'section_range'}}
            if 'section_range' in locator:
                key['cell_range'] = locator['section_range']
            heading = ''
            context = {}
            for section in documents[doc]:
                start = locator.get('start', 0)
                prefix = section.text[:start] if section.locator == key else section.text
                titles = HEADING.findall(prefix)
                if titles:
                    heading = titles[-1]
                if section.locator == key:
                    context = dict(heading=heading, before=prefix,
                                   cells=[dict(address=c[0], text=c[1], start=c[2], end=c[3]) for c in section.cells])
                    break
            # Reuse the already qualified validity rule: expired same-subject
            # evidence must not outrank a current answer and then cause a veto.
            import confidence
            policy = confidence.Settings.from_env().temporal_policy
            if policy:
                context['temporal_blocked'] = temporal_evidence.for_document(connection, doc, policy)['blocked']
            result[number] = {**item, '_subject_context': context}
        return result


def _unit(item, quote):
    """Return same paragraph/row ownership, never an entire table's heading."""
    context = item.get('_subject_context', {})
    cells = context.get('cells', [])
    if cells:
        # XLSX sections normally contain one row; still verify the exact row
        # for any multi-row caller. Ambiguous repeated cell text stays unknown.
        hits = [cell for cell in cells if cell['text'] == quote]
        if len(hits) != 1:
            return '', '', False
        row = re.search(r'\d+$', hits[0]['address']).group()
        values = [c['text'] for c in cells if re.search(r'\d+$', c['address']).group() == row]
        return ' '.join(values), values[0], True
    excerpt = item.get('excerpt', '')
    position = excerpt.find(quote)
    if position < 0:
        return '', '', False
    # Markdown tables also bind by row. Multi-row quotes have no single owner.
    line_start = excerpt.rfind('\n', 0, position) + 1
    line_end = excerpt.find('\n', position + len(quote))
    row = excerpt[line_start:line_end if line_end >= 0 else len(excerpt)]
    if '|' in row:
        if '\n' in quote:
            return '', '', False
        cells = [cell.strip() for cell in row.strip().strip('|').split('|')]
        if len(cells) >= 2 and cells[0] and not re.fullmatch(r'[:\- ]+', cells[0]):
            return row, cells[0], True
    before = excerpt[:position]
    titles = HEADING.findall(before + quote)
    heading = titles[-1] if titles else context.get('heading', '')
    # Only the local paragraph may bind a pointer. A previous paragraph is not
    # silently treated as an antecedent; its owning chapter heading is allowed.
    paragraphs = re.split(r'\n\s*\n', excerpt)
    paragraph = next((p for p in paragraphs if quote in p), quote)
    return paragraph, heading, True


def bind(request, item, quote):
    import confidence
    subject = request['subject']
    paragraph, heading, located = _unit(item, quote)
    base = dict(subject=subject, field_terms=request['field_terms'], actual_subject='', basis='', state='unknown')
    if not subject or not located:
        return base
    field = set(request['field_terms'])
    # A pointer inherits its field as well as its owner from the same checked
    # paragraph. Requiring the field word in the pointer span would miss
    # cross-owner "the above requirement" citations.
    body_terms = _terms(paragraph if POINTER.match(quote.strip()) else quote)
    # Reuse the existing lexical coverage floor. A lone generic word in a
    # long field request is insufficient to assert a competing same-field owner.
    same_field = bool(field) and len(field & body_terms)/len(field) >= .25
    base['same_field'] = same_field
    if not same_field:
        return base
    wanted = set(request['subject_terms'])
    title = ORDINAL.sub('', heading).split('·')[0].strip()
    local = re.sub(r'^\s*#{1,6}[^\n]*\n?', '', quote).strip()
    # A possessive/modality or a structural title establishes ownership.
    prefix = MODAL.split(local, maxsplit=1)[0].strip()
    explicit = prefix if MODAL.search(local) and re.fullmatch(r'[\w\u3400-\u9fff ._-]{2,28}',prefix) else ''
    antecedent_strong = False
    if not (_terms(explicit) - field):
        explicit = ''
    # Only an actual pointer may inherit a preceding sentence's owner. A
    # standalone sentence naming its actor must not inherit the first clause
    # of a previous multi-clause approval description as an invented owner.
    if POINTER.match(local):
        earlier = paragraph[:paragraph.find(quote)]
        antecedents = []
        for sentence in re.split(r'[。；;\n]', earlier):
            owner = MODAL.split(sentence, maxsplit=1)[0].strip()
            if (MODAL.search(sentence) and re.fullmatch(r'[\w\u3400-\u9fff ._-]{2,28}',owner) and not POINTER.match(owner)
                    and _terms(owner) - field):
                antecedents.append((owner, MODAL.search(sentence).group()=='的'))
        if antecedents:
            explicit, antecedent_strong = antecedents[-1]
    owners = [owner for owner in (explicit, title) if owner and not POINTER.match(owner)]
    # An explicit different subject in this sentence outranks a surrounding
    # chapter's subject. Another sentence mentioning the requested subject
    # cannot launder a cross-subject quote in the same paragraph.
    possessive = antecedent_strong or MODAL.search(local) and MODAL.search(local).group() == '的'
    if explicit and not POINTER.match(explicit) and _terms(explicit):
        owner_terms = _terms(explicit,question=False)
        ratio = len(wanted & owner_terms) / len(wanted) if wanted else 0
        if confidence.normalize(subject) in confidence.normalize(explicit) or ratio >= .6:
            return dict(base, state='bound', actual_subject=subject, basis='explicit_sentence_owner')
        if possessive and not wanted & owner_terms:
            return dict(base, state='unbound', actual_subject=explicit, basis='explicit_other_owner')
    support = confidence.normalize(' '.join((paragraph, heading)))
    subject_ratio = len(wanted & _terms(support,question=False)) / len(wanted) if wanted else 0
    if confidence.normalize(subject) in support or subject_ratio >= .6:
        return dict(base, state='bound', actual_subject=subject, basis='paragraph_or_heading')
    if (explicit and not POINTER.match(explicit) and len(explicit)<=12 and title
            and _terms(explicit,question=False)-field and not wanted & _terms(explicit,question=False)
            and not wanted & _terms(title,question=False)):
        return dict(base,state='unbound',actual_subject=explicit,basis='sentence_and_heading_other_owner')
    # Do not infer a different subject from missing words alone. Require an
    # explicit owner and a field shared with the question, independently of values.
    # A modal's left-hand text can be an applicability condition, not an owner
    # (e.g. an over-limit condition under the requested chapter). Keep that
    # uncertain case unknown; only a distinct structural owner may reject it.
    other = next((owner for owner in [title] if owner and _terms(owner) - field
                  and not wanted & _terms(support,question=False)), '')
    if other:
        return dict(base, state='unbound', actual_subject=other, basis='explicit_other_owner')
    return base


def annotate(candidates, question):
    if not enabled():
        return candidates
    with request_timing.measure('subject_binding_selection_ms'):
        asked = requests(question)
        if not any(r['subject'] for r in asked):
            return candidates
        result = {}
        for number, item in candidates.items():
            choices = {span: [dict(slot=index, **bind(request, item, choice['text']))
                              for index, request in enumerate(asked)]
                       for span, choice in item.get('choices', {}).items()}
            result[number] = {**item, '_subject_bindings': choices, '_subject_requests': asked}
        competition = any(item.get('_subject_context',{}).get('temporal_blocked') or
                          any(b['state']=='unbound' for checks in item['_subject_bindings'].values() for b in checks)
                          for item in result.values())
        if not competition:
            # An ordinary question without a confirmed competing owner keeps
            # the original evidence order and model input exactly.
            return result
        # Stable preference, no candidate/span removed and no score changed.
        def priority(pair):
            item = pair[1]
            scores = [len(set(b['field_terms']) & _terms(item['choices'][span]['text'])) / max(1,len(b['field_terms']))
                      for span,checks in item['_subject_bindings'].items() for b in checks if b['state']=='bound']
            return (bool(item.get('_subject_context',{}).get('temporal_blocked')), not bool(scores), -max(scores,default=0))
        ordered = sorted(result.items(), key=priority)
        return dict(ordered)


def primary_choices(candidates):
    """Keep known other-subject choices as inactive backups, never as substitutes.

    Unknown remains selectable. The original backup texts/IDs remain in the
    candidate snapshot for diagnostics; no retrieval or permission scope changes.
    This removes a known wrong alternative from the first generation pass,
    rather than relying on a model to obey verbose per-span warnings.
    """
    if not enabled():
        return candidates
    if not any(r['subject'] for item in candidates.values() for r in item.get('_subject_requests',[])):
        return candidates
    result, deferred = {}, {}
    intervened = False
    for number,item in candidates.items():
        primary,backup = {},dict(item.get('_subject_backup_choices',{}))
        for span,choice in item.get('choices',{}).items():
            checks = item.get('_subject_bindings',{}).get(span,[])
            known_wrong = any(b['state']=='unbound' for b in checks) and not any(b['state']=='bound' for b in checks)
            expired = item.get('_subject_context',{}).get('temporal_blocked')
            if known_wrong or expired:
                backup[span] = choice
                intervened = True
            else:
                primary[span] = choice
        # Backups remain available to the publication mismatch diagnostic even
        # when this document contributes no primary model choices.
        target = result if primary else deferred
        target[number] = {**item,'choices':primary,'_subject_backup_choices':backup}
    if result and deferred:
        first = next(iter(result))
        result[first]['_subject_deferred_candidates'] = deferred
    for item in result.values():
        item['_subject_intervened'] = intervened
    if not result:
        # No positive binding can justify a subject veto. A lexical-only guess
        # must not delete the entire context (ordinary phase headings are a
        # common source of uncertainty). Existing citation/temporal gates still run.
        return {number:{**item,'_subject_intervened':False} for number,item in candidates.items()}
    return result


def preferred_spans(candidates, question):
    """A small preference list, without excluding any unknown choice.

    Reuse the existing coverage/detail checks to prefer complete answers to a
    single field. Quantities qualify the field, never the identity of its owner.
    Compound requests retain the usual evidence and coverage policy.
    """
    if not enabled():
        return []
    if not any(item.get('_subject_intervened') for item in candidates.values()):
        return []
    import confidence
    asked = requests(question)
    if len(asked)!=1 or len(confidence.requested_slots(question))!=1 or not asked[0]['subject']:
        return []
    request = asked[0]
    result = []
    quantitative = confidence.QUANTITATIVE.search(request['question'])
    duration = confidence.DURATION.search(request['question'])
    units = {confidence.normalized_unit(unit) for unit in confidence.UNIT.findall(request['question'])}
    for number,item in candidates.items():
        for span,choice in item.get('choices',{}).items():
            checks = item.get('_subject_bindings',{}).get(span,[])
            if not any(b['state']=='bound' for b in checks):
                continue
            text = choice['text']
            if not confidence.coverage_match(request['question'],dict(quote=text),
                                             {'retrieval':0,**item},1):
                continue
            if quantitative:
                pattern=confidence.DURATION_VALUE if duration else confidence.QUANTITY
                if not (pattern.search(text) or duration and confidence.relative_timing(text)):
                    continue
                if units and not units & {unit for _,unit in confidence.measures(text)}:
                    continue
            # A paragraph-level fallback is sufficient for conservative
            # confidence, but not for calling a sentence a preferred direct
            # answer. Rank preferences by the existing question-term overlap
            # in the actual span, so a generic same-actor payment sentence
            # cannot displace a span that states the requested payment time.
            lexical=confidence.overlap(confidence.terms(question,question=True),text)
            result.append((lexical,len(text),dict(citations=[number],span=span)))
    if not result:
        return []
    best=max(score for score,_,_ in result)
    shortest=min(size for score,size,_ in result if score==best)
    return [entry for score,size,entry in result if score==best and size==shortest]


def check(question, candidates, reports):
    """Only veto all-unbound same-field selections when a bound choice exists."""
    asked = requests(question)
    lookup = {item['chunk_id']: item for item in candidates.values()}
    decisions = []
    for index, request in enumerate(asked):
        bound = [dict(chunk_id=item['chunk_id'], span=span)
                 for item in candidates.values() for span, choice in item.get('choices', {}).items()
                 if bind(request, item, choice['text'])['state'] == 'bound']
        selected = [dict(chunk_id=identity, quote=report['quote'], **bind(request, lookup[identity], report['quote']))
                    for report in reports if report['valid'] for identity in report['chunk_ids'] if identity in lookup]
        same_field = [entry for entry in selected if entry.get('same_field')]
        decisions.append(dict(slot=index, request=request, bound_candidates=bound, selected=selected,
                              mismatch=bool(bound and same_field and all(x['state'] == 'unbound' for x in same_field))))
    return dict(version=VERSION, checks=decisions, mismatch=any(c['mismatch'] for c in decisions))
