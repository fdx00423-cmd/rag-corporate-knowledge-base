"""RDF model, property-chain inference and SQL-authorized projections."""
import json
import logging
import re
from functools import lru_cache
from pathlib import Path
from urllib.parse import quote

from pyshacl import validate
from rdflib import Graph, Literal, Namespace, OWL, RDF, RDFS, SH, URIRef

import access
import business_facts
import ontology_store
from business_facts import retention_claim
import rag_features
import source_cache
import sources

KB = Namespace("urn:enterprise-kb:v1:")
MODEL = Path(__file__).with_name("enterprise.ttl")
PAGE_SIZE = 40
log = logging.getLogger(__name__)

def resource(kind, *keys):
    return URIRef("urn:enterprise-kb:object:" + kind + ":" +
                  ":".join(quote(str(k), safe="") for k in keys))


def fact_key(row, fact):
    return (row["doc_id"], row["version"], row["chunk_id"],
            sources.digest(json.dumps([fact.subject, fact.predicate, fact.target, fact.quote], ensure_ascii=False)))


def verified_location(conn, document_id, row, *, whole_section=False, independent_clause=False):
    """Check the actual source range, not just the string used as its display label."""
    try:
        loc = json.loads(row["locator"])
        if not isinstance(loc, dict) or loc.get("kind") not in ("page", "paragraph", "cells"):
            return None
        if any(type(loc.get(name)) is not int for name in ("start", "end")):
            return None
        if loc["kind"] in ("page", "paragraph") and type(loc.get(loc["kind"] + "_no")) is not int:
            return None
        context = source_cache.context(conn, document_id, row["filename"], loc, row["excerpt"])
        if (context and independent_clause and loc["kind"] != "cells"
                and not context["clipped_before"] and not context["clipped_after"]):
            full = context["before"] + row["excerpt"] + context["after"]
            if (loc["start"], loc["end"]) in business_facts.clause_spans(full):
                return sources.label(loc)
        if context and (not whole_section or not (
                context["clipped_before"] or context["clipped_after"] or
                context["before"].strip() or context["after"].strip())):
            return sources.label(loc)
    except Exception as exc:
        log.warning("Cannot verify ontology source %s (%s)", document_id, type(exc).__name__)
        return None


@lru_cache(maxsize=1)
def _rules(text):
    """Cache only the packaged TTL, never a space's custom definitions."""
    return compile_schema(Graph().parse(data=text, format="turtle"))


def compile_schema(schema):
    chains = {}
    for relation, head in schema.subject_objects(OWL.propertyChainAxiom):
        steps = tuple(schema.items(head))
        domain = schema.value(relation, RDFS.domain)
        for step in steps:
            if ((step, RDF.type, OWL.ObjectProperty) not in schema
                    or schema.value(step, RDFS.domain) != domain
                    or (step, OWL.propertyChainAxiom, None) in schema):
                raise ValueError("Invalid enterprise property chain")
            domain = schema.value(step, RDFS.range)
        if len(steps) < 2 or domain != schema.value(relation, RDFS.range) or relation in chains:
            raise ValueError("Invalid enterprise property chain target")
        chains[relation] = steps
    return schema, chains


def paths(graph, steps):
    result = [(s, o) for s, o in graph.subject_objects(steps[0])]
    for step in steps[1:]:
        result = [(*path, target) for path in result for target in graph.objects(path[-1], step)]
    return sorted(result)


def proof(relation, facts):
    """Evaluate an isolated, already SQL-authorized slice, never the paginated admin graph."""
    try:
        model, chains = _rules(MODEL.read_text(encoding="utf-8"))
        graph = Graph()
        for triple in facts:
            graph.add(triple)
        steps = chains[relation]
        if paths(graph, steps) == [(facts[0][0], *(t[2] for t in facts))]:
            return [str(model.value(step, RDFS.label)) for step in steps]
    except Exception as exc:
        log.warning("Ontology inference unavailable (%s)", type(exc).__name__)
    return None


def claim_proof(row, text):
    match = retention_claim(text)
    if not match:
        return None
    doc = resource("Document", row["document_id"])
    passage = resource("Passage", row["document_id"], row["version"], row["chunk_id"])
    claim = resource("RetentionClaim", row["chunk_id"], sources.digest(match[0]))
    steps = proof(KB.policyDocument, [(claim, KB.evidence, passage), (passage, KB.partOf, doc)])
    if steps:
        return dict(subject=match["subject"], days=int(match["days"]), custodian=match["role"], steps=steps)


