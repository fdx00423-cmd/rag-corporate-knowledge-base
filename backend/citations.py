import hashlib
import json
import logging
import os
import re
import unicodedata
from contextlib import closing
from datetime import datetime, timezone

import rag
import sources
import closure_knowledge
import source_cache
import freshness
import gap_append
import access
import ontology
import ontology_retrieval
import retrieval_dedup
import workflow_evidence
import temporal_evidence
import temporal_applicability
import subject_binding

log = logging.getLogger(__name__)

CHUNK_SELECT = """
    SELECT c.*, d.kb_id, d.filename, d.classification, d.department, d.source_url, d.status, d.source_indexed,
           d.version AS current_version
    FROM document_chunks c JOIN documents d ON d.id=c.document_id
"""

PUBLICATION_FIELDS = """
    d.index_generation,d.published_index_attempt_no,t.operation_id AS tracked_operation_id,
    t.state AS task_state,t.published_attempt_no AS task_attempt_no,a.state AS attempt_state
"""
PUBLICATION_JOINS = """
    LEFT JOIN document_index_tasks t ON t.operation_id=d.index_generation
        AND t.tenant_id='local' AND t.kb_id=d.kb_id AND t.document_id=d.id
    LEFT JOIN document_index_attempts a ON a.operation_id=t.operation_id
        AND a.attempt_no=d.published_index_attempt_no
"""
VALIDATION_SELECT = CHUNK_SELECT.replace(" AS current_version", " AS current_version," + PUBLICATION_FIELDS) + PUBLICATION_JOINS


def publication_reason(row):
    attempt = row["published_index_attempt_no"]
    if attempt is None:
        return None
    operation = row["index_generation"]
    if not isinstance(operation, str) or not operation.strip() or ":" in operation:
        return "index_operation_invalid"
    if row["tracked_operation_id"] is None:
        return "index_task_missing"
    if row["attempt_state"] in ("cleanup_pending", "cleaned"):
        return "index_attempt_cleanup"
    if (row["task_state"] != "published" or row["task_attempt_no"] != attempt
            or row["attempt_state"] != "published"):
        return "index_attempt_unpublished"
    return None


def vector_reference(row, document_id, chunk_id):
    attempt = row["published_index_attempt_no"]
    return rag.VectorReference(chunk_id, document_id, row["kb_id"], row["version"],
                               row["index_generation"] if attempt is not None else None, attempt)


def allowed(document, kb_id, role):
    return document["kb_id"] == kb_id and access.allowed(document, role)


def chunk(connection, chunk_id):
    return connection.execute(CHUNK_SELECT + " WHERE c.chunk_id=?", (chunk_id,)).fetchone()


def usable(row):
    return (row["status"] == "ready" and row["source_indexed"] and
            row["version"] == row["current_version"])


def record(connection, conversation_id, message_id, checks):
    connection.executemany("""
        INSERT INTO citation_checks(conversation_id,message_id,number,chunk_id,result,reason)
        VALUES(?,?,?,?,?,?)
    """, [(conversation_id, message_id, number, chunk_id, "rejected" if reason else "passed", reason)
          for number, chunk_id, reason in checks])


IDENTIFIER = re.compile(r"\b[A-Z]{2,}[A-Z0-9]*[-_][0-9][A-Z0-9_-]*\b", re.I | re.ASCII)


def identifier_hits(connection, kb_id, role, query, existing, cutoff):
    codes = sorted({code.lower() for code in IDENTIFIER.findall(query or "")})[:3]
    if not codes:
        return []
    permitted, params = access.predicate(role)
    hits = {}
    for code in codes:
        pattern = "%" + code.replace("_", "!_") + "%"
        rows = connection.execute(VALIDATION_SELECT + f"""
            WHERE d.kb_id=? AND d.status='ready' AND d.source_indexed=1 AND c.version=d.version AND {permitted}
              AND (LOWER(c.excerpt) LIKE ? ESCAPE '!' OR LOWER(d.filename) LIKE ? ESCAPE '!')
            ORDER BY d.filename,c.chunk_id LIMIT 30
        """, (kb_id, *params, pattern, pattern))
        for row in rows:
            if row["chunk_id"] in existing or publication_reason(row) is not None:
                continue
            if code not in {part.lower() for part in IDENTIFIER.findall(row["excerpt"] + " " + row["filename"])}:
                continue
            hits[row["chunk_id"]] = {"chunk_id": row["chunk_id"], "excerpt": row["excerpt"], "distance": cutoff,
                "metadata": {"document_id": row["document_id"], "kb_id": kb_id, "version": row["version"]},
                "retrieval_kind": "exact_identifier"}
            if len(hits) >= 5:
                return list(hits.values())
    return list(hits.values())


