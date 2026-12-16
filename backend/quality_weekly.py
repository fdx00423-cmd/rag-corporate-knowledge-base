"""Completed calendar weeks in Beijing time. Store aggregates only."""
from collections import Counter
from datetime import date, datetime, time, timedelta, timezone
import json

import access
import db
import gaps

BEIJING = timezone(timedelta(hours=8))
WEEK = timedelta(days=7)


def boundary(day):
    local = datetime.combine(day, time.min, BEIJING)
    return local.astimezone(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def evaluation_counts(conn, start, end):
    outcomes = conn.execute("""SELECT json_extract(e.result,'$.failure_reasons') AS reasons
        FROM evaluation_results e JOIN evaluation_runs r ON r.run_id=e.run_id
        WHERE r.run_at>=? AND r.run_at<?""", (start, end))
    passed = evaluated = 0
    for row in outcomes:
        if row["reasons"] is not None:
            evaluated += 1
            passed += not json.loads(row["reasons"])
    return passed, evaluated


def recommendations(conn, previous, start, end, passed, evaluated):
    items = []
    previous_passed, previous_total = evaluation_counts(conn, previous, start)
    if evaluated and previous_total and passed * previous_total < previous_passed * evaluated:
        items.append(dict(kind="decline", title="评估通过率下降",
                          evidence=f"上周 {previous_passed}/{previous_total}（{previous_passed/previous_total:.1%}），本周 {passed}/{evaluated}（{passed/evaluated:.1%}）",
                          action="对比两周未通过样本，先复测从通过转为失败的原题。"))

    scope = access.Scope("admin")
    permitted, params = access.knowledge_predicate(scope)
    private_counts = []
    for row in conn.execute(f"""SELECT g.id,g.rule_version,g.topic,COUNT(*) AS hits FROM gap_occurrences o
            JOIN knowledge_gaps g ON g.id=o.gap_id JOIN conversations c ON c.id=o.conversation_id
            JOIN knowledge_bases k ON k.id=c.kb_id WHERE k.deleting=0 AND {permitted}
            AND o.first_seen>=? AND o.first_seen<? GROUP BY g.id,g.rule_version,g.topic
            HAVING COUNT(*)>=3 ORDER BY hits DESC,g.id""", (*params, start, end)):
        if row["rule_version"] in (gaps.DEPARTMENT_RULE, gaps.ARCHIVED_RULE):
            private_counts.append(row["hits"])
        else:
            items.append(dict(kind="frequent", title="高频问题 · "+gaps.redact(row["topic"]),
                              evidence=f"本周同一缺口出现 {row['hits']} 次",
                              action="核对已有条款，补齐缺失内容后复测该缺口的原题。"))
    if private_counts:
        items.append(dict(kind="frequent", title="部门内高频问题",
                          evidence=f"本周 {len(private_counts)} 类部门问题各出现至少 3 次，合计 {sum(private_counts)} 次",
                          action="请各部门管理员在本部门知识缺口中按频次核对并补充依据。"))

    # Count a new case or a return to repair, never an ordinary reassignment.
    repairs = Counter()
    for row in conn.execute(f"""SELECT s.citations,c.kb_id FROM evaluation_remediation_events e
            LEFT JOIN evaluation_remediation_events prior ON prior.sample_id=e.sample_id AND prior.revision=e.revision-1
            JOIN evaluation_samples s ON s.id=e.sample_id JOIN badcases b ON b.id=s.badcase_id
            JOIN conversations c ON c.id=b.conversation_id JOIN knowledge_bases k ON k.id=c.kb_id
            WHERE k.deleting=0 AND {permitted} AND e.created_at>=? AND e.created_at<?
            AND ((e.stage='dispatch' AND (e.revision=1 OR prior.stage IN ('closed','retired')))
              OR (e.stage='assigned' AND prior.stage IN ('submitted','review')))""", (*params, start, end)):
        repairs.update({(row["kb_id"], ref["document_id"]) for ref in json.loads(row["citations"])})
    visible, args = access.predicate(scope)
    for (book, doc), count in sorted(repairs.items(), key=lambda pair: (-pair[1], pair[0])):
        if count < 2:
            break
        source = conn.execute(f"SELECT d.filename FROM documents d WHERE d.id=? AND d.kb_id=? AND {visible}",
                              (doc, book, *args)).fetchone()
        if source:
            items.append(dict(kind="repair", title="反复整改 · "+gaps.redact(source["filename"]),
                              evidence=f"本周引用该制度的样本新开或退回整改共 {count} 次",
                              action="对照当前制度版本核查引用条款，集中修正后逐题复测并独立验收。"))
    return items


def summarize(conn, monday):
    start, end = boundary(monday), boundary(monday + WEEK)
    new_gaps = conn.execute("""SELECT COUNT(*) FROM (
        SELECT gap_id FROM gap_occurrences GROUP BY gap_id
        HAVING MIN(first_seen)>=? AND MIN(first_seen)<?) new_gaps""", (start, end)).fetchone()[0]
    repeated = conn.execute("""SELECT COUNT(*) FROM (
        SELECT gap_id FROM gap_occurrences WHERE first_seen>=? AND first_seen<?
        GROUP BY gap_id HAVING COUNT(*)>1) repeated""", (start, end)).fetchone()[0]

    # Each case counts once, using its last event before the end of the week.
    stages = Counter(row["stage"] for row in conn.execute("""
        SELECT e.stage FROM evaluation_remediation_events e
        JOIN (SELECT sample_id,MAX(revision) AS revision FROM evaluation_remediation_events
              WHERE created_at<? GROUP BY sample_id) last_event
        ON last_event.sample_id=e.sample_id AND last_event.revision=e.revision
        WHERE e.stage<>'retired' AND (e.stage<>'closed' OR e.created_at>=?)""", (end, start)))
    passed, evaluated = evaluation_counts(conn, start, end)
    suggestions = recommendations(conn, boundary(monday - WEEK), start, end, passed, evaluated)

    overdue = set()
    for alert in conn.execute("""SELECT kind,source_id,due,created_at FROM closure_alerts
        WHERE created_at>=? AND created_at<? AND level IN ('overdue','escalated')""", (start, end)):
        try:
            due = float(alert["due"])
        except (TypeError, ValueError):
            continue
        if due <= datetime.fromisoformat(alert["created_at"].replace("Z", "+00:00")).timestamp():
            overdue.add((alert["kind"], alert["source_id"]))
    return {"week_start": monday.isoformat(), "week_end": (monday + WEEK - timedelta(days=1)).isoformat(),
            "suggestions": suggestions, "new_gaps": new_gaps, "repeated": repeated, "closed": stages["closed"], "tasks": sum(stages.values()),
            "passed": passed, "evaluated": evaluated, "overdue": len(overdue),
            "overdue_by_kind": dict(Counter(kind for kind, _ in sorted(overdue)))}


def generate(now=None):
    today = (now or datetime.now(BEIJING)).astimezone(BEIJING).date()
    last_week = today - timedelta(days=today.weekday()) - WEEK
    with db.connect() as conn:
        latest = conn.execute("SELECT MAX(week_start) FROM quality_weekly_reports").fetchone()[0]
    monday = date.fromisoformat(latest) + WEEK if latest else last_week
    while monday <= last_week:
        with db.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            if not conn.execute("SELECT 1 FROM quality_weekly_reports WHERE week_start=?", (monday.isoformat(),)).fetchone():
                report = summarize(conn, monday)
                conn.execute("INSERT INTO quality_weekly_reports(week_start,generated_at,report) VALUES(?,?,?)",
                             (monday.isoformat(), gaps.timestamp(), json.dumps(report, ensure_ascii=False)))
        monday += WEEK