RETENTION_QUESTION = re.compile(
    r"(?:请问)?(?P<subject>[\w·（）\-]{2,48}?)(?:的资料|的材料|资料|材料|的)?(?:要|需|需要|应当|应)?"
    r"(?:(?:保留|保存)(?:多久|多长时间|多少天|几天)|(?:保管|保存|保留)期限(?:是多久|是多少|多长)?|"
    r"由谁(?:负责)?归档|谁负责归档|归档责任人是谁)"
    r"(?:[，,、和]?(?:由谁(?:负责)?归档|谁负责归档|归档责任人是谁))?[？?]?"
)


def retention_subject(query):
    if not query or len(query) > 128 or not rag_features.boolean("KB_ONTOLOGY_RECALL", True):
        return None
    match = RETENTION_QUESTION.fullmatch(query.strip())
    if match:
        return match["subject"]


def assigned_gap(conn, kb_id, question):
    """A current explicit assignment on an exact same-base question, never a topic-only guess."""
    import gaps

    if not question or len(question) > 180 or not gaps.enabled():
        return None
    question = question.replace("？", "?")
    if gaps.redact(question) != question:
        return None
    gap_id = gaps.classify(question)[0]
    row = conn.execute(f"""
        SELECT g.id,g.topic,g.owner_department,g.status,g.open_stage,u.id AS lead_id
        FROM knowledge_gaps g JOIN users u ON u.username=g.assigned_username
          AND u.role='user' AND u.department_admin=1 AND u.active=1 AND u.department=g.owner_department
        JOIN knowledge_bases k ON k.id=? AND k.deleting=0
        WHERE g.id=? AND g.rule_version=? AND g.status='pending' AND g.closed_at IS NULL
          AND g.revision>0 AND {access.employee_knowledge_sql("k","u.department")}
          AND EXISTS (SELECT 1 FROM gap_occurrences o JOIN conversations c ON c.id=o.conversation_id
            JOIN messages q ON q.id=o.question_message_id AND q.conversation_id=c.id AND q.role='user'
            WHERE o.gap_id=g.id AND c.kb_id=k.id AND q.content IN (?,?))
        """, (kb_id, gap_id, gaps.RULE_VERSION, question, question.replace("?", "？"))).fetchone()
    if row and row["owner_department"] and row["owner_department"] != gaps.UNKNOWN_DEPARTMENT:
        return row


def fallback_assignment(conn, conversation_id, owner_id, question):
    if not rag_features.boolean("KB_ONTOLOGY_ROUTING", True):
        return None
    room = conn.execute("""SELECT c.kb_id FROM conversations c JOIN users u ON u.id=c.user_id
        JOIN knowledge_bases k ON k.id=c.kb_id AND k.deleting=0 AND k.visibility='public'
        WHERE c.id=? AND c.user_id=? AND u.active=1 AND u.role='user' AND u.department_admin=0
        AND (u.department IS NULL OR TRIM(u.department)='')""", (conversation_id, owner_id)).fetchone()
    if not room:
        return None
    gap = assigned_gap(conn, room["kb_id"], question)
    if gap:
        ticket = resource("Ticket", "pending")
        related = resource("Gap", gap["id"])
        department = resource("Department", gap["owner_department"])
        if proof(KB.suggestedDepartment, [(ticket, KB.relatedGap, related), (related, KB.gapOwner, department)]):
            return gap


def editable_relations():
    model, chains = _rules(MODEL.read_text(encoding="utf-8"))
    return {str(model.value(prop, RDFS.label)): prop for prop in model.subjects(KB.editable, Literal(True))
            if (prop, RDF.type, OWL.ObjectProperty) in model and prop not in chains
            and model.value(prop, RDFS.domain) == KB.BusinessEntity
            and model.value(prop, RDFS.range) == KB.BusinessEntity}


def manual_links(conn, kb_id):
    return list(conn.execute("""SELECT id,subject,predicate,target,details FROM ontology_links
        WHERE kb_id=? AND origin='manual' AND chunk_id IS NULL ORDER BY subject_key,predicate,target_key""", (kb_id,)))