def ontology_hits(connection, kb_id, role, query, existing, cutoff):
    """Supplement vector misses only. The normal temporal, ranking and publication checks still run."""
    subject = ontology.retention_subject(query)
    if not subject:
        resolved = ontology_retrieval.for_query(connection, kb_id, role, query)
        return [h for h in resolved.hits(cutoff) if h["chunk_id"] not in existing] if resolved else []
    permitted, params = access.predicate(role)
    pattern = subject.replace("_", "!_") + "%归档%"
    rows = list(connection.execute(VALIDATION_SELECT + f"""
        WHERE d.kb_id=? AND d.status='ready' AND d.source_indexed=1 AND c.version=d.version
          AND {permitted} AND c.excerpt LIKE ? ESCAPE '!'
        ORDER BY d.id,c.chunk_id LIMIT 17
    """, (kb_id, *params, pattern)))
    # A truncated set cannot establish agreement. Do not rescue a partial or conflicting answer.
    if len(rows) > 16:
        return []
    answers, hits = set(), []
    for row in rows:
        if publication_reason(row) is not None or sources.digest(row["excerpt"]) != row["digest"]:
            continue
        claim = ontology.claim_proof(row, row["excerpt"])
        if not claim or claim["subject"] != subject:
            continue
        if not ontology.verified_location(connection, row["document_id"], row, whole_section=True):
            continue
        answers.add((claim["days"], claim["custodian"]))
        if row["chunk_id"] not in existing:
            hits.append({"chunk_id": row["chunk_id"], "excerpt": row["excerpt"], "distance": cutoff,
                         "metadata": {"document_id": row["document_id"], "kb_id": kb_id, "version": row["version"]},
                         "retrieval_kind": "ontology_retention"})
    return hits[:5] if len(answers) == 1 else []


