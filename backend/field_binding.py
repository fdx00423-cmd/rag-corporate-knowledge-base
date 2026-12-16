"""Prefer source-declared fields within the already authorized candidate pool."""
import re

import request_timing
import sources
import source_cache
import subject_binding


HEADING = re.compile(r'^\s*(#{1,6})\s+(.+?)\s*$', re.M)
LABEL = re.compile(r'^\s*([^\n：:。！？；]{2,32})[：:]')
ADDRESS = re.compile(r'([A-Z]+)(\d+)$', re.I)
DOCUMENT_TITLE = re.compile(r'《[^《》\n]+》')
VALUE_END = re.compile(r'[。！？；!?;]+')


def shape(value):
    import confidence
    measured = {unit for _,unit in confidence.measures(value)}
    if measured:
        return sorted(measured)
    if confidence.DURATION_VALUE.search(value) or confidence.relative_timing(value):
        return ['duration']
    if confidence.QUANTITY.search(value):
        return ['quantity']
    return ['text']


def _catalog(sections):
    title, headers, values, heading_values = '', {}, {}, {}
    active = None
    for section in sections:
        sheet = section.locator.get('sheet_name')
        if sheet and section.cells:
            columns = headers.setdefault(sheet,{})
            for address,text,_,_ in section.cells:
                cell = ADDRESS.fullmatch(address)
                if not cell:
                    continue
                column,row = cell.groups()
                if row=='1':
                    columns[column] = text
                elif column in columns:
                    values.setdefault(columns[column],[]).append(text)
            continue
        for line in section.text.splitlines():
            if match := HEADING.fullmatch(line):
                level,label = match.groups()
                if level=='#' and not title:
                    title = label
                active = label if level=='##' else None
                if active:
                    heading_values.setdefault(active,[])
            elif active and line.strip():
                heading_values[active].append(line.strip())
                if match := LABEL.match(line):
                    if value := line[match.end():].strip():
                        values.setdefault(match[1].strip(),[]).append(value)
            if line.strip().startswith('|'):
                cells = [c.strip() for c in line.strip().strip('|').split('|')]
                if len(cells)>=2 and cells[0] and all(c and not re.fullmatch(r'[: -]+',c) for c in cells):
                    values.setdefault(cells[0],[]).extend(cells[1:])
    # A flat card of short, single-value sibling headings provides field
    # declarations. Narrative sections and numbered procedural chapters do not.
    simple = {}
    for label,lines in heading_values.items():
        if (len(lines)==1 and len(label)<=24 and not subject_binding.ORDINAL.match(label)
                and not LABEL.match(lines[0]) and len(VALUE_END.findall(lines[0]))<=1):
            simple[label] = lines[0]
    closed = len(simple)>=2 and len(simple)==len(heading_values)
    if closed:
        for label,value in simple.items():
            values.setdefault(label,[]).append(value)
    shapes = {label:sorted({unit for value in anchors for unit in shape(value)}) for label,anchors in values.items()}
    return dict(title=title,labels=sorted(shapes),headers=headers,shapes=shapes,closed=closed)


@request_timing.measure('field_binding_ms')
def attach_context(connection, candidates):
    context = {}
    for item in candidates.values():
        identity = item['document_id']
        if identity in context:
            continue
        try:
            sections = source_cache.document_sections(connection, identity)
        except (ValueError, OSError, sources.DocumentContentError):
            sections = []
        context[identity] = _catalog(sections)
    return {n:{**item,'_field_source':context[item['document_id']]} for n,item in candidates.items()}


def terms(text, *, question=False):
    import confidence
    return confidence.terms(text,question=question) - confidence.GENERIC_TERMS


def identify(item, quote):
    """Use the exact local row or subsection. Ambiguous text remains unknown."""
    excerpt = item.get('excerpt','')
    if not quote or excerpt.count(quote) != 1:
        return ''
    local, heading, located = subject_binding._unit(item,quote)
    if not located:
        return ''
    context = item.get('_subject_context',{})
    cells = context.get('cells',[])
    headers = item.get('_field_source',{}).get('headers',{}).get(item.get('locator',{}).get('sheet_name'),{})
    if cells:
        cell = next(c for c in cells if c['text']==quote)
        address = ADDRESS.fullmatch(cell['address'])
        return headers.get(address[1],heading) if address else ''
    if '|' in local:
        return heading
    # Whole chunks can span multiple declarations. Their last heading is not
    # evidence that every sentence belongs to that field.
    titles = {text for _,text in HEADING.findall(quote)}
    if len(titles)>1:
        return ''
    inline = LABEL.match(local)
    return inline[1].strip() if inline else heading