def add_manual(graph, entity, records):
    relations = editable_relations()
    for row in records:
        graph.add((entity(row["subject"]), relations[row["predicate"]], entity(row["target"])))


def project(conn, base, scope, page=1, *, domain=None):
    """All queries run in the caller's transaction. Each stream has a stable page order."""
    graph = Graph()
    graph.bind("kb", KB)
    more, skipped = [], []
    kb_id = base["id"]
    allowed, args = access.predicate(scope, "d")
    fields = "d.id AS doc_id,d.filename,d.version,d.classification,d.department AS doc_department"
    current = f"d.kb_id=? AND d.status='ready' AND d.source_indexed=1 AND {allowed}"

    def rows(title, sql, params):
        result = list(conn.execute(sql + " LIMIT ? OFFSET ?", (*params, PAGE_SIZE + 1, (page - 1) * PAGE_SIZE)))
        if len(result) > PAGE_SIZE:
            more.append(title)
        return result[:PAGE_SIZE]

    def node(kind, key, label, **attrs):
        uri = resource(kind, *(key if isinstance(key, tuple) else (key,)))
        graph.add((uri, RDF.type, KB[kind]))
        graph.add((uri, RDFS.label, Literal(label)))
        for name, value in attrs.items():
            if value is not None:
                graph.add((uri, KB[name], value if isinstance(value, URIRef) else Literal(value)))
        return uri

    def department(name):
        if name:
            return node("Department", name, name)

    root = node("KnowledgeBase", kb_id, base["name"], visibility=base["visibility"],
                kbDepartment=department(base["department"]))

    if scope == "admin":
        for org in rows("组织架构", """SELECT d.name,p.name AS parent FROM org_departments d
                LEFT JOIN org_departments p ON p.id=d.parent_id ORDER BY d.name""", ()):
            node("Department", org["name"], org["name"], parentDepartment=department(org["parent"]))
        for person in rows("部门岗位", """SELECT id,username,department,department_admin FROM users
                WHERE active=1 AND role='user' AND department IS NOT NULL ORDER BY id""", ()):
            dept = department(person["department"])
            emp = node("Employee", person["id"], person["username"], belongsTo=dept)
            if dept and person["department_admin"] in (1, 2):
                graph.add((dept, KB.departmentHead if person["department_admin"] == 2 else KB.departmentOperator, emp))

    def document(row):
        return node("Document", row["doc_id"], row["filename"], inBase=root,
                    classification=row["classification"], version=row["version"],
                    documentDepartment=department(row["doc_department"]))

    def passage(row):
        if sources.digest(row["excerpt"]) != row["digest"]:
            skipped.append("片段摘要不一致")
            return None
        location = verified_location(conn, row["doc_id"], row)
        if not location:
            skipped.append("片段位置不可用")
            return None
        return node("Passage", (row["doc_id"], row["version"], row["chunk_id"]),
                    f'{row["filename"]} · {location}', partOf=document(row),
                    location=location, digest=row["digest"])

    for row in rows("文档", f"SELECT {fields} FROM documents d WHERE {current} ORDER BY d.rowid DESC",
                    (kb_id, *args)):
        document(row)

    chunk_fields = "ch.chunk_id,ch.excerpt,ch.digest,ch.locator"
    chunk_join = "JOIN documents d ON d.id=ch.document_id AND d.version=ch.version"
    entities = {}

    def entity(name):
        key = business_facts.canonical(name)
        if key not in entities:
            entities[key] = node("BusinessEntity", (kb_id, key), name)
        return entities[key]

    # Keep the authored subgraph intact across pages so cross-page chains keep their witnesses.
    if domain:
        import domain_rdf
        domain_rdf.project(graph, entity, kb_id, domain)
    add_manual(graph, entity, manual_links(conn, kb_id))

    import ontology_processes
    flows, outdated, has_more = ontology_processes.load(conn, kb_id, scope, page=page)
    if has_more:
        more.append("制度业务流程")
    skipped.extend("业务流程依据失效" for _ in outdated)
    # Rosters are paged independently. Repeat the heads needed as witnesses on this page only.
    units = sorted({flow.department for _,flow,_ in flows if flow.department})
    if units and scope == "admin":
        for person in conn.execute(f"""SELECT id,username,department FROM users
                WHERE role='user' AND active=1 AND department_admin=2
                  AND department IN ({','.join('?' for _ in units)})""", units):
            dept = department(person["department"])
            emp = node("Employee", person["id"], person["username"], belongsTo=dept)
            graph.add((dept, KB.departmentHead, emp))
    for record, flow, chunks in flows:
        key = (kb_id, record["doc_id"], record["stamp"])
        unit = (entity(flow.department) if domain and flow.department in domain.objects
                and domain.objects[flow.department].type == "组织部门" else None)
        process = node("BusinessProcess", key, flow.name, processDocument=document(next(iter(chunks.values()))),
                       processUnit=unit, processStamp=record["stamp"])
        # Project the title, scope and disclaimer too. Only operational clauses receive checks.
        evidence = {k: passage(v) for k, v in chunks.items()}
        for i, step in enumerate(flow.steps, 1):
            topic = node("ProcessTopic", (kb_id, step.topic), step.topic)
            part = node("ProcessStep", (*key, i), f"{flow.name} · {step.name}", stepProcess=process,
                        stepSource=evidence[step.source.chunk_id], stepPosition=i, stepTopic=topic)
            for j, rule in enumerate(step.rules):
                detail = dict(inputs={k:v.model_dump(exclude_defaults=True) for k,v in step.inputs.items()},
                              rule=rule.model_dump())
                node("CheckRule", (*key, i, j), step.check if j == 0 else rule.name,
                     ruleStep=part, ruleDefinition=ontology_store.encode(detail))

    def add_fact(row, fact, evidence):
        ref = node("BusinessFact", fact_key(row, fact), f"{fact.subject} · {fact.predicate} · {fact.target}",
                   predicateName=fact.predicate, factQuote=fact.quote, factSource=evidence,
                   factTarget=entity(fact.target), factOwner=department(fact.department))
        graph.add((entity(fact.subject), KB.hasFact, ref))
        return ref

    # Page actual facts, not hundreds of already indexed paragraphs with no facts.
    # Unindexed or outdated passages still follow the legacy extraction path.
    for row in rows("业务关系", f"""SELECT {fields},{chunk_fields} FROM document_chunks ch
            {chunk_join} WHERE {current} AND (
                EXISTS (SELECT 1 FROM ontology_links l WHERE l.chunk_id=ch.chunk_id AND l.origin='document')
                OR NOT EXISTS (SELECT 1 FROM ontology_passages p WHERE p.chunk_id=ch.chunk_id
                    AND p.digest=ch.digest AND p.extractor=?))
            ORDER BY ch.rowid DESC""", (kb_id, *args, ontology_store.EXTRACTOR)):
        facts = ontology_store.facts_for(conn, row)
        if facts:
            evidence = passage(row)
            if evidence:
                for fact in facts:
                    add_fact(row, fact, evidence)

    for row in rows("执行任务", f"""SELECT {fields},b.id AS task_id,b.state,b.snapshot
            FROM ontology_tasks b JOIN documents d ON b.document_id=d.id AND b.version=d.version
            WHERE b.kb_id=d.kb_id AND {current} ORDER BY b.updated_at DESC,b.id""", (kb_id, *args)):
        saved = json.loads(row["snapshot"])
        source = conn.execute(f"""SELECT {chunk_fields} FROM document_chunks ch
            WHERE ch.chunk_id=? AND ch.document_id=? AND ch.version=?""",
            (saved["chunk_id"],row["doc_id"],row["version"])).fetchone()
        if not source or source["digest"] != saved["digest"]:
            continue
        merged = {**dict(row), **dict(source)}
        if saved.get("kind") == "table":
            fact = business_facts.table_fact(saved) if merged["excerpt"] == saved["quote"] else None
        else:
            fact = ontology_store.rule_for(conn, merged)
        evidence = passage(merged)
        if fact and evidence:
            node("BusinessTask",row["task_id"],saved["case_ref"],taskState=row["state"],
                 taskPolicy=add_fact(merged, fact, evidence))

    for row in rows("保管条款", f"""SELECT {fields},{chunk_fields} FROM document_chunks ch
            {chunk_join} WHERE {current} AND ch.excerpt LIKE '%归档%'
            ORDER BY ch.rowid DESC""", (kb_id, *args)):
        for index, line in enumerate(row["excerpt"].splitlines()):
            match = retention_claim(line)
            if match:
                evidence = passage(row)
                if evidence is None:
                    break
                node("RetentionClaim", (row["doc_id"], row["version"], row["chunk_id"], index),
                     match["subject"], subjectName=match["subject"], days=int(match["days"]),
                     custodian=match["role"], evidence=evidence, quotedText=match[0])

    for row in rows("问答引用", f"""SELECT {fields},{chunk_fields},m.id AS answer
            FROM answer_dependencies x JOIN messages m ON m.id=x.answer_message_id
            JOIN conversations c ON c.id=m.conversation_id
            JOIN document_chunks ch ON ch.document_id=x.document_id AND ch.version=x.version
              AND ch.chunk_id=x.chunk_id AND ch.digest=x.chunk_digest
            {chunk_join} WHERE {current} AND c.kb_id=d.kb_id AND x.tenant_id=?
              AND m.role='assistant' AND m.status='done' AND m.citation_status='verified'
              AND x.dependency_type IN ('citation','generated') ORDER BY x.id DESC""",
            (kb_id, *args, base["tenant_id"])):
        evidence = passage(row)
        if evidence:
            node("Answer", row["answer"], f'回答 #{row["answer"]}', cites=evidence)

    def gap_node(item):
        if item:
            return node("Gap", item["id"], item["topic"], gapStage=item["open_stage"] or item["status"],
                        affects=root, gapOwner=department(item["owner_department"]))

    for row in rows("知识缺口", """SELECT g.id,g.topic,g.status,g.open_stage,g.owner_department
            FROM knowledge_gaps g WHERE EXISTS (SELECT 1 FROM gap_occurrences o
            JOIN conversations c ON c.id=o.conversation_id WHERE o.gap_id=g.id AND c.kb_id=?)
            ORDER BY g.updated_at DESC,g.id""", (kb_id,)):
        gap_node(row)

    def review(row, kind):
        if not row["source_id"]:
            return None
        outcome = row["outcome"] or "pending"
        links = {}
        if row["doc_id"] and outcome == "publish":
            links["published"] = document(row)
        elif row["doc_id"] and outcome == "existing" and row["clause_ok"] and not row["source_recheck"] and (
                row["source_version"] is None or row["source_version"] == row["version"]):
            links["linked"] = document(row)
        return node("Review", (kind, row["source_id"]), "复核 · " + row["source_id"][:8],
                    outcome=outcome, **links)

    def employee(row, prefix):
        if row[prefix + "_id"] is not None:
            return node("Employee", row[prefix + "_id"], row[prefix + "_name"],
                        belongsTo=department(row[prefix + "_dept"]))

    review_fields = """r.source_id,r.outcome,r.source_version,r.source_recheck,
        CASE WHEN r.source_chunk_id IS NULL OR EXISTS (
            SELECT 1 FROM document_chunks ref WHERE ref.chunk_id=r.source_chunk_id
            AND ref.document_id=d.id AND ref.version=d.version AND ref.version=r.source_version
        ) THEN 1 ELSE 0 END AS clause_ok"""
    for row in rows("人工工单", f"""SELECT {fields},{review_fields},t.id,t.status,t.closed_at,t.department,t.question,
            u.id AS owner_id,u.username AS owner_name,u.department AS owner_dept,
            a.id AS agent_id,a.username AS agent_name,a.department AS agent_dept
            FROM review_tickets t JOIN conversations c ON c.id=t.conversation_id
            LEFT JOIN users u ON u.id=t.owner_id LEFT JOIN users a ON a.id=t.assignee_id
            LEFT JOIN closure_reviews r ON r.kind='ticket' AND r.source_id=t.id AND t.closed_at IS NOT NULL
            LEFT JOIN documents d ON d.id=r.document_id AND {current}
            WHERE c.kb_id=? ORDER BY t.updated_at DESC,t.id""", (kb_id, *args, kb_id)):
        node("Ticket", row["id"], "咨询 · " + row["id"][:8], ticketBase=root,
             relatedGap=gap_node(assigned_gap(conn, kb_id, row["question"])) if not row["closed_at"] else None,
             ticketState="closed" if row["closed_at"] else row["status"],
             raisedBy=employee(row, "owner"), assignedTo=employee(row, "agent"),
             ticketDepartment=department(row["department"]), ticketReview=review(row, "ticket"))

    for row in rows("设备", """SELECT id,name FROM environment_devices
            WHERE kb_id=? AND tenant_id=? ORDER BY id""", (kb_id, base["tenant_id"])):
        node("Device", row["id"], row["name"], boundTo=root)

    # Historical alarm scope is frozen on acceptance, not inferred from a later device binding.
    for row in rows("已验收报警", f"""SELECT {fields},{review_fields},a.id,a.metric,a.reading,
            a.threshold_value,a.device_id,v.name,v.kb_id AS current_base,w.state
            FROM environment_alarm_review_scopes s JOIN environment_alarms a ON a.id=s.alarm_id
            JOIN environment_devices v ON v.id=a.device_id
            JOIN environment_alarm_workflows w ON w.alarm_id=a.id AND w.state='closed'
            LEFT JOIN closure_reviews r ON r.kind='alarm' AND r.source_id=a.id
            LEFT JOIN documents d ON d.id=r.document_id AND {current}
            WHERE s.kb_id=? AND v.tenant_id=? ORDER BY a.opened_at DESC,a.id""",
            (kb_id, *args, kb_id, base["tenant_id"])):
        key = row["id"]
        order = node("WorkOrder", key, "维修 · " + key[:8], orderState=row["state"],
                     orderReview=review(row, "alarm"))
        alarm = node("Alarm", key, "报警 · " + key[:8], metric=row["metric"],
                     reading=float(row["reading"]), threshold=float(row["threshold_value"]), workOrder=order)
        node("Device", row["device_id"], row["name"], hasAlarm=alarm,
             boundTo=root if row["current_base"] == kb_id else None)

    return graph, more, skipped