def retrieve(connection, kb_id, role, vector, trace=None, limit=5, query=None):
    permitted, params = access.predicate(role)
    visible = {
        row["id"]: row for row in connection.execute(f"""
            SELECT d.id,d.kb_id,d.version,d.filename,{PUBLICATION_FIELDS}
            FROM documents d {PUBLICATION_JOINS}
            WHERE d.kb_id=? AND d.status='ready' AND d.source_indexed=1
              AND {permitted}
        """, (kb_id, *params)) if publication_reason(row) is None
    }
    scope = {doc_id: row["version"] for doc_id, row in visible.items()}
    resolved = ontology_retrieval.for_query(connection, kb_id, role, query)
    if trace is not None and resolved:
        trace["ontology"] = resolved.summary()
    chunk_ids = connection.execute(f"""
        SELECT c.document_id,c.chunk_id FROM document_chunks c JOIN documents d ON d.id=c.document_id
        WHERE d.kb_id=? AND d.status='ready' AND d.source_indexed=1 AND c.version=d.version
          AND {permitted}
        ORDER BY c.document_id
    """, (kb_id, *params))
    candidates, checks = {}, []
    # Large searches may stop before consuming every SQL reference.
    with closing(chunk_ids):
        references = (vector_reference(visible[doc_id], doc_id, chunk_id)
                      for doc_id, chunk_id in chunk_ids if doc_id in visible)
        if trace is None:
            hits = rag.search(vector, list(scope), limit=limit, references=references)
        else:
            captured = datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")
            trace.update(captured_at=captured, kb_id=kb_id, role=role, scope=scope,
                         department=getattr(role, "department", None),
                         recalled=[], retrieved=True, recall_limit=limit)
            hits = rag.search(vector, list(scope), limit=limit, include_filtered=True, references=references)
            if getattr(hits, 'partial', False):
                trace['partial'] = True
    cutoff = float(os.getenv("RAG_MAX_DISTANCE", "0.75"))
    existing = {hit["chunk_id"] for hit in hits if hit["distance"] <= cutoff}
    lexical = identifier_hits(connection, kb_id, role, query, existing, cutoff)
    known = existing | {hit["chunk_id"] for hit in lexical}
    if resolved:
        lexical.extend(hit for hit in resolved.hits(cutoff) if hit["chunk_id"] not in known)
    elif ontology.retention_subject(query):
        lexical.extend(ontology_hits(connection, kb_id, role, query, known, cutoff))
    if lexical:
        rescued = {hit["chunk_id"] for hit in lexical}
        hits = [*lexical, *(hit for hit in hits if hit["chunk_id"] not in rescued)]
    additions=workflow_context_hits(connection,kb_id,role,query,visible,hits,vector,limit,trace)
    added_ids={hit['chunk_id'] for hit in additions}
    hits=[*hits,*additions]
    for rank, hit in enumerate(hits, 1):
        chunk_id = hit["chunk_id"]
        row = chunk(connection, chunk_id)
        entry = None
        if trace is not None and row is not None and allowed(row, kb_id, role) and row["document_id"] in scope:
            entry = {"chunk_id": chunk_id, "document_id": row["document_id"], "version": row["version"],
                     "recall_rank": rank, "distance": hit["distance"], "filter": None}
            if hit.get("retrieval_kind"):
                entry["retrieval_kind"] = hit["retrieval_kind"]
            if chunk_id in added_ids:
                entry['recall_rank']=len(trace['workflow_context']['recalled'])+1
                trace['workflow_context']['recalled'].append(entry)
            else:
                trace["recalled"].append(entry)
        if trace is not None and hit["distance"] > cutoff:
            if entry is not None:
                entry["filter"] = "distance"
            continue
        if row is None:
            reason = "chunk_missing"
        elif not allowed(row, kb_id, role):
            reason = "forbidden"
        elif not usable(row) or row["document_id"] not in scope or hit["metadata"].get("version") != row["version"]:
            reason = "version_unavailable"
        elif (hit["metadata"].get("document_id") != row["document_id"] or
              hit["metadata"].get("kb_id") != row["kb_id"] or
              hit["excerpt"] != row["excerpt"] or
              sources.digest(row["excerpt"]) != row["digest"]):
            reason = "content_mismatch"
        else:
            original = context(connection, row, json.loads(row["locator"]), row["excerpt"])
            choices = sources.quote_choices(row["excerpt"], original) if original else {}
            if choices:
                number = len(candidates) + 1
                candidates[number] = {
                    **sources.public_citation(row, number), "choices": choices, "distance": hit["distance"],
                    **({"retrieval_kind": hit["retrieval_kind"]} if "retrieval_kind" in hit else {}),
                    # Private immutable full-chunk snapshot; never included in
                    # public citations, model evidence, SSE or cache payloads.
                    "_dependency_snapshot": freshness.evidence_snapshot(row),
                }
                continue
            reason = "content_mismatch"
        if entry is not None:
            entry["filter"] = reason
        checks.append((None, chunk_id, reason))
    bind_workflow_context(connection,kb_id,role,query,visible,candidates)
    if retrieval_dedup.enabled():
        cohorts = {doc_id: (row["kb_id"], row["version"], row["index_generation"],
                            row["published_index_attempt_no"]) for doc_id, row in visible.items()}
        candidates = retrieval_dedup.fold(candidates, cohorts, trace)
    ontology_retrieval.attach(candidates, resolved)
    return subject_binding.attach_context(connection, candidates), checks


def workflow_document(query,visible):
    request=workflow_evidence.parse_request(query)
    if not request or os.getenv('KB_WORKFLOW_CONTEXT_ENABLED','true').strip().lower() not in {'true','1'}:
        return None
    matched=[row for row in visible.values() if workflow_evidence.normalize_title(
        os.path.splitext(row['filename'])[0])==workflow_evidence.normalize_title(request.title)]
    return (request,matched[0]) if len(matched)==1 else None