def fits_shape(slot, quote):
    import confidence
    if not confidence.QUANTITATIVE.search(slot):
        return True
    if confidence.DURATION.search(slot) or confidence.UNIT.search(slot):
        return bool(confidence.measures(quote) or confidence.DURATION_VALUE.search(quote)
                    or confidence.relative_timing(quote))
    return bool(confidence.QUANTITY.search(quote) or confidence.relative_timing(quote))


def proposed_fields(candidates, question):
    import confidence
    profiles = {item['document_id']:item.get('_field_source',{}) for item in candidates.values()}
    catalog = {name for profile in profiles.values() for name in profile.get('labels',[])}
    titles = {identity:terms(profile.get('title','')) for identity,profile in profiles.items()}
    sought = terms(question,question=True)
    identities = [identity for identity,tokens in titles.items() if len(tokens & sought)>=2]
    scoped = identities[0] if len(identities)==1 else None
    fields = []
    clauses = [item.strip() for item in subject_binding.CLAUSES.split(question) if item.strip()]
    slots = clauses if len(clauses)>1 else confidence.requested_slots(question)
    for slot in slots:
        tokens = terms(slot,question=True)
        labels = profiles[scoped].get('labels',[]) if scoped else catalog
        exact = [label for label in catalog if confidence.normalize(label) in confidence.normalize(slot)]
        if exact:
            name = max(exact,key=lambda text:(len(text),text))
        else:
            scores = [(len(tokens & terms(label)),label) for label in labels]
            scores = sorted((score,label) for score,label in scores if score)
            name = scores[-1][1] if scores and (len(scores)==1 or scores[-1][0]>scores[-2][0]) else ''
        if name:
            fields.append(dict(question=slot,name=name,scope=scoped,
                               missing=bool(scoped and profiles[scoped].get('closed') and name in exact
                                            and name not in profiles[scoped].get('labels',[]))))
    return fields


def bind(field, item, quote):
    actual = identify(item,quote)
    declared = item.get('_field_source',{}).get('labels',[])
    if actual not in declared:
        actual = ''
    state = 'unknown'
    if actual and (not field['scope'] or item['document_id']==field['scope']):
        if actual==field['name']:
            if fits_shape(field['question'],quote):
                state = 'bound'
        elif field['name'] in declared:
            state = 'unbound'
    return dict(asked_field=field['name'],actual_field=actual,state=state,
                basis='source_field' if actual else 'no_local_declaration')


def _numeric_pointer_preference(question, candidates):
    """A reference to another section can't supply a requested quantity."""
    import confidence
    if not confidence.QUANTITATIVE.search(question) or len(confidence.requested_slots(question))!=1:
        return set(),set()
    tokens = terms(question,question=True)
    matches, pointers = set(), set()
    for number,item in candidates.items():
        for span,choice in item['choices'].items():
            quote = choice['text']
            direct = len(terms(quote) & tokens)
            if direct>=2 and fits_shape(question,quote):
                matches.add((number,span))
            elif not fits_shape(question,quote) and (sources.REFERENCE.search(quote) or DOCUMENT_TITLE.search(quote)):
                pointers.add((number,span))
    return matches,pointers


def _restore(candidates, alternatives, fields, question):
    """Restore verified field matches omitted by generic candidate narrowing."""
    result = dict(candidates)
    active_fields = {field['name'] for field in fields for item in candidates.values()
                     for choice in item['choices'].values() if bind(field,item,choice['text'])['state']=='bound'}
    direct, _ = _numeric_pointer_preference(question,alternatives)
    _, pointers = _numeric_pointer_preference(question,candidates)
    current_direct, _ = _numeric_pointer_preference(question,candidates)
    keys = {}
    for number,item in alternatives.items():
        for span,choice in item['choices'].items():
            key = (number,span)
            text = choice['text']
            for field in fields:
                if field['name'] not in active_fields and bind(field,item,text)['state']=='bound':
                    keys.setdefault(field['name'],[]).append(key)
            if key in direct and pointers and not current_direct:
                keys.setdefault(None,[]).append(key)
    numeric = []
    for field, options in keys.items():
        # Rank a direct value by question overlap, then prefer the narrower
        # literal span at the same overlap. Retrieval order breaks exact ties.
        def score(key):
            item = alternatives[key[0]]
            quote = item['choices'][key[1]]['text']
            return (len(terms(question,question=True) & terms(quote)), -len(quote))
        n,s = max(options,key=score)
        item = alternatives[n]
        number = next((k for k,value in result.items() if value['chunk_id']==item['chunk_id']),None)
        if number is None:
            number = max(result,default=0)+1
            result[number] = {**item,'number':number,'choices':{}}
        result[number] = {**result[number],'choices':{**result[number]['choices'],s:item['choices'][s]}}
        if field is None:
            numeric.append((number,s))
    return result,numeric