def inspect_graph(graph, *, schema=None):
    """Materialize the model's direct-step OWL chains with witnesses, then validate the result."""
    schema, chains = compile_schema(schema) if schema is not None else _rules(MODEL.read_text(encoding="utf-8"))
    model = Graph() + schema
    labels = {key: str(label) for key, label in model.subject_objects(RDFS.label)}
    catalog = []
    for kind in sorted(model.subjects(RDF.type, OWL.Class)):
        fields = []
        for prop in sorted(model.subjects(RDFS.domain, kind)):
            target = model.value(prop, RDFS.range)
            chain = model.value(prop, OWL.propertyChainAxiom)
            fields.append({"name": labels[prop], "target": labels.get(target, str(target).split("#")[-1]),
                           "steps": [labels[p] for p in model.items(chain)] if chain else []})
        catalog.append({"name": labels[kind], "fields": fields})
    proofs = {}
    for relation, steps in chains.items():
        for path in paths(graph, steps):
            proofs.setdefault((path[0], relation, path[-1]), [
                {"from": str(s), "relation": labels[p], "to": str(o)}
                for s, p, o in zip(path, steps, path[1:])
            ])
    for triple in proofs:
        graph.add(triple)
    valid, report, _ = validate(graph, shacl_graph=model, inference="none", advanced=False)
    failures = []
    for result in report.subjects(RDF.type, SH.ValidationResult):
        focus = report.value(result, SH.focusNode)
        field = report.value(result, SH.resultPath)
        reason = report.value(result, SH.sourceConstraintComponent)
        failures.append({"id": str(focus), "field": labels.get(field, "属性组合"),
                         "reason": str(reason).split("#")[-1].removesuffix("ConstraintComponent")})
    if not valid:
        for triple in proofs:
            graph.remove(triple)
        proofs.clear()
    nodes, links = [], []
    for uri, kind in sorted(graph.subject_objects(RDF.type)):
        if kind == KB.BusinessEntity and any(t != kind for t in graph.objects(uri, RDF.type)):
            continue
        props = []
        for prop, obj in sorted(graph.predicate_objects(uri)):
            if prop in (RDF.type, RDFS.label):
                continue
            if isinstance(obj, Literal):
                props.append({"label": labels[prop], "value": str(obj)})
            else:
                links.append({"from": str(uri), "to": str(obj), "relation": labels[prop],
                              "proof": proofs.get((uri, prop, obj), [])})
        nodes.append({"id": str(uri), "label": str(graph.value(uri, RDFS.label)),
                      "kind": labels[kind], "properties": props})
    return {"catalog": catalog, "nodes": nodes, "links": links, "violations": failures, "valid": valid,
            "inferred": len(proofs), "pageSize": PAGE_SIZE}