def workflow_context_hits(connection,kb_id,role,query,visible,hits,vector,limit,trace):
    """One bounded query inside an already-recalled SQL-authorized document.

    Uses existing vectors and real cosine distances. Context additions have a
    separate trace; the original vector recall, its limit and rank stay intact.
    """
    matched=workflow_document(query,visible)
    if matched is None:return []
    request,document=matched
    cutoff=float(os.getenv('RAG_MAX_DISTANCE','0.75'))
    anchor=False
    for hit in hits:
        row=chunk(connection,hit['chunk_id'])
        if (row is not None and row['document_id']==document['id'] and usable(row)
                and allowed(row,kb_id,role) and hit['distance']<=cutoff
                and hit['excerpt']==row['excerpt'] and sources.digest(row['excerpt'])==row['digest']
                and hit['metadata'].get('document_id')==row['document_id']
                and hit['metadata'].get('version')==row['version']):
            anchor=True;break
    if not anchor:return []
    permitted,params=access.predicate(role)
    rows=connection.execute(VALIDATION_SELECT+f" WHERE d.kb_id=? AND d.id=? AND c.version=d.version AND {permitted} ORDER BY c.chunk_id LIMIT 65",
                            (kb_id,document['id'],*params)).fetchall()
    rows=[row for row in rows if allowed(row,kb_id,role) and usable(row) and publication_reason(row) is None
          and workflow_evidence.is_body(row['excerpt'],request.title)]
    references=[vector_reference(row,document['id'],row['chunk_id']) for row in rows]
    if trace is not None:
        trace['workflow_context']=dict(document_id=document['id'],version=document['version'],
            method='same_document_vector_query',limit=limit,index_changed=False,recalled=[])
    if not references:return []
    existing={hit['chunk_id'] for hit in hits}
    try:
        context=rag.search(vector,[document['id']],limit=limit,references=references)
    except Exception as exc:
        log.warning('Workflow context query failed (%s)',type(exc).__name__)
        if trace is not None:trace['workflow_context']['error_type']=type(exc).__name__
        return []
    allowed_ids={row['chunk_id'] for row in rows}
    return [hit for hit in context if hit['chunk_id'] in allowed_ids and hit['chunk_id'] not in existing
            and hit['distance']<=cutoff]


def bind_workflow_context(connection,kb_id,role,query,visible,candidates):
    matched=workflow_document(query,visible)
    if matched is None:return
    request,document=matched
    if not any(item['document_id']==document['id'] for item in candidates.values()):return
    permitted,params=access.predicate(role)
    rows=connection.execute(VALIDATION_SELECT+f" WHERE d.kb_id=? AND d.id=? AND c.version=d.version AND {permitted} ORDER BY c.chunk_id LIMIT 65",
                            (kb_id,document['id'],*params)).fetchall()
    sections=sorted({workflow_evidence.section_key(json.loads(row['locator'])) for row in rows
                    if workflow_evidence.is_body(row['excerpt'],request.title)})
    if len(rows)>64:sections.append('context_truncated')
    for item in candidates.values():
        if item['document_id']==document['id'] and item['version']==document['version']:
            item['_workflow']=dict(origin='sql_source',title=request.title,document_id=document['id'],
                version=document['version'],source_generation=document['index_generation'],facets=request.facets,
                section=workflow_evidence.section_key(item['locator']),required_sections=sections,
                section_title=item['excerpt'].splitlines()[0].strip().lstrip('#').strip())


