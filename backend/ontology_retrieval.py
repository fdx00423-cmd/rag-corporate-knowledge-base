"""Bounded, SQL-authorized evidence paths for the object browser and both RAG pipelines."""
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import logging

from rdflib import RDFS

import business_facts as bf
import ontology
import ontology_search as search
import ontology_store as store
import rag_features
import sources
import temporal_applicability

log = logging.getLogger(__name__)
MAX_BRANCH = search.MAX_BRANCH
MAX_EVIDENCE = search.MAX_HOPS


def is_chain(field):
    if not field:
        return False
    return " → " in field or len(_steps(field)) > 1


def intent(text):
    question = bf.question(text)
    if question and question[1] not in {"保管期限", "归档方"}:
        return question


def live_query(text):
    return bool((intent(text) or search.goal(text)) and rag_features.boolean("KB_ONTOLOGY_RECALL", True))


@dataclass
class Plan:
    subject: str
    field: str
    status: str
    rows: tuple = ()
    predicates: tuple = ()
    automatic: bool = False

    def summary(self):
        return dict(status=self.status, predicates=list(self.predicates), evidence_count=len(self.rows),
                    **({"automatic": True} if self.automatic else {}))

    def marker(self):
        return dict(subject=self.subject, field=self.field, **self.summary(),
                    chunks=[r["chunk_id"] for r in self.rows],
                    statements=[r["link_id"] for r in self.rows])

    def hits(self, cutoff):
        return [dict(chunk_id=r["chunk_id"], excerpt=r["excerpt"], distance=cutoff,
                     metadata=dict(document_id=r["doc_id"], kb_id=r["kb_id"], version=r["version"]),
                     retrieval_kind="ontology_chain" if len(self.predicates) > 1 else "ontology_fact")
                for r in self.rows]

    def edges(self):
        if self.status != "matched" or (len(self.predicates) < 2 and not self.automatic):
            return []
        prefix = self.rows[:len(self.predicates)-1]
        edges = []
        for end in self.rows[len(prefix):]:
            path = (*prefix, end)
            proof = [dict(subject=r["subject"], predicate=r["predicate"], target=r["target"],
                          citation=sources.public_citation(r, i)) for i, r in enumerate(path, 1)]
            label = " → ".join(self.predicates) if self.automatic else self.field
            edges.append(dict(subject=path[0]["subject"], predicate=label, target=end["target"], automatic=self.automatic,
                              origin="inferred", proof=proof,
                              id=sources.digest(store.encode([r["link_id"] for r in path]))))
        return edges


def _source_chain(row, fact):
    passage = ontology.resource("Passage", row["doc_id"], row["version"], row["chunk_id"])
    return ontology.proof(ontology.KB.factDocument, [
        (ontology.resource("BusinessFact", *ontology.fact_key(row, fact)), ontology.KB.factSource, passage),
        (passage, ontology.KB.partOf, ontology.resource("Document", row["doc_id"]))])


def _steps(field):
    if " → " in field:
        steps = tuple(field.split(" → "))
        return steps if len(steps) <= MAX_EVIDENCE and all(steps) else ()
    schema, rules = ontology._rules(ontology.MODEL.read_text(encoding="utf-8"))
    editable = set(ontology.editable_relations().values())
    for relation, chain in rules.items():
        if str(schema.value(relation, RDFS.label)) == field and set(chain) <= editable:
            return tuple(str(schema.value(step, RDFS.label)) for step in chain)
    return (field,)


def _reader(conn, kb_id, scope):
    today = datetime.now(timezone(timedelta(hours=8))).date().isoformat()
    dates = {}

    def outgoing(subject, predicate=""):
        rows = store.candidates(conn, kb_id, scope, exact=subject, predicate=predicate, limit=MAX_BRANCH+1)
        if len(rows) > MAX_BRANCH:
            raise search.Stopped("overflow")
        valid = {}
        for row in rows:
            if not predicate and (row["origin"] != "document" or
                                  row["predicate"] in {"上限", "下限", "异常处理部门", "提交时限"}):
                continue
            doc = row["doc_id"]
            if doc not in dates:
                dates[doc] = temporal_applicability.publication_proof(conn, doc, today, scope=(kb_id,scope))
            validity = dates[doc]
            if validity["blocked"] and validity["reason"] in {
                    "expired_source", "not_yet_effective_source", "superseded_source"}:
                continue
            verified = store.verified_fact(conn, row, whole=True)
            if (not verified or row["origin"] != "document" or validity["blocked"]
                    or validity.get("expense_basis")):
                raise search.Stopped("unverified")
            fact, _ = verified
            if fact.quote != row["excerpt"].strip() or not _source_chain(row, fact):
                raise search.Stopped("unverified")
            valid.setdefault((bf.canonical(fact.predicate), bf.canonical(fact.target), fact.department), row)
        if predicate and rows and not valid:
            raise search.Stopped("inactive")
        return list(valid.values())
    return outgoing


