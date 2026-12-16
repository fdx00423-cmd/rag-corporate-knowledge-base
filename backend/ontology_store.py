"""Persistent statements. A passage and its extracted facts share the chunk publication transaction."""
from dataclasses import asdict
import json

import access
import business_facts as bf
import sources

EXTRACTOR = 3
INSERT = """INSERT INTO ontology_links
    (id,kb_id,chunk_id,subject,subject_key,predicate,target,target_key,details,origin)
    VALUES(?,?,?,?,?,?,?,?,?,?)"""


def encode(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def statement(key, kb_id, chunk_id, subject, predicate, target, details, origin):
    return (key, kb_id, chunk_id, subject, bf.canonical(subject), predicate, target,
            bf.canonical(target), encode(details), origin)


def extract(text):
    for fact in bf.extract(text):
        yield "document", fact
    for line in text.splitlines():
        match = bf.retention_claim(line)
        if match:
            yield "retention", bf.Fact(match["subject"], "保管期限", match["days"] + "天", match[0])
            yield "retention", bf.Fact(match["subject"], "归档方", match["role"], match[0])


def publish(conn, kb_id, doc_id, version, chunks):
    passages, records = [], []
    for chunk_id, text, digest in chunks:
        passages.append((chunk_id, digest, EXTRACTOR))
        for origin, fact in dict.fromkeys(extract(text)):
            key = sources.digest(encode([kb_id, doc_id, version, chunk_id, digest, origin, asdict(fact)]))
            records.append(statement(key, kb_id, chunk_id, fact.subject, fact.predicate,
                                     fact.target, asdict(fact), origin))
    conn.executemany("INSERT INTO ontology_passages(chunk_id,digest,extractor) VALUES(?,?,?)", passages)
    if records:
        conn.executemany(INSERT, records)


def backfill():
    """Resume safely after interruption. Never touch source files, vectors or manual assertions."""
    import db
    while True:
        with db.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            db.require_ontology_schema(conn)
            rows = list(conn.execute("""SELECT d.kb_id,c.document_id,c.version,c.chunk_id,c.excerpt,c.digest
                FROM document_chunks c JOIN documents d ON d.id=c.document_id AND c.version=d.version
                LEFT JOIN ontology_passages p ON p.chunk_id=c.chunk_id
                WHERE p.chunk_id IS NULL OR p.extractor<>? OR p.digest<>c.digest
                ORDER BY c.chunk_id LIMIT 250""", (EXTRACTOR,)))
            if not rows:
                return
            for kb, doc, version, chunk, text, digest in rows:
                conn.execute("DELETE FROM ontology_passages WHERE chunk_id=?", (chunk,))
                publish(conn, kb, doc, version, [(chunk, text, digest)])


def facts_for(conn, row):
    # Compatibility for old, as-yet unmaterialized chunks during migration.
    records = conn.execute("""SELECT l.details FROM ontology_passages p
        LEFT JOIN ontology_links l ON l.chunk_id=p.chunk_id AND l.origin='document'
        WHERE p.chunk_id=? AND p.digest=? AND p.extractor=? ORDER BY l.id""",
        (row["chunk_id"], row["digest"], EXTRACTOR)).fetchall()
    if not records:
        return bf.extract(row["excerpt"])
    return [bf.Fact(**json.loads(r[0])) for r in records if r[0]]


def rule_for(conn, row):
    # A document assertion alone never authorizes execution. Recheck the entire clause.
    rule = bf.policy(row["excerpt"])
    if rule and rule in facts_for(conn, row):
        return rule


def candidates(conn, kb_id, scope, *, term="", exact="", predicate="", limit=201, offset=0):
    import citations
    permitted, params = access.predicate(scope)
    where = ""
    args = [kb_id, EXTRACTOR, *params]
    if exact:
        where += " AND l.subject_key=?"
        args.append(bf.canonical(exact))
    if predicate:
        where += " AND l.predicate=?"
        args.append(predicate)
    if term:
        pattern = "%" + bf.canonical(term).replace("!", "!!").replace("%", "!%").replace("_", "!_") + "%"
        where += """ AND (l.subject_key LIKE ? ESCAPE '!' OR l.target_key LIKE ? ESCAPE '!'
                           OR l.predicate LIKE ? ESCAPE '!')"""
        args.extend([pattern] * 3)
    return list(conn.execute(f"""SELECT l.id AS link_id,l.origin,l.subject,l.predicate,l.target,l.details,
            d.id AS doc_id,d.filename,d.version,c.chunk_id,c.excerpt,c.digest,c.locator,
            d.kb_id,c.document_id,d.classification,d.department,d.source_url,
            {citations.PUBLICATION_FIELDS}
        FROM ontology_links l JOIN ontology_passages p ON p.chunk_id=l.chunk_id
        JOIN document_chunks c ON c.chunk_id=p.chunk_id AND p.digest=c.digest
        JOIN documents d ON d.id=c.document_id AND d.version=c.version AND d.kb_id=l.kb_id
        {citations.PUBLICATION_JOINS}
        WHERE l.kb_id=? AND p.extractor=? AND d.status='ready' AND d.source_indexed=1 AND {permitted}
        {where} ORDER BY l.subject_key,l.predicate,l.id LIMIT ? OFFSET ?""", (*args, limit, offset)))


def verified_fact(conn, row, *, whole=False):
    import citations
    import ontology
    if citations.publication_reason(row) or sources.digest(row["excerpt"]) != row["digest"]:
        return None
    fact = bf.Fact(**json.loads(row["details"]))
    if (fact.subject, fact.predicate, fact.target) != (row["subject"], row["predicate"], row["target"]):
        return None
    if (row["origin"], fact) not in extract(row["excerpt"]):
        return None
    location = ontology.verified_location(conn, row["doc_id"], row, whole_section=whole, independent_clause=whole)
    if location:
        return fact, location