def generated_dependencies(raw, candidates, reports=None):
    """Resolve model-selected evidence against RETRIEVAL snapshots only, no IO.

    Even if the live source was removed, preserve a provable original selection.
    Missing/invalid model references never create guessed dependencies.
    """
    try:
        segments = sources.parse_answer(raw).segments
    except ValueError:
        return [], False
    if reports is not None:
        if len(reports) != len(segments):
            return [], False
        segments = [segment for segment, report in zip(segments, reports) if report["valid"]]
    selected, complete = {}, bool(segments)
    selections = sources.selected_spans(segments)
    for segment in segments:
        primary = candidates.get(segment.citations[0])
        quote = segment.text
        if segment.span is not None:
            choice = sources.selected_choice(primary, segment, selections) if primary else None
            if choice is None or (quote is not None and quote != choice["text"]):
                complete = False
                continue
            quote = choice["text"]
        for number in segment.citations:
            candidate = candidates.get(number)
            snapshot = candidate.get("_dependency_snapshot") if candidate else None
            if (not isinstance(snapshot, freshness.DependencySnapshot) or not isinstance(quote, str)
                    or snapshot.document_id != candidate["document_id"] or snapshot.chunk_id != candidate["chunk_id"]
                    or snapshot.version != candidate["version"] or snapshot.chunk_digest != sources.digest(candidate["excerpt"])
                    or (sources.quote_span(candidate["excerpt"], quote) is None
                        and not any(choice["text"] == quote for choice in candidate.get("choices", {}).values()))):
                complete = False
                continue
            identity = snapshot.document_id, snapshot.chunk_id, snapshot.version
            if identity in selected and selected[identity] != snapshot:
                raise freshness.GenerationPersistenceError("generated_persistence_failed")
            selected[identity] = snapshot
    return list(selected.values()), complete


def context(connection, row, locator, excerpt):
    try:
        return source_cache.context(connection, row['document_id'], row['filename'], locator, excerpt)
    except Exception as exc:
        log.warning("Cannot read citation source %s (%s)", row["chunk_id"], type(exc).__name__)
        return None


def citation_locator(row, start, end, original):
    locator = json.loads(row["locator"])
    base = locator["start"]
    locator.update(start=base + start, end=base + end)
    if locator["kind"] == "cells":
        cells = [cell["address"] for cell in original["cells"]
                 if cell["start"] < locator["end"] and cell["end"] > locator["start"]]
        if not cells:
            return None
        locator["cell_range"] = cells[0] if len(cells) == 1 else f"{cells[0]}:{cells[-1]}"
    return locator


def source_span(row, text, original):
    span = sources.quote_span(row["excerpt"], text)
    if span is not None or not original["cells"] or sources.REFERENCE.search(text):
        return span
    base = original["locator"]["start"]
    size = len(row["excerpt"])
    matches = []
    for cell in original["cells"]:
        if cell["text"] == text:
            start = cell["start"] + len(cell["address"]) + 2 - base
            end = cell["end"] - base
            if 0 <= start < end <= size and row["excerpt"][start:end] == text:
                matches.append((start, end))
    return matches[0] if len(matches) == 1 else None


def _read_validation_evidence(connection, kb_id, role, candidates):
    """Vet the whole candidate set in SQL before requesting any vectors."""
    ids = list(dict.fromkeys(candidate["chunk_id"] for candidate in candidates.values()))
    if not ids:
        return {}
    marks = ",".join("?" for _ in ids)
    rows = {row["chunk_id"]: row for row in connection.execute(
        VALIDATION_SELECT + f" WHERE c.chunk_id IN ({marks})", ids
    )}
    vetted = {}
    physical_ids = set()
    for number, candidate in candidates.items():
        chunk_id = candidate["chunk_id"]
        row = rows.get(chunk_id)
        reference, reason = None, None
        if row is None:
            reason = "chunk_missing"
        elif not allowed(row, kb_id, role):
            reason = "forbidden"
        elif not usable(row) or row["version"] != candidate["version"]:
            reason = "version_unavailable"
        elif row["excerpt"] != candidate["excerpt"] or sources.digest(row["excerpt"]) != row["digest"]:
            reason = "content_mismatch"
        else:
            reason = publication_reason(row)
            if reason is None:
                reference = vector_reference(row, row["document_id"], chunk_id)
                physical_ids.add(reference.physical_id)
        vetted[number] = row, reference, reason

    indexed = {}
    if physical_ids:
        indexed = rag.vector_store().get_chunks(sorted(physical_ids))
    evidence, contexts = {}, {}
    for number, (row, reference, reason) in vetted.items():
        original = None
        if reference is not None:
            indexed_row = indexed.get(reference.physical_id)
            if indexed_row is None:
                reason = "index_vector_missing" if reference.operation_id else "chunk_missing"
            else:
                excerpt, metadata = indexed_row
                # Existing legacy verification is based on exact ID and text.
                metadata_required = reference.operation_id is not None or metadata is not None
                if metadata_required and not reference.matches(reference.physical_id, metadata):
                    reason = "index_vector_mismatch"
                elif excerpt != row["excerpt"]:
                    reason = "content_mismatch"
                else:
                    if reference.chunk_id not in contexts:
                        contexts[reference.chunk_id] = context(
                            connection, row, json.loads(row["locator"]), row["excerpt"])
                    original = contexts[reference.chunk_id]
                    if original is None:
                        reason = "content_mismatch"
        evidence[number] = row, original, reason
    return evidence