def discover(conn, kb_id, scope, subject, field):
    read = _reader(conn, kb_id, scope)

    def outgoing(node):
        rows = read(node)
        predicates = [bf.canonical(r["predicate"]) for r in rows]
        if len(set(predicates)) != len(predicates):
            raise search.Stopped("conflict")
        return [search.Step(r["subject"], r["predicate"], r["target"], row=r) for r in rows]

    try:
        path = search.find(subject, field, outgoing)
    except search.Stopped as exc:
        return Plan(subject, field, str(exc), automatic=True)
    return Plan(subject, field, "matched", tuple(s.row for s in path), tuple(s.predicate for s in path), True)


def plan(conn, kb_id, scope, subject, field):
    """Require a unique intermediate node. Only ‘需要’ can have several distinct answers."""
    try:
        steps = _steps(field)
    except Exception as exc:
        log.warning("Ontology schema unavailable (%s)", type(exc).__name__)
        steps = ()
    if not steps:
        return Plan(subject, field, "unavailable")
    current, witnesses = subject, []
    read = _reader(conn, kb_id, scope)
    for index, step in enumerate(steps):
        try:
            valid = read(current, step)
        except search.Stopped as exc:
            return Plan(subject, field, str(exc), predicates=steps)
        if not valid:
            status = "incomplete" if witnesses or len(steps)>1 else "absent"
            return Plan(subject, field, status, predicates=steps)
        if len(valid) > 1 and (index < len(steps)-1 or step != "需要"):
            return Plan(subject, field, "conflict", predicates=steps)
        if len(witnesses) + len(valid) > MAX_EVIDENCE:
            return Plan(subject, field, "overflow", predicates=steps)
        witnesses.extend(valid)
        current = witnesses[-1]["target"]
    return Plan(subject, field, "matched", tuple(witnesses), steps)


def for_query(conn, kb_id, scope, query):
    if not live_query(query):
        return None
    question = intent(query)
    if question:
        resolved = plan(conn, kb_id, scope, *question)
    else:
        resolved = discover(conn, kb_id, scope, *search.goal(query))
        if resolved.status == "incomplete":
            return None
    return resolved if resolved.status != "absent" else None


def attach(candidates, resolved):
    if not resolved:
        return candidates
    marker = resolved.marker()
    for item in candidates.values():
        item["_ontology"] = marker
        if item["chunk_id"] in marker["chunks"]:
            item["_ontology_step"] = marker["chunks"].index(item["chunk_id"]) + 1
    return candidates


def path_marker(candidates):
    return next((item["_ontology"] for item in candidates.values() if "_ontology" in item), None)


def prompt_context(candidates):
    marker = path_marker(candidates)
    if not marker or marker["status"] != "matched":
        return {}
    numbers = {item["chunk_id"]:n for n,item in candidates.items()}
    if not all(key in numbers for key in marker["chunks"]):
        return {}
    return {"relation_path": {"predicates":marker["predicates"],
                              "evidence":[numbers[key] for key in marker["chunks"]]},
            "relation_rule":"依次核对关系路径的每份依据，每份选择完整原句。缺失任一步或有冲突时返回空列表。路径仅供定位，不可用作原文。"}


def check_reports(candidates, reports):
    marker = path_marker(candidates)
    if not marker:
        return None
    if marker["status"] != "matched":
        return marker["status"]
    required = set(marker["chunks"])
    texts = {item["chunk_id"]:item["excerpt"].strip() for item in candidates.values()}
    used = set()
    for report in reports:
        if report["valid"]:
            for key in report["chunk_ids"]:
                if key not in required or texts.get(key) != report["quote"].strip():
                    return "mismatch"
                used.add(key)
    return "complete" if required == used else "incomplete"


def recheck(conn, kb_id, scope, candidates, reports):
    marker = path_marker(candidates)
    if not marker:
        return None
    status = check_reports(candidates, reports)
    if status != "complete":
        return status
    # A newly published competing source can invalidate a still-readable original.
    planner = discover if marker.get("automatic") else plan
    current = planner(conn, kb_id, scope, marker["subject"], marker["field"])
    return None if current.marker() == marker else "changed"
