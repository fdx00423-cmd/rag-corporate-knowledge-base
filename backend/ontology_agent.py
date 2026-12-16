"""Read-only planner for a single space and a single SQL snapshot."""
from functools import cached_property
import re
from typing import Annotated

from fastapi import HTTPException
from pydantic import Field

import access
import org_policy
import business_decisions as decisions
import business_facts as facts
from decision_engine import Strict, Name
import ontology_domains as domains
import ontology_processes as processes
import ontology_retrieval as retrieval
import ontology_search as search
import sources


class Goal(Strict):
    text: str = Field(min_length=1, max_length=512, pattern=r"\S")
    inputs: dict[Name, bool | Annotated[str, Field(min_length=1, max_length=120)]] = Field(
        default_factory=dict, max_length=24)


class Request(Goal):
    kb_id: str = Field(min_length=1, max_length=128)


class Comparison(Strict):
    kb_id: str = Field(min_length=1, max_length=128)
    goals: list[Goal] = Field(min_length=2, max_length=4)


STOP = {
    "absent": "没有找到可核验的关联，请检查对象或关系名称。",
    "incomplete": "关系链不完整，请补充中间对象或指定路径。",
    "ambiguous": "有多条同样短的路径，请用 → 指定中间关系。",
    "conflict": "可见依据的结论不一致，请先核对来源。",
    "overflow": "超出追溯范围，请缩短路径或指定中间关系。",
    "inactive": "制度当前不适用，请核对生效日期。",
    "unverified": "无法核验原文，请检查文档版本和索引。",
    "unavailable": "无法读取关系定义，请联系管理员。",
    "unsupported": "请使用对象和关系提问，或输入完整的决策表名称。",
}


def stopped(status, steps, message=None):
    return dict(status=status, message=message or STOP[status], steps=steps, answers=[], evidence=[])


def _missing(node):
    if node["result"] is not None:
        return
    if "children" in node:
        for child in node["children"]:
            yield from _missing(child)
    else:
        if node["actual"] is None:
            yield node["field"]
        if node["other"] and node["expected"] == [None]:
            yield node["other"]


def _questions(plan):
    """Ask only about fields that can still affect the winning priority."""
    missing = list(plan["missing"])
    scope = plan.get("scope_trace")
    if scope and scope["result"] is None:
        missing.extend(_missing(scope))
    else:
        top = max((r["priority"] for r in plan["trace"] if r["name"] in plan["matched"]), default=-1)
        for rule in plan["trace"]:
            if rule["priority"] >= top:
                missing.extend(_missing(rule["condition"]))
    return list(dict.fromkeys(k if k.split(".")[0] in plan["inputs"] else k.split(".")[0] for k in missing))


def _value(domain, spec, raw):
    if not isinstance(raw, str):
        return raw
    if spec.kind == "boolean":
        return {"是": True, "否": False, "true": True, "false": False}.get(raw, raw)
    if spec.unit:
        return raw.removesuffix(spec.unit).strip()
    if spec.kind == "ref":
        return next((name for name, obj in domain.objects.items() if obj.type == spec.to
                     and any(facts.canonical(n) == facts.canonical(raw) for n in [name, *obj.aliases])), raw)
    return raw