def temporal_proof(connection, document_id, policy, candidate, scope):
    if not isinstance(policy, dict):
        return temporal_evidence.for_document(connection, document_id, policy)
    # A previous-edition date is resolved from the authorized family during
    # retrieval and survives in the selected candidate/checkpoint.
    point = policy['point'] or candidate.get('_temporal_point')
    if point is None:
        return dict(blocked=True, reason='missing_historical_version', document_id=document_id, as_of=None)
    require_known = policy['kind'] == 'explicit_historical' or (
        policy['kind'] == 'relative' and point < policy['reference_date'])
    return temporal_applicability.publication_proof(connection, document_id, point,
                                                   require_known=require_known, scope=scope)


# The approval links the employee's question to the reviewed document, whose
# text may differ from the ticket handler's original reply.
PUBLISHED_TICKETS = """
    SELECT r.document_id,origin.kb_id,t.question,r.reviewed_at,r.source_id
    FROM closure_reviews r JOIN review_tickets t ON r.source_id=t.id
    JOIN conversations origin ON origin.id=t.conversation_id
    WHERE r.kind='ticket' AND r.outcome='publish' AND t.closed_at IS NOT NULL
"""


def ticket_question_key(text):
    # Ticket titles use NFKC and collapsed whitespace. Keep identifiers intact:
    # redacting a new question here could accidentally match a different person.
    key = " ".join(unicodedata.normalize("NFKC", text).split())
    return key.rstrip("?").rstrip() or key


def gap_answer_key(kb_id, question):
    return hashlib.sha256((kb_id + "\0" + ticket_question_key(question)).encode()).hexdigest()


def gap_answer_binding(key, document):
    # Public answers keep the original binding. Department and administrator
    # editions can coexist for an identical question without widening its ACL.
    if document["classification"] == "shared" and not document["department"]:
        return key
    audience = [key, document["classification"], document["department"]]
    # Keep editions together in the existing (kind, source_id) index on both databases.
    return key[:32] + hashlib.sha256(json.dumps(audience, ensure_ascii=False).encode()).hexdigest()[:32]


def gap_answer_document(connection, kb_id, role, question):
    key = gap_answer_key(kb_id, question)
    permitted, params = access.predicate(role)
    kb_permitted, kb_params = access.knowledge_predicate(role)
    return connection.execute(f"""
        SELECT d.id,d.filename,d.version,d.status,d.source_indexed,r.suggestion,r.archive_note
        FROM closure_reviews r JOIN documents d ON d.id=r.document_id
        JOIN knowledge_bases k ON k.id=d.kb_id AND k.deleting=0
        WHERE r.kind='gap_answer' AND r.source_id>=? AND r.source_id<?
          AND (r.source_id=? OR r.note=?) AND r.outcome='answered'
          AND (r.suggestion='append' OR d.content_digest=r.archive_note)
          AND d.kb_id=? AND d.status<>'deleting' AND {permitted} AND {kb_permitted}
        ORDER BY r.reviewed_at DESC,r.source_id LIMIT 1
    """, (key[:32], key[:32] + "g", key, key, kb_id, *params, *kb_params)).fetchone()


def published_gap_answer(connection, kb_id, role, question, policy, document_ids=None):
    row = gap_answer_document(connection, kb_id, role, question)
    if (row is None or row["status"] != "ready" or not row["source_indexed"]
            or (document_ids is not None and row["id"] not in document_ids)):
        return None
    doc = dict(row)
    doc["content"] = connection.execute("SELECT content FROM documents WHERE id=?", (doc["id"],)).fetchone()[0]
    region = json.loads(doc["archive_note"]) if doc["suggestion"] == "append" else None
    return verified_document_answer(connection, kb_id, role, doc, policy, region)


