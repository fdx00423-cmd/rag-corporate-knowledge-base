"""On-demand audit of the live model, verified document relations and in-flight tasks."""
from collections import defaultdict
import json

from fastapi import HTTPException

import access
import business_decisions as decisions
from business_facts import canonical
from decision_engine import Source
import ontology
import ontology_conflicts
import ontology_domains as domains
import ontology_processes
import ontology_retrieval as retrieval
import ontology_store as store
import ontology_versions as versions

MAX_TASKS = 100
MAX_LINKS = 120


def _replacement(conn, kb, scope, old):
    """Propose only an unambiguous unchanged passage in a newer edition of the same document."""
    allowed, args = access.predicate(scope)
    rows = list(conn.execute(f"""SELECT d.version,c.chunk_id FROM documents d JOIN document_chunks c
        ON c.document_id=d.id AND c.version=d.version
        WHERE d.kb_id=? AND d.id=? AND d.version>? AND {allowed} AND c.digest=?
        ORDER BY c.chunk_id LIMIT 2""", (kb, old.document_id, old.version, *args, old.digest)))
    if len(rows) == 1:
        binding = Source(document_id=old.document_id, digest=old.digest, **dict(rows[0]))
        items = domains.evidence(conn, kb, scope, source=binding)["items"]
        if items:
            return items[0]


def _relations(conn, kb, scope, domain, issue, page):
    groups = defaultdict(dict)

    def add(subject, predicate, target, origin):
        if predicate != "需要":
            groups[canonical(subject), predicate].setdefault(canonical(target), f"{origin} · {target}")

    for edge in domains.edges(kb, domain):
        if edge["predicate"] != "类型":
            add(edge["subject"], edge["predicate"], edge["target"], "模型")
    for row in ontology.manual_links(conn, kb):
        add(row["subject"], row["predicate"], row["target"], "手工")
    rows = store.candidates(conn, kb, scope, limit=MAX_LINKS + 1, offset=(page-1)*MAX_LINKS)
    if len(rows) > MAX_LINKS:
        issue("partial", "文档关系", f"本页已抽查 {MAX_LINKS} 条候选，请继续检查下一页。", "warning")
    seen = set()
    for row in rows[:MAX_LINKS]:
        key = row["subject"], row["predicate"]
        if key in seen or row["origin"] != "document" or key[1] in {"上限", "下限", "异常处理部门", "需要"}:
            continue
        seen.add(key)
        plan = retrieval.plan(conn, kb, scope, *key)
        if plan.status == "matched" and len(plan.predicates) == 1:
            add(*key, plan.rows[0]["target"], "文档")
        elif plan.status == "conflict":
            issue("multiple", " · ".join(key), "有效文档给出了不同结果，请核对版本及适用范围。")
        elif plan.status == "unverified":
            issue("unverified", " · ".join(key), f"「{row['filename']}」等候选中有原文未通过独立段落核验。请核对上下文和索引。", "warning")
        elif plan.status in {"overflow", "unavailable"}:
            issue("partial", " · ".join(key), "关系无法完整核验，请检查原文、索引与候选数量。", "warning")
    for (name, field), targets in groups.items():
        if len(targets) > 1:
            issue("multiple", f"{name} · {field}", "发现多个目标，请核实是否允许多值。"
                  + " / ".join(list(targets.values())[:5]), "warning")
    return min(MAX_LINKS, len(rows)), len(rows) > MAX_LINKS