class Session:
    """Never share cached tools across transactions, users or bases."""
    def __init__(self, conn, kb, scope, manual, compare):
        self.conn, self.kb, self.scope = conn, kb, scope
        self.revision, self.domain = domains.load(conn, kb)
        self._manual, self._compare = manual, compare

    @cached_property
    def manual(self):
        return self._manual()

    @cached_property
    def catalog(self):
        return decisions.catalog(self.conn, self.kb, self.scope, self.domain)

    @cached_property
    def model_edges(self):
        return {(e["subject"], e["predicate"]): e for e in domains.edges(self.kb, self.domain)}

    def _explicit_path(self, subject, field):
        """Follow each named step in the same model. Never jump from a scalar into another object."""
        node = next((n for n, obj in self.domain.objects.items()
                     if any(facts.canonical(s) == facts.canonical(subject) for s in [n, *obj.aliases])), None)
        proof = []
        scalar = False
        for label in field.split(" → "):
            if not node or scalar:
                return None
            pair = domains.question(self.domain, f"{node} → {label}")
            edge = self.model_edges.get(pair)
            if not edge or edge["subject"] != node:
                return None
            proof.extend(edge.get("proof") or [edge])
            if len(proof) > search.MAX_HOPS:
                raise search.Stopped("overflow")
            node, scalar = edge["target"], edge.get("scalar", False)
        return dict(proof=proof, target=node, scalar=scalar)

    @cached_property
    def can_model(self):
        if self.scope == "admin":
            return True
        if self.scope in access.DEPARTMENT_ROLES:
            try:
                org_policy.model_scope(self.conn, self.kb, self.scope)
                return True
            except HTTPException:
                pass
        return False

    def run(self, goal):
        text = goal.text.strip()
        parts = re.split(r"\s*[,，;；\n]\s*", text)
        steps = []
        try:
            if self.can_model:
                table = self._intent(parts)
                if table:
                    return self._table(table, goal.inputs, steps)
            if goal.inputs:
                return stopped("invalid", steps, "业务字段必须与完整决策表名称一起提交。")
            measure = facts.measurement(text)
            if measure:
                return self._limit(measure, steps)
            if len(text) > 120:
                return stopped("unsupported", steps)
            hits = processes.lookup(self.conn, self.kb, self.scope, text)
            if hits:
                answers = [edge["target"] for edge in hits]
                return dict(status="answered", message="演示流程 · " + "、".join(answers),
                            answers=answers, steps=["核对当前可见文档、版本、适用范围和原文"],
                            proof=[dict(subject=e["subject"], predicate=e["predicate"], target=e["target"],
                                        origin="业务流程", number=i) for i,e in enumerate(hits, 1)],
                            evidence=[e["citation"] for e in hits])
            return self._relation(text, steps)
        except search.Stopped as exc:
            return stopped(str(exc), steps)
        except HTTPException as exc:
            if exc.status_code not in (409, 422):
                raise
            return stopped("invalid" if exc.status_code == 422 else "blocked", steps, exc.detail)

    def _intent(self, parts):
        """Consume the entire question. Unknown qualifiers must not silently disappear."""
        if parts[0] in self.domain.decisions:
            return parts
        match = re.fullmatch(r"(?:请)?(?:帮我)?(?:判断|核对|试算)\s*(.*)", parts[0])
        if not match:
            return None
        name = match[1].rstrip("：: ")
        if name in self.domain.decisions:
            return [name, *parts[1:]]
        if name or len(parts) < 2:
            return None
        matches = [label for label, table in self.domain.decisions.items()
                   if all(any(pair.startswith(key) for key in table.inputs) for pair in parts[1:])]
        if len(matches) != 1:
            raise HTTPException(422, "条件无法唯一匹配决策表，请填写完整表名并核对字段。")
        return [matches[0], *parts[1:]]

    def compare(self, goals):
        groups = [self.run(goal) for goal in goals]
        return dict(revision=self.revision, results=groups,
                    departments=sorted({g["department"] for g in groups if g["status"] == "review"}),
                    unresolved=[i for i, g in enumerate(groups, 1)
                                if g["status"] not in {"review","exempt","unmatched","outside","within","breach","answered"}])

    def _table(self, parts, inputs, steps):
        name = parts[0]
        table = self.domain.decisions[name]
        steps.append(f"匹配决策表「{name}」")
        choice = next(r for r in self.catalog if r.get("kind") == "table" and r["subject"] == name)
        if choice["blocked"]:
            return stopped("blocked", steps, choice["blocked"])
        steps.append(f"核验 {choice['filename']} v{choice['version']} 和{table.department}处理权限")
        values = inputs.copy()
        for pair in parts[1:]:
            field = next((key for key in sorted(table.inputs, key=len, reverse=True)
                          if pair.startswith(key)), None)
            if not field:
                return stopped("invalid", steps, "包含未声明的输入字段，请核对决策表。")
            tail = pair[len(field):].strip()
            if table.inputs[field].kind == "boolean" and tail in {"是","否"}:
                value = tail
            else:
                pair_match = re.fullmatch(r"(?:=|＝|是|为|：|:)\s*(.+)", tail)
                value = pair_match[1].strip() if pair_match else ""
            if not value or field in values:
                return stopped("invalid", steps, "每个条件只填写一次，使用 字段=值，多个条件用逗号隔开。")
            values[field] = value
        if not values.keys() <= table.inputs.keys():
            return stopped("invalid", steps, "包含未声明的输入字段，请核对决策表。")
        bindings = []
        for field, raw in values.items():
            spec = table.inputs[field]
            # Subgoals can supply only typed links from the published model.
            if spec.kind == "ref" and isinstance(raw, str) and raw.startswith("追溯"):
                goal = search.goal(raw)
                if not goal:
                    return stopped("invalid", steps, "引用追溯请填写「追溯对象的关系」。")
                edge = search.model_path(self.kb, self.domain, *goal)
                if not edge or edge["scalar"]:
                    return stopped("incomplete", steps)
                raw = edge["target"]
                bindings.extend(edge["proof"])
                steps.append(f"沿模型追溯 {field}，得到 {raw}")
            values[field] = _value(self.domain, spec, raw)
        request = decisions.Decision(kb_id=self.kb, rule_id=choice["rule_id"], case_ref="agent", inputs=values)
        plan = decisions.assess(self.domain, self.catalog, request)
        steps.append(f"检查适用范围和 {len(table.rules)} 条规则，按优先级判断")
        ask = _questions(plan) if plan["status"] == "unknown" else []
        return dict(status=plan["status"], message=plan["outcome"], steps=steps, answers=[],
                    subject=name, department=table.department, ask=ask, proof=bindings,
                    rule_id=choice["rule_id"],
                    decision={k: plan[k] for k in ("inputs", "scope_trace", "trace", "matched", "missing") if k in plan},
                    evidence=[{k: choice[k] for k in ("filename", "document_id", "version", "location", "quote")}])

    def _limit(self, measure, steps):
        name, actual, unit, _ = measure
        steps.append(f"查找「{name}」当前适用的同单位限值")
        result = self._compare(self.conn, self.kb, self.scope, measure)
        if not result["links"]:
            return stopped("blocked", steps, result["warning"])
        if self.can_model:
            for rule in self.catalog:
                if facts.canonical(rule["subject"]) == facts.canonical(name) and rule["blocked"]:
                    return stopped("blocked", steps, rule["blocked"])
        steps.append(f"将 {actual}{unit} 与核验通过的限值逐项比较")
        lines, evidence = [], []
        breach = False
        for edge in result["links"]:
            check = edge["comparison"]
            breach |= check["breach"]
            lines.append(f"{edge['predicate']} {edge['target']} · {check['outcome']}，差额 {check['difference']}{unit}")
            evidence.append(edge["citation"])
        return dict(status="breach" if breach else "within", message="。".join(lines),
                    steps=steps, evidence=evidence, answers=[], subject=name)

    def _relation(self, text, steps):
        structured = domains.question(self.domain, text)
        explicit = facts.question(text)
        goal = search.goal(text)
        if not (structured or explicit or goal):
            return stopped("unsupported", steps)
        subject, field = structured or explicit or goal
        if field in {"保管期限", "归档方"}:
            return stopped("unsupported", steps)
        steps.append(f"识别对象「{subject}」与关系「{field}」")
        groups, proof, evidence = [], [], []
        if structured:
            match = self.model_edges.get(structured)
            if match is None:
                return stopped("incomplete", steps)
        elif explicit and (" → " in field or not goal):
            match = self._explicit_path(subject, field)
        elif goal and not (explicit and retrieval.is_chain(field)):
            try:
                match = search.model_path(self.kb, self.domain, subject, field)
            except search.Stopped as exc:
                if str(exc) not in {"incomplete", "absent"}:
                    raise
                match = None
        else:
            match = None
        if match:
            chain = match.get("proof") or [match]
            proof.extend(dict(subject=e["subject"], predicate=e["predicate"], target=e["target"],
                              origin="空间模型") for e in chain)
            groups.append({match["target"]})
            steps.append(f"空间模型 v{self.revision} · {len(chain)} 步")
        manual = [e for e in self.manual if facts.canonical(e["subject"]) == facts.canonical(subject)
                  and e["predicate"] == field]
        if manual:
            groups.append({e["target"] for e in manual})
            for edge in manual:
                proof.extend(dict(subject=e["subject"], predicate=e["predicate"], target=e["target"],
                                  origin="手工关系") for e in (edge.get("proof") or [edge]))
            steps.append("核对手工发布的关系")
        steps.append("独立核验可读文档的关系和时效")
        args = (self.conn, self.kb, self.scope, subject, field)
        doc = retrieval.plan(*args)
        if doc.status == "absent" and goal and not structured and not retrieval.is_chain(field):
            steps.append("未找到直接关系，逐层查找唯一最短路径")
            doc = retrieval.discover(*args)
        if doc.status == "matched":
            groups.append({r["target"] for r in doc.rows[len(doc.predicates)-1:]})
            for i, row in enumerate(doc.rows, 1):
                proof.append(dict(subject=row["subject"], predicate=row["predicate"], target=row["target"],
                                  origin="文档", number=i))
                evidence.append(sources.public_citation(row, i))
        elif doc.status not in {"absent", "incomplete", "inactive"} or not groups:
            return stopped(doc.status, steps)
        canonical = [{facts.canonical(x) for x in group} for group in groups]
        if any(g != canonical[0] for g in canonical) or (len(canonical[0]) > 1 and field.split(" → ")[-1] != "需要"):
            return stopped("conflict", steps)
        answers = sorted(groups[0])
        steps.append("核对各条可用路径的结论")
        return dict(status="answered", message="、".join(answers), answers=answers, steps=steps,
                    proof=proof, evidence=evidence)