def published_ticket_answer(connection, kb_id, role, question, policy):
    permitted, params = access.predicate(role)
    key = ticket_question_key(question)
    doc = connection.execute(f"""
        SELECT d.id,d.filename,d.version,d.content FROM documents d
        JOIN ({PUBLISHED_TICKETS}) published ON published.kb_id=d.kb_id AND published.document_id=d.id
        WHERE d.kb_id=? AND d.status='ready' AND d.source_indexed=1 AND {permitted}
          AND published.question IN (?,?)
        ORDER BY published.reviewed_at DESC,published.source_id DESC LIMIT 1
    """, (kb_id, *params, key, key + "?")).fetchone()
    if doc is None or closure_knowledge.placeholder(doc["content"].decode("utf-8-sig").strip()):
        return None
    return verified_document_answer(connection, kb_id, role, doc, policy)


def verified_document_answer(connection, kb_id, role, doc, policy, region=None):
    if (policy and temporal_proof(connection, doc["id"], policy, {}, (kb_id, role))["blocked"]):
        return None

    content = gap_append.approved_text(doc, region) if region else doc["content"].decode("utf-8-sig").strip()
    if not content:
        return None
    parts = rag.document_parts(doc)
    if region:
        parts = [part for part in parts if gap_append.contains(region, part[4])]
        if gap_append.proof(parts) != region["proof"]:
            return None
    candidates = {n: {"chunk_id": part[0], "excerpt": part[2], "version": doc["version"]}
                  for n, part in enumerate(parts, 1)}
    evidence = _read_validation_evidence(connection, kb_id, role, candidates)
    saved, dependencies = [], []
    for number, (row, _, reason) in evidence.items():
        snapshot = freshness.evidence_snapshot(row) if reason is None else None
        if snapshot is None:
            return None
        saved.append(sources.public_citation(row, number))
        dependencies.append(snapshot)
    if not saved:
        return None
    references = " ".join(f"[{item['number']}]" for item in saved)
    return f"{content} {references}", saved, dependencies


