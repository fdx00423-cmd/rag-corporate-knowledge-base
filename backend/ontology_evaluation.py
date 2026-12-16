"""Replay real inputs through the read-only planner. Never infer labels from prior outputs."""
import json
from typing import Annotated, Literal
from uuid import uuid4

from fastapi import HTTPException
from pydantic import Field, model_validator

import db
from decision_engine import Strict
from gaps import timestamp
import ontology_agent as agent
import ontology_domains as domains
from ontology_store import encode
import sources

Text = Annotated[str, Field(min_length=1, max_length=256, pattern=r"\S")]
MAX_CASES = 30
RESOLVED = {"answered", "review", "exempt", "outside", "unmatched", "breach", "within"}


class Expected(Strict):
    status: Literal["answered", "review", "exempt", "outside", "unmatched", "breach", "within",
                    "unknown", "conflict", "ambiguous", "absent", "incomplete", "inactive"]
    answers: list[Text] = Field(default_factory=list, max_length=16)
    documents: list[Text] | None = Field(default=None, max_length=8)

    @model_validator(mode="after")
    def check(self):
        if bool(self.answers) != (self.status == "answered"):
            raise ValueError("关系题须填写目标答案，其他题使用状态判定")
        return self


class Case(agent.Goal):
    id: str = Field(min_length=1, max_length=64, pattern=r"\S")
    expected: Expected | None = None


class Suite(Strict):
    kb_id: str = Field(min_length=1, max_length=128)
    name: str = Field(min_length=1, max_length=80, pattern=r"\S")
    view: Literal["admin", "employee"] = "admin"
    department: str | None = Field(default=None, min_length=1, max_length=128)
    cases: list[Case] = Field(min_length=1, max_length=MAX_CASES)

    @model_validator(mode="after")
    def check(self):
        if self.view == "admin" and self.department:
            raise ValueError("总管理员视角不能指定部门")
        if len({c.id.strip() for c in self.cases}) != len(self.cases):
            raise ValueError("题号重复")
        if len(encode(self.model_dump()).encode()) > 131072:
            raise ValueError("题集超过 128 KiB")
        return self


def samples(conn, kb):
    """Expose only business inputs to an administrator, without task IDs, notes or actors."""
    cases = []
    rows = conn.execute("""SELECT snapshot FROM ontology_tasks WHERE kb_id=? AND state='closed'
                           ORDER BY updated_at DESC,id LIMIT ?""", (kb, MAX_CASES))
    for i, row in enumerate(rows, 1):
        plan = json.loads(row["snapshot"])
        item = dict(id=f"历史-{i}", text=plan["subject"])
        if plan.get("kind") == "table":
            item["inputs"] = {k: str(v) + plan["fields"][k]["unit"] if plan["fields"][k].get("unit") else v
                              for k, v in plan["inputs"].items()}
        else:
            question = "超标吗" if plan["bound"] == "上限" else "够吗"
            item["text"] += f"实际为{plan['actual']}{plan['unit']}{question}？"
        cases.append(item)
    return dict(cases=cases)


def replay(session, suite):
    rows = []
    for case in suite.cases:
        answer = session.run(case)
        status, expected = answer["status"], case.expected
        documents = sorted({e["filename"] for e in answer["evidence"]})
        mismatch = []
        if expected:
            if expected.status != status:
                mismatch.append("结论状态")
            if set(expected.answers) != set(answer["answers"]):
                mismatch.append("关系答案")
            if expected.documents is not None and set(expected.documents) != set(documents):
                mismatch.append("依据文件")
        # Preserve diagnostics and evidence identity, never the full passages, live tokens or traces.
        evidence = [dict(document_id=e["document_id"], version=e["version"], filename=e["filename"],
                         digest=sources.digest(e.get("quote", e.get("excerpt", "")))) for e in answer["evidence"]]
        rows.append(dict(id=case.id, status=status, message=answer["message"], answers=answer["answers"],
                         evidence=evidence, mismatch=mismatch, passed=not mismatch if expected else None,
                         matched=answer.get("decision", {}).get("matched", [])))
    return rows