@request_timing.measure('field_binding_ms')
def prefer(candidates, question, *, alternatives=None):
    pool = alternatives or candidates
    if not any('_field_source' in item for item in pool.values()):
        return candidates
    fields = proposed_fields(pool,question)
    if alternatives:
        candidates,numeric = _restore(candidates,alternatives,fields,question)
    else:
        numeric = []
    direct,pointers = _numeric_pointer_preference(question,candidates)
    states = {(number,span):[bind(f,item,choice['text']) for f in fields]
              for number,item in candidates.items() for span,choice in item['choices'].items()}
    positives = {field['asked_field'] for checks in states.values() for field in checks if field['state']=='bound'}
    requested = {f['name'] for f in fields}
    missing = requested if fields and all(f['missing'] for f in fields) else set()
    if not positives and not missing and not (direct and pointers):
        return candidates

    result = {}
    for number,item in candidates.items():
        shapes = item.get('_field_source',{}).get('shapes',{})
        def has_peer(field):
            return any(label!=field and set(shape)&set(shapes.get(field,[])) for label,shape in shapes.items())
        comparable = any(has_peer(check['asked_field']) for span in item['choices']
                         for check in states[number,span] if check['state']=='bound')
        result[number] = {**item,
                          '_field_checks':{n:states[number,n] for n in item['choices']},
                          '_field_requested':fields,'_field_positive':sorted(positives),
                          '_field_missing':sorted(missing),
                          '_field_comparable':comparable,
                          '_field_preferred_numeric':[span for key,span in numeric if key==number]}
    return result


def preferred_spans(candidates):
    return [{"citation":number,"span":span} for number,item in candidates.items()
            for span in item.get('choices',{}) if span in item.get('_field_preferred_numeric',[]) or any(
                check['state']=='bound' for check in item.get('_field_checks',{}).get(str(span),
                                             item.get('_field_checks',{}).get(span,[])))]


def needs_context(candidates, preferred):
    import confidence
    if len(preferred)!=1:
        return False
    choice = preferred[0]
    item = candidates[choice['citation']]
    if not item.get('_field_comparable') or len(item.get('_field_requested',[]))!=1:
        return False
    quote = item['choices'][choice['span']]['text']
    heading = HEADING.match(quote)
    return bool(heading and confidence.REFERENT.match(quote[heading.end():].lstrip()))


@request_timing.measure('field_binding_ms')
def competing_spans(candidates):
    documents = {item['document_id'] for item in candidates.values() if item.get('_field_comparable')}
    return [{"citation":number,"span":span,"field":checks[0]['actual_field']}
            for number,item in candidates.items() if item['document_id'] in documents
            for span in item['choices']
            if (checks := item.get('_field_checks',{}).get(str(span),item.get('_field_checks',{}).get(span,[])))
            and all(check['state']=='unbound' for check in checks)]


def rank_candidates(candidates, preferred, competing):
    if not preferred:
        return candidates
    higher = {(index['citation'],index['span']) for index in preferred}
    lower = {(index['citation'],index['span']) for index in competing}
    def span_rank(number, span):
        if (number,span) in lower:
            return 2
        if (number,span) in higher:
            item = candidates[number]
            if item.get('_field_comparable') or span in item.get('_field_preferred_numeric',[]):
                return 0
        return 1
    ordered = sorted(candidates.items(),key=lambda pair:min(
        (span_rank(pair[0],span) for span in pair[1]['choices']),default=1))
    return {number:{**item,'choices':dict(sorted(item['choices'].items(),key=lambda pair:span_rank(number,pair[0])))}
            for number,item in ordered}


def retry_unranked(candidates, raw):
    if not any(item.get('_field_comparable') for item in candidates.values()):
        return False
    if any(item.get('_field_missing') for item in candidates.values()):
        return False
    try:
        return not sources.parse_answer(raw).segments
    except ValueError:
        return False


@request_timing.measure('field_binding_ms')
def assess(candidates, reports):
    published = []
    for report in reports:
        for item in candidates.values():
            if item['chunk_id'] not in report['chunk_ids']:
                continue
            for field in item.get('_field_requested',[]):
                published.append(dict(document_id=item['document_id'],chunk_id=item['chunk_id'],
                                      quote=report['quote'],**bind(field,item,report['quote'])))
    positives = {f for item in candidates.values() for f in item.get('_field_positive',[])}
    missing = {f for item in candidates.values() for f in item.get('_field_missing',[])}
    mismatch = bool(positives and published and all(
        r['state']=='unbound' and r['actual_field'] and r['asked_field'] in positives for r in published))
    return dict(mismatch=mismatch,missing_fields=sorted(missing),selected_fields=published,
                matching_candidates=sorted(positives))