def scan(conn, kb, scope, page=1):
    revision, domain = domains.load(conn, kb)
    analysis = ontology_conflicts.analyze(domain)
    issues, repairs = [], []

    def issue(kind, subject, message, level="error", **extra):
        issues.append(dict(kind=kind, subject=subject, message=message, level=level, **extra))

    flows, outdated, _ = ontology_processes.load(conn, kb, scope)
    for name in outdated:
        issue("source", name, "流程依据或版本已变化，已暂停核对及提交，请重新审核。")
    tracked = {m.department for _,m,_ in flows if m.department}
    for name in sorted(tracked):
        if name not in domain.objects or domain.objects[name].type != "组织部门":
            issue("path", name, "流程对应的组织部门对象缺失，请核查空间模型。")
    impacts = versions.impacts(conn, kb, revision, domain, verify=True)
    affected = {rule for change in impacts for rule in change["rules"]}
    for change in impacts:
        issue("origin", change["filename"], f"对象来源 v{change['version']} 已变化，请重新核对关联定义。",
              impact=change)
    for conflict in analysis["conflicts"]:
        issue("conflict", conflict["subject"], f"优先级 {conflict['priority']} 的规则「"
              + "」「".join(conflict["rules"]) + "」同时生效，请修改条件或优先级。", inputs=conflict["inputs"])
    for name in analysis["partial"]:
        issue("partial", name, "同级冲突试算未覆盖全部组合，请检查字段比较和边界值。", "warning")
    for name, table in domain.decisions.items():
        if not domains.evidence(conn, kb, scope, source=table.source)["items"]:
            candidate = _replacement(conn, kb, scope, table.source)
            message = "制度原文已换版、失效或无法核验。"
            if candidate:
                repairs.append(dict(subject=name, old_version=table.source.version, source=candidate))
                message += "在同一文件中找到唯一相同段落，可载入编辑器复核。"
            else:
                message += "请人工核对适用范围并重新绑定。"
            issue("source", name, message)
    for name, chain in domain.paths.items():
        missing = []
        for obj, entity in domain.objects.items():
            if entity.type != chain.start:
                continue
            cursor = obj
            for step in chain.steps:
                cursor = domain.objects[cursor].values.get(step)
                if cursor is None:
                    missing.append(obj)
                    break
        if missing:
            issue("path", name, f"{len(missing)} 个对象缺少中间关系，请核实是否应补充。"
                  + "、".join(missing[:6]), "warning")
    try:
        rules = decisions.catalog(conn, kb, scope, domain, impacts=impacts)
    except HTTPException as exc:
        if exc.status_code != 409:
            raise
        rules = None
        issue("partial", "制度目录与未结任务", exc.detail)
    checked, more_tasks = 0, False
    if rules is not None:
        for rule in rules:
            if rule["blocked"] and not (rule.get("kind") == "table" and not rule.get("document_id")):
                issue("rule", rule["subject"], rule["blocked"])
        tasks = conn.execute("""SELECT snapshot FROM ontology_tasks
            WHERE kb_id=? AND state IN ('assigned','submitted','returned')
            ORDER BY updated_at,id LIMIT ? OFFSET ?""", (kb, MAX_TASKS + 1, (page-1)*MAX_TASKS))
        for task in tasks:
            if checked == MAX_TASKS:
                more_tasks = True
                issue("partial", "未结任务", f"本页已核查 {MAX_TASKS} 条任务，请继续检查下一页。", "warning")
                break
            checked += 1
            plan = json.loads(task["snapshot"])
            payload = decisions.Decision(**{k: plan[k] for k in decisions.Decision.model_fields if k in plan})
            try:
                current = decisions.assess(domain, rules, payload)
            except HTTPException:
                current = None
            if current != plan or plan["subject"] in affected:
                issue("task", plan["case_ref"], f"「{plan['subject']}」的执行依据或权限已变化，请在执行记录中复核。")
    links, more_links = _relations(conn, kb, scope, domain, issue, page)
    issues.sort(key=lambda i: i["level"] != "error")
    return dict(revision=revision, page=page, more=more_links or more_tasks,
                processes=len(flows), steps=sum(len(m.steps) for _,m,_ in flows),
                process_rules=sum(len(s.rules) for _,m,_ in flows for s in m.steps),
                objects=len(domain.objects), tables=len(domain.decisions), tasks=checked,
                checked=analysis["checked"], links=links, issues=issues, repairs=repairs)