def metrics(suite, rows):
    """Unlabelled samples never supply accuracy labels. Unknown outcomes are not negative decisions."""
    positive, negative = {"review", "breach"}, {"unmatched", "within", "outside", "exempt"}
    stats = dict(labelled=0, correct=0, evidence_expected=0, evidence_exact=0,
                 false_positive=0, false_negative=0, positives=0, negatives=0, undecided=0)
    for case, row in zip(suite.cases, rows, strict=True):
        if not case.expected:
            continue
        expected, actual = case.expected.status, row["status"]
        stats["labelled"] += 1
        stats["correct"] += int(expected == actual and "关系答案" not in row["mismatch"])
        if case.expected.documents is not None:
            stats["evidence_expected"] += 1
            stats["evidence_exact"] += int("依据文件" not in row["mismatch"])
        if expected in positive | negative:
            stats["positives" if expected in positive else "negatives"] += 1
            if actual not in positive | negative:
                stats["undecided"] += 1
            elif expected in positive and actual in negative:
                stats["false_negative"] += 1
            elif expected in negative and actual in positive:
                stats["false_positive"] += 1
    return stats


def save(conn, actor, suite, revision, rows):
    kb = suite.kb_id
    if domains.load(conn, kb)[0] != revision:
        raise HTTPException(409, "评测期间模型已更新，请重跑。")
    data = suite.model_dump(exclude_defaults=True, exclude={"kb_id"})
    digest = sources.digest(encode({k: v for k, v in data.items() if k != "name"}))
    department = actor.get("department") if actor.get("role") in ("department_manager","department_admin") else None
    if department:
        digest = sources.digest(encode([department,digest]))
    last = conn.execute("""SELECT id,report FROM ontology_evaluations WHERE kb_id=? AND suite_hash=?
                           ORDER BY created_at DESC,id DESC LIMIT 1""", (kb, digest)).fetchone()
    if last:
        previous = {r["id"]: r for r in json.loads(last["report"])["results"]}
        for row in rows:
            old = previous[row["id"]]
            row["changed"] = any(row[k] != old[k] for k in ("status", "answers", "matched", "evidence"))
            row["regressed"] = old["passed"] is True and row["passed"] is False
    summary = dict(name=suite.name, total=len(rows), scored=sum(r["passed"] is not None for r in rows),
                   passed=sum(r["passed"] is True for r in rows), resolved=sum(r["status"] in RESOLVED for r in rows),
                   changed=sum(bool(r.get("changed")) for r in rows),
                   regressions=sum(bool(r.get("regressed")) for r in rows))
    key, now = uuid4().hex, timestamp()
    report = dict(id=key, created_at=now, revision=revision, suite_hash=digest, summary=summary, suite=data,
                  results=rows, metrics=metrics(suite, rows), previous=last["id"] if last else None)
    conn.execute("""INSERT INTO ontology_evaluations(id,kb_id,suite_hash,revision,created_at,summary,report)
                    VALUES(?,?,?,?,?,?,?)""", (key, kb, digest, revision, now, encode(summary), encode(report)))
    if department:
        conn.execute("INSERT INTO org_evaluations(evaluation_id,department) VALUES(?,?)",(key,department))
    db.audit(conn, actor["username"], "运行业务评测", key, reason_code="ontology_evaluate")
    return report


def history(conn, kb, offset, department=None):
    rows = list(conn.execute("""SELECT id,revision,created_at,summary FROM ontology_evaluations WHERE kb_id=?
        AND (? IS NULL OR id IN (SELECT evaluation_id FROM org_evaluations WHERE department=?))
        ORDER BY created_at DESC,id DESC LIMIT 11 OFFSET ?""", (kb, department, department, offset)))
    return dict(items=[{**dict(r), "summary": json.loads(r["summary"])} for r in rows[:10]], more=len(rows) > 10)


def detail(conn, kb, key, department=None):
    row = conn.execute("""SELECT report FROM ontology_evaluations WHERE kb_id=? AND id=?
        AND (? IS NULL OR id IN (SELECT evaluation_id FROM org_evaluations WHERE department=?))""",
        (kb, key, department, department)).fetchone()
    if not row:
        raise HTTPException(404, "本空间没有该评测记录")
    return json.loads(row["report"])