def validate(connection, kb_id, role, raw, candidates, temporal_policy=None):
    try:
        segments = sources.parse_answer(raw).segments
    except ValueError as exc:
        return sources.UNVERIFIED, [], "unverified", [(None, None, str(exc))], []
    if not segments:
        return rag.NO_EVIDENCE, [], "no_evidence", [(None, None, "missing_citation")], []

    referenced = {n: candidates[n] for item in segments for n in item.citations if n in candidates}
    evidence = _read_validation_evidence(connection, kb_id, role, referenced)
    temporal_rejections = {}
    if temporal_policy:
        decisions = {}
        for number, (row, original, reason) in evidence.items():
            if reason is not None:
                continue
            document_id = row['document_id']
            if document_id not in decisions:
                decisions[document_id] = temporal_proof(connection, document_id, temporal_policy,
                                                         candidates[number], scope=(kb_id, role))
            proof = decisions[document_id]
            if proof['blocked']:
                evidence[number] = row, original, 'temporal_evidence_expired'
                temporal_rejections[number] = dict(proof, chunk_id=row['chunk_id'])
    checks, lines, output, reports = [], [], {}, []
    selections = sources.selected_spans(segments)
    for segment in segments:
        staged, chunk_ids = [], []
        initial_checks = len(checks)
        primary = segment.citations[0]
        selected = None
        quote = segment.text
        if segment.span is not None and primary in candidates:
            selected = sources.selected_choice(candidates[primary], segment, selections)
            if selected is None or (quote is not None and quote != selected["text"]):
                checks.append((primary, candidates[primary]["chunk_id"], "content_mismatch"))
                reports.append({"valid": False, "chunk_ids": [], "quote": ""})
                continue
            quote = selected["text"]

        if quote is not None and sources.heading_only(quote):
            checks.append((primary, candidates[primary]["chunk_id"] if primary in candidates else None, "heading_only"))
            reports.append({"valid": False, "chunk_ids": [], "quote": quote})
            continue

        for number in dict.fromkeys(segment.citations):
            candidate = candidates.get(number)
            chunk_id = candidate["chunk_id"] if candidate else None
            if candidate is None:
                checks.append((number, None, "unknown_reference"))
                continue
            row, original, reason = evidence[number]
            locator = None
            if reason is None and quote is not None:
                if selected is not None and number == primary:
                    start, end = selected["start"], selected["end"]
                    span = (start, end) if row["excerpt"][start:end] == quote else None
                else:
                    span = source_span(row, quote, original)
                if span is not None:
                    locator = citation_locator(row, *span, original)
            if reason is None:
                if locator is None:
                    reason = "content_mismatch"
            checks.append((number, chunk_id, reason))
            if reason is None:
                key = chunk_id, locator["start"], locator["end"]
                staged.append((key, row, locator))
                chunk_ids.append(chunk_id)
        valid = bool(staged) and not any(reason for _, _, reason in checks[initial_checks:])
        reports.append({"valid": valid, "chunk_ids": chunk_ids if valid else [], "quote": quote or "",
                        **({'temporal_rejections': [temporal_rejections[n] for n in segment.citations if n in temporal_rejections]}
                           if any(n in temporal_rejections for n in segment.citations) else {})})
        if valid:
            numbers = []
            for key, row, locator in staged:
                if key not in output:
                    output[key] = sources.public_citation(row, len(output) + 1, quote, locator)
                numbers.append(output[key]["number"])
            lines.append(quote + " " + "".join(f"[{n}]" for n in numbers))

    rejected = ontology_retrieval.recheck(connection, kb_id, role, candidates, reports)
    if rejected:
        checks.append((None, None, "ontology_" + rejected))
        return sources.UNVERIFIED, [], "unverified", checks, [
            {**r, "valid": False, "chunk_ids": [], "ontology_rejection": rejected} for r in reports]
    if not output:
        return sources.UNVERIFIED, [], "unverified", checks, reports
    return "\n".join(lines), list(output.values()), "verified", checks, reports


def current_snapshot(connection, saved, kb_id, role):
    if "chunk_id" not in saved:
        rows = connection.execute(CHUNK_SELECT + " WHERE c.document_id=? AND c.excerpt=?",
                                  (saved.get("document_id"), saved.get("excerpt")))
        candidates = [row for row in rows if usable(row) and allowed(row, kb_id, role)
                      and not sources.REFERENCE.search(row["excerpt"])
                      and sources.label(json.loads(row["locator"])) == saved.get("location")]
        if len(candidates) == 1:
            return sources.public_citation(candidates[0], saved["number"])
        return None

    row = chunk(connection, saved["chunk_id"])
    if (row is None or not usable(row) or not allowed(row, kb_id, role)
            or row["document_id"] != saved["document_id"] or row["version"] != saved["version"]):
        return None
    original, selected = json.loads(row["locator"]), saved["locator"]
    start, end = selected["start"] - original["start"], selected["end"] - original["start"]
    if not (0 <= start < end <= len(row["excerpt"])) or row["excerpt"][start:end] != saved["excerpt"]:
        return None
    return sources.public_citation(row, saved["number"], saved["excerpt"], selected)


def safe_message(connection, message, kb_id, role):
    message = dict(message)
    stored = json.loads(message["citations"])
    message["citations"] = []
    if message["role"] != "assistant" or message["status"] != "done":
        return message
    if not stored:
        if message["citation_status"] is None:
            if message["content"] == rag.NO_EVIDENCE:
                message["citation_status"] = "no_evidence"
            else:
                message["content"] = sources.UNAVAILABLE
                message["citation_status"] = "unavailable"
        return message

    current = [current_snapshot(connection, saved, kb_id, role) for saved in stored]
    if any(item is None for item in current):
        message["content"] = sources.UNAVAILABLE
        message["citation_status"] = "unavailable"
        return message
    message["citations"] = current
    if message["citation_status"] is None:
        message["content"] = "\n".join(f'{item["excerpt"]} [{item["number"]}]' for item in current)
        message["citation_status"] = "legacy_recovered"
    return message
