import csv
import hashlib
import io
import json
import os
import re
import unicodedata
from collections import Counter, defaultdict
from itertools import groupby
from datetime import datetime, timezone

from typing import Literal

from fastapi import HTTPException
from pydantic import BaseModel, Field

import access
import citations
import confidence
import db
import gap_revalidation


class GapUpdate(BaseModel):
    action: Literal["assign", "start", "submit", "approve", "approve-manual", "return", "ignore", "reopen"]
    request_public_evidence: bool = False
    revision: int = Field(ge=0)
    department: str | None = Field(default=None, max_length=80)
    assigned_username: str | None = Field(default=None, min_length=1, max_length=128)
    document_id: str | None = Field(default=None, min_length=1, max_length=128)
    document_ids: list[str] | None = Field(default=None, max_length=100)
    note: str = Field(default="", max_length=500)


RULE_VERSION = "gap-rules-v1"
DEPARTMENT_RULE = "department-gap-v2"
ARCHIVED_RULE = "archived-gap-v1"
APPROVALS = {"approve", "approve-manual"}
UNKNOWN_DEPARTMENT = "未登记"
STATUS_NAMES = {"pending": "待补充", "in_progress": "补充中", "in_review": "待复核", "resolved": "已关闭", "ignored": "已忽略"}
OWNER_BY_DOMAIN = {
    "expense": "财务部", "procurement": "采购部", "security": "运维部", "it": "运维部",
    "release": "运维部", "assets": "行政部", "backup": "运维部", "onboarding": "人力资源部",
    "facilities": "行政部", "knowledge": "运维部", "support": "客户服务部", "sales": "销售部",
    "development": "研发部",
}
OWNER_BY_TOPIC = {"onboarding:equipment": "行政部"}
SOURCE_NAMES = {"refused": "拒答", "low_confidence": "低置信", "downvote": "点踩", "reviewed_gap": "反馈复核"}

# Domain gates first, then specific topics. Keys stay stable across wording changes.
DOMAINS = (
    ("expense", "财务报销", r"报销|差旅|发票|reimburse",
     (("deadline", "报销提交时限", r"时限|期限|截止|过期|最晚|最迟|多久|多少.{0,6}日|几天|天内|deadline|how long", "制度条款或时限表"),
      ("materials", "报销所需材料", r"材料|票据|发票|凭证|附件|证明|上传", "材料清单或填写示例"),
      ("approval", "报销审批与付款", r"审批|付款|打款|到账|审核", "审批流程和付款说明")),
     "报销流程或常见问题"),
    ("procurement", "采购", r"采购|请购|(?<!客户)(?<!销售)报价|供应商|procurement",
     (("quotes", "采购比价和额度", r"报价|比价|比选|额度|门槛", "比价规则或额度表"),
      ("acceptance", "采购验收", r"验收|到货|整改", "验收标准和清单"),
      ("vendors", "供应商准入与变更", r"供应商|准入|账户变更", "供应商准入与变更流程")),
     "采购制度或操作流程"),
    ("security", "信息安全", r"信息安全|安全事件|外泄|钓鱼|入侵|中毒|恶意软件",
     (("report", "安全事件上报", r"上报|通知|升级|时限|多久", "上报时限与联系渠道"),
      ("isolate", "账号或终端隔离", r"隔离|锁定|暂停|凭证", "事件响应操作手册")),
     "安全事件分级或应急手册"),
    ("it", "IT 支持", r"vpn|远程访问|账号锁定|解锁|it\s*服务台|it\s*工单",
     (("vpn", "VPN 开通与远程访问", r"vpn|远程访问", "开通流程或申请示例"),
      ("account", "账号锁定与解锁", r"锁定|解锁|密码", "账号恢复流程")),
     "IT 工单指引或服务目录"),
    ("release", "软件交付", r"发布|上线|灰度|回滚|deployment|rollback",
     (("rollback", "回滚触发和步骤", r"回滚|rollback|错误率", "回滚阈值表或操作清单"),
      ("gray", "灰度放量", r"灰度|放量", "灰度放量规则和监控指标")),
     "发布流程或变更模板"),
    ("assets", "固定资产", r"资产|设备借|测试设备|盘点|调拨|报废",
     (("loan", "设备借用期限与续借", r"借用|续借|归还", "设备借用规则和申请流程"),
      ("inventory", "资产盘点与差异", r"盘点|差异|台账", "盘点清单和差异处理流程")),
     "资产台账或交接操作指引"),
    ("backup", "数据备份", r"备份|恢复演练|恢复时间|rto|rpo|backup|snapshot",
     (("retention", "备份保留周期", r"保留|留档|retention|保管", "备份保留期限表"),
      ("recovery", "数据恢复目标与步骤", r"恢复|演练|rto|rpo|restore", "恢复目标表和演练手册")),
     "备份策略或数据恢复流程"),
    ("onboarding", "人事入职", r"入职|新员工|onboarding",
     (("training", "入职培训", r"培训|测验|学习", "入职培训清单和时限"),
      ("equipment", "入职设备领取", r"设备|领取|行政", "设备领取和交接指引")),
     "入职清单或常见问题"),
    ("facilities", "行政办公", r"访客|会议室|接待|签到",
     (("visitor", "访客预约与接待", r"访客|接待", "访客登记和接待流程"),
      ("meeting", "会议室预订与签到", r"会议室|签到|预订", "会议室使用规则")),
     "行政服务指南"),
    ("sales", "销售业务", r"销售|商机|客户报价|渠道合作|投标", (), "销售业务规范或审批说明"),
    ("development", "研发交付", r"研发|需求评审|代码评审|接口联调|缺陷修复|测试提测", (), "研发规范或交付检查清单"),
    ("knowledge", "知识库维护", r"知识库|索引|向量|引用核验|文档版本",
     (("index", "文档索引与故障处理", r"索引|向量|重建", "入库流程或故障排查手册"),
      ("version", "文档版本与复核", r"版本|复核|归档", "版本规范和复核清单")),
     "知识库维护规范"),
    ("support", "客户支持", r"客户支持|客服|首响|首次响应|客户工单|p[123]工单",
     (("sla", "客服响应时限", r"响应|首响|时限|sla", "服务响应时限表"),),
     "客服工单处理流程"),
)
REDACTIONS = (
    (re.compile(r"https?://[^\s<>]+", re.I), "[链接已隐藏]"),
    (re.compile(r"(?<![A-Za-z0-9._%+-])[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}(?![A-Za-z0-9-])"), "[邮箱已隐藏]"),
    (re.compile(r"(?<!\d)(?:\+?86[- ]?)?1[3-9]\d{9}(?!\d)"), "[手机号已隐藏]"),
    (re.compile(r"(?<!\d)\d{17}[\dXx](?!\d)"), "[证件号已隐藏]"),
    (re.compile(r"(?<!\w)(?:\d[ -]?){13,18}\d(?!\w)"), "[长号码已隐藏]"),
    (re.compile(r"(?:密码|口令|令牌|token|api[_ -]?key|secret)\s*(?:为|是|[:=])\s*[^\s，。；、,;]+", re.I),
     "[凭据已隐藏]"),
)
FINGERPRINT_FILLER = re.compile(r"请问|麻烦问一下|能不能告诉我|想问一下|谢谢")


def enabled():
    value = os.getenv("KB_GAPS_ENABLED", "true").strip().lower()
    if value not in {"true", "false", "1", "0"}:
        raise ValueError("KB_GAPS_ENABLED 须为 true 或 false")
    return value in {"true", "1"}


def timestamp():
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def redact(question, limit=180):
    text = unicodedata.normalize("NFKC", question)
    for pattern, replacement in REDACTIONS:
        text = pattern.sub(replacement, text)
    text = " ".join(text.split())
    return text if len(text) <= limit else text[:limit - 1] + "…"


def classify(sample):
    text = sample.lower()
    for key, domain, pattern, topics, fallback in DOMAINS:
        if re.search(pattern, text):
            for topic_key, topic, signals, suggestion in topics:
                if re.search(signals, text):
                    return f"{key}:{topic_key}", domain, topic, suggestion
            return f"{key}:general", domain, f"{domain}通用问题", fallback
    normalized = re.sub(r"[\W_]+", "", FINGERPRINT_FILLER.sub("", text))
    digest = hashlib.sha256(normalized.encode()).hexdigest()[:20]
    return f"other:{digest}", "待分类", sample[:36] or "缺少主题", "补充主题说明或常见问题"


def refresh(connection):
    existing = {(r["conversation_id"], r["answer_message_id"]): r
                for r in connection.execute("SELECT * FROM gap_occurrences")}
    groups = {row["id"]: row for row in connection.execute("SELECT * FROM knowledge_gaps")}
    matched = set()
    now = timestamp()
    entries = connection.execute("""
        SELECT a.id AS answer_id, a.conversation_id, q.id AS question_id, q.content AS question,
               q.question_department,c.kb_id,COALESCE(t.department,linked.department) AS routed_department,
               CASE WHEN t.department_key IS NOT NULL OR linked.department_key IS NOT NULL
                    OR (e.state='scored' AND e.disposition IN ('refuse','handoff'))
                    OR (a.citation_status IN ('withheld','no_evidence','unverified','handoff_answered')
                        AND COALESCE(e.disposition,'')<>'clarify') THEN 1 ELSE 0 END AS unanswered,
               q.asked_at, e.created_at AS scored_at, e.reason_codes,
               CASE WHEN e.state='scored' AND e.level='low' THEN 1 ELSE 0 END AS is_low,
               CASE WHEN (e.state='scored' AND e.disposition='refuse') OR
                    (e.id IS NULL AND (a.citation_status IN ('no_evidence','unverified') OR t.department_key IS NOT NULL OR linked.department_key IS NOT NULL)) THEN 1 ELSE 0 END AS is_refused,
               f.created_at AS voted_at, b.updated_at AS reviewed_at
        FROM messages a JOIN conversations c ON c.id=a.conversation_id
        JOIN knowledge_bases k ON k.id=c.kb_id AND k.deleting=0
        LEFT JOIN confidence_events e ON e.conversation_id=a.conversation_id AND e.message_id=a.id
        LEFT JOIN review_tickets t ON t.conversation_id=a.conversation_id AND t.answer_message_id=a.id
        LEFT JOIN review_ticket_answers link ON link.answer_id=a.id
        LEFT JOIN review_tickets linked ON linked.id=link.ticket_id
        LEFT JOIN answer_feedback f ON f.conversation_id=a.conversation_id AND f.answer_message_id=a.id
                                    AND f.user_id=c.user_id AND f.reaction='down'
        LEFT JOIN badcases b ON b.conversation_id=a.conversation_id AND b.answer_message_id=a.id
                             AND b.cause='knowledge_missing' AND b.status IN ('attributed','in_evaluation')
        JOIN messages q ON q.conversation_id=a.conversation_id AND q.role='user' AND q.id<a.id
          AND q.id=COALESCE(e.question_message_id, (
              SELECT p.id FROM messages p WHERE p.conversation_id=a.conversation_id AND p.role='user'
                AND p.id<a.id ORDER BY p.id DESC LIMIT 1
          ))
        WHERE a.role='assistant' AND a.status='done'
          AND ((e.state='scored' AND (e.level='low' OR e.disposition IN ('refuse','handoff')))
               OR (a.citation_status IN ('withheld','no_evidence','unverified','handoff_answered')
                   AND COALESCE(e.disposition,'')<>'clarify')
               OR t.department_key IS NOT NULL OR linked.department_key IS NOT NULL
               OR f.created_at IS NOT NULL OR b.updated_at IS NOT NULL)
    """)
    candidates = []
    moved = set()
    for row in entries:
        identity = row["conversation_id"], row["answer_id"]
        matched.add(identity)
        sample = redact(row["question"])
        topic_key, domain, topic, suggestion = classify(sample)
        previous = existing.get(identity)
        previous_group = groups[previous["gap_id"]] if previous else None
        limited = row["unanswered"] or (previous_group and previous_group["rule_version"] == DEPARTMENT_RULE)
        owner = OWNER_BY_TOPIC.get(topic_key) or OWNER_BY_DOMAIN.get(topic_key.split(":", 1)[0])
        if limited:
            home = access.normalize_department(row["question_department"])
            owner = home if home and home != UNKNOWN_DEPARTMENT else row["routed_department"] or owner
            scope_key = json.dumps([owner, row["kb_id"], topic_key], ensure_ascii=False)
            gap_id = "dept:" + hashlib.sha256(scope_key.encode()).hexdigest()
            if previous_group and previous_group["rule_version"] == RULE_VERSION:
                moved.add(previous["gap_id"])
        else:
            gap_id = topic_key
            if previous_group and (previous_group["revision"] or previous_group["status"] != "pending"):
                gap_id = previous["gap_id"]
        candidates.append((row, identity, sample, gap_id, domain, topic, suggestion, owner, bool(limited)))

    # Retain old decisions for audit. Mixed historical notes must never follow a
    # single occurrence into a department that did not own the original workflow.
    archived = {key for key, group in groups.items() if group["rule_version"] == ARCHIVED_RULE}
    archived.update(moved)
    for key in moved:
        connection.execute("UPDATE knowledge_gaps SET rule_version=? WHERE id=?", (ARCHIVED_RULE, key))
    destinations = defaultdict(set)
    for row, identity, sample, gap_id, domain, topic, suggestion, owner, limited in candidates:
        previous = existing.get(identity)
        while not limited and gap_id in archived:
            gap_id = "shared:" + hashlib.sha256(gap_id.encode()).hexdigest()
        if previous and previous["gap_id"] in moved:
            destinations[previous["gap_id"]].add(gap_id)
        triggers, seen = [], []
        if row["is_refused"] or row["is_low"] or row["unanswered"]:
            seen.append(row["scored_at"] or row["asked_at"] or (previous["first_seen"] if previous else now))
        if row["is_refused"] or (row["unanswered"] and not row["is_low"]):
            triggers.append("refused")
        if row["is_low"]:
            triggers.append("low_confidence")
        if row["voted_at"]:
            triggers.append("downvote")
            seen.append(row["voted_at"])
        if row["reviewed_at"]:
            triggers.append("reviewed_gap")
            seen.append(row["reviewed_at"])
        reasons = json.loads(row["reason_codes"] or "[]")
        citation_issue = "invalid_citation" in reasons

        version = DEPARTMENT_RULE if limited else RULE_VERSION
        if gap_id not in groups:
            connection.execute("""
                INSERT INTO knowledge_gaps(id,domain,topic,suggested_type,rule_version,owner_department)
                VALUES(?,?,?,?,?,?) ON CONFLICT(id) DO NOTHING
            """, (gap_id, domain, topic, suggestion, version, owner))
        elif not limited and owner and not groups[gap_id]["owner_department"]:
            connection.execute("UPDATE knowledge_gaps SET owner_department=? WHERE id=? AND owner_department IS NULL",
                               (owner, gap_id))
        data = (gap_id, sample, json.dumps(triggers), int(citation_issue), min(seen), max(seen))
        if previous and tuple(previous[k] for k in ("gap_id","sample","triggers","citation_issue","first_seen","last_seen")) == data:
            continue
        connection.execute("""
            INSERT INTO gap_occurrences(
                conversation_id,answer_message_id,question_message_id,gap_id,department,sample,triggers,
                citation_issue,first_seen,last_seen
            ) VALUES(?,?,?,?,?,?,?,?,?,?)
            ON CONFLICT(conversation_id,answer_message_id) DO UPDATE SET
                gap_id=excluded.gap_id, sample=excluded.sample, triggers=excluded.triggers,
                citation_issue=excluded.citation_issue, first_seen=excluded.first_seen, last_seen=excluded.last_seen
        """, (*identity, row["question_id"], gap_id, row["question_department"] or UNKNOWN_DEPARTMENT,
              sample, json.dumps(triggers), int(citation_issue), min(seen), max(seen)))

    stale = existing.keys() - matched
    connection.executemany(
        "DELETE FROM gap_occurrences WHERE conversation_id=? AND answer_message_id=?", sorted(stale),
    )
    incomplete = {existing[key]["gap_id"] for key in stale}
    for old_id, targets in destinations.items():
        old = groups[old_id]
        if old_id in incomplete or len(targets) != 1 or not (old["revision"] or old["status"] != "pending"):
            continue
        new_id, = targets
        new = connection.execute("SELECT * FROM knowledge_gaps WHERE id=?", (new_id,)).fetchone()
        if (new["revision"] or new["owner_department"] != old["owner_department"]
                or new["rule_version"] != DEPARTMENT_RULE):
            continue
        # Keep a homogeneous workflow's progress only when its linked evidence
        # fits the new scope. Otherwise the department reviews a fresh item.
        if old["document_refs"] or old["document_id"] or old["revalidation_evidence"]:
            refs = stored_document_refs(old)
            if not refs or not current_evidence_covers_gap(connection, new_id, new["owner_department"], refs):
                continue
        fields = ("assigned_username","status","open_stage","closed_at","note","revision","updated_at","updated_by",
                  "document_id","document_version","document_refs","submitted_by","submission_note",
                  "revalidation_result","revalidation_reason","revalidated_at","revalidation_generation",
                  "revalidation_evidence","resolved_by")
        connection.execute("UPDATE knowledge_gaps SET " + ",".join(f"{field}=?" for field in fields)
                           + " WHERE id=?", (*[old[field] for field in fields], new_id))
    # If a named handler loses department authority, the remaining department
    # administrators can take over the same item on the next scan.
    connection.execute("""
        UPDATE knowledge_gaps SET assigned_username=NULL, revision=revision+1
        WHERE rule_version=? AND status='pending' AND assigned_username IS NOT NULL
          AND NOT EXISTS (SELECT 1 FROM users u WHERE u.username=knowledge_gaps.assigned_username
              AND u.department=knowledge_gaps.owner_department AND u.active=1
              AND u.role='user' AND u.department_admin=1)
    """, (DEPARTMENT_RULE,))
    reopen_outdated_gaps(connection, now)
    groups = connection.execute("SELECT count(DISTINCT gap_id) FROM gap_occurrences").fetchone()[0]
    return {"occurrences": len(matched), "gaps": groups}


def reopen_outdated_gaps(connection, now):
    rows = connection.execute("""
        SELECT g.id,g.owner_department,g.document_id,g.document_version,g.document_refs,g.submitted_by,
               d.kb_id AS legacy_kb_id,affected.kb_id,
               CASE WHEN affected.latest_first_seen>g.closed_at THEN 1 ELSE 0 END AS recurring
        FROM knowledge_gaps g
        JOIN (SELECT o.gap_id,c.kb_id,MAX(o.first_seen) AS latest_first_seen
              FROM gap_occurrences o JOIN conversations c ON c.id=o.conversation_id
              JOIN knowledge_bases k ON k.id=c.kb_id AND k.deleting=0
              GROUP BY o.gap_id,c.kb_id) affected ON affected.gap_id=g.id
        LEFT JOIN documents d ON d.id=g.document_id
        WHERE g.status='resolved' AND g.closed_at IS NOT NULL
        ORDER BY g.id,affected.kb_id
    """).fetchall()
    for gap_id, entries in groupby(rows, key=lambda row: row["id"]):
        affected = list(entries)
        current = affected[0]
        refs = stored_document_refs(current)
        covered = {ref["kb_id"] or current["legacy_kb_id"] for ref in refs}
        if any(row["recurring"] for row in affected):
            note = "关闭后再次出现缺口，已重新打开。"
        elif current["submitted_by"] is None:
            continue  # Historical closures without a submission have no evidence to revalidate.
        elif any(row["kb_id"] not in covered for row in affected):
            note = "补充资料未覆盖全部受影响知识库，已重新打开。"
        elif not current_evidence_covers_gap(connection, gap_id, current["owner_department"], refs):
            note = "补充凭证已撤下、更新或超出提问部门的访问范围，已重新打开。"
        else:
            continue
        connection.execute("""
            UPDATE knowledge_gaps SET status='pending',open_stage=NULL,revision=revision+1,
                note=?,updated_by='系统',updated_at=? WHERE id=?
        """, (note, now, gap_id))
        db.audit(connection, "系统", "重新打开知识缺口", gap_id)


def responsible_accounts(connection):
    accounts = defaultdict(list)
    for row in connection.execute("""
        SELECT username, department FROM users
        WHERE role='user' AND department_admin=1 AND active=1 AND department IS NOT NULL ORDER BY username
    """):
        accounts[row["department"]].append(row["username"])
    return accounts


def assignment_options(connection, gap_id):
    return db.rows(connection.execute(f"""
        SELECT u.username,u.department FROM users u WHERE u.active=1 AND u.role='user'
          AND u.department_admin=1 AND u.department IS NOT NULL AND EXISTS (
            SELECT 1 FROM gap_occurrences o JOIN conversations c ON c.id=o.conversation_id
            JOIN knowledge_bases k ON k.id=c.kb_id WHERE o.gap_id=? AND k.deleting=0
              AND {access.employee_knowledge_sql("k", "u.department")}
          ) ORDER BY u.department,u.username
    """, (gap_id,)))


def stored_failures(evidence):
    if not isinstance(evidence, dict):
        return []
    if "failed_cases" in evidence:
        return evidence["failed_cases"]
    return [evidence["failed_case"]] if evidence.get("failed_case") else []


def grouped(connection, domain=None, department=None, status=None, start=None, end=None,
            *, owner=None, unassigned=False, viewer_department=None, gap_id=None):
    owner = viewer_department if viewer_department is not None else owner
    scope = access.Scope("department_admin", viewer_department) if viewer_department is not None else access.Scope("admin")
    permitted, params = access.knowledge_predicate(scope)
    records = connection.execute(f"""
        SELECT g.id,g.domain,g.topic,g.suggested_type,g.rule_version,COALESCE(g.open_stage,g.status) AS status,
               g.closed_at,g.updated_at,g.updated_by,g.note,g.owner_department,g.assigned_username,g.revision,g.document_id,
                g.document_version,g.document_refs,g.submitted_by,g.submission_note,c.kb_id,c.user_id,
                g.revalidated_at,g.revalidation_result,g.revalidation_generation,g.revalidation_evidence,
                g.revalidation_reason,g.resolved_by,g.auto_review,g.regression_baseline,g.regression_report,
               o.department,o.sample,o.triggers,o.citation_issue,o.first_seen,o.last_seen,o.resolution_feedback,o.resolution_notice
        FROM gap_occurrences o JOIN knowledge_gaps g ON g.id=o.gap_id
        JOIN conversations c ON c.id=o.conversation_id
        JOIN knowledge_bases k ON k.id=c.kb_id AND k.deleting=0
        WHERE {permitted} AND (? IS NOT NULL OR g.rule_version<>?) AND (? IS NULL OR g.domain=?) AND (? IS NULL OR o.department=?) AND (? IS NULL OR COALESCE(g.open_stage,g.status)=?)
          AND (? IS NULL OR g.owner_department=?) AND (?=0 OR g.owner_department IS NULL)
           AND (? IS NULL OR g.id=?)
          AND (? IS NULL OR o.last_seen>=?) AND (? IS NULL OR o.last_seen<?)
        ORDER BY o.last_seen DESC, o.answer_message_id DESC
    """, (*params, viewer_department, DEPARTMENT_RULE, domain, domain, department, department, status, status, owner, owner, int(unassigned), gap_id, gap_id, start, start, end, end))
    accounts = responsible_accounts(connection)
    result = {}
    for row in records:
        if row["id"] not in result:
            result[row["id"]] = {key: row[key] for key in (
                "id", "domain", "topic", "suggested_type", "rule_version", "status",
                "updated_at", "updated_by", "note", "owner_department", "assigned_username", "revision", "document_id",
                "document_version", "submitted_by", "submission_note",
                "revalidated_at", "revalidation_result", "revalidation_reason", "resolved_by",
            )}
            stored = json.loads(row["revalidation_evidence"] or "[]")
            failures = stored_failures(stored) if viewer_department is None or row["rule_version"] == DEPARTMENT_RULE else []
            job = json.loads(row["auto_review"]) if row["auto_review"] else None
            result[row["id"]].update(
                auto_review={k: job[k] for k in ("phase", "retries", "due")} if job else None,
                department_only=row["rule_version"] == DEPARTMENT_RULE, frequency=0, askers=set(), departments=set(), samples=[], sources=Counter(), latest_at=row["last_seen"],
                first_at=row["first_seen"], new_since_closed=0, citation_issues=0,
                responsible_accounts=[row["assigned_username"]] if row["assigned_username"] else accounts.get(row["owner_department"], []),
                document_refs=stored_document_refs(row),
                revalidation_generation=json.loads(row["revalidation_generation"] or "[]"),
                revalidation_evidence=stored["references"] if isinstance(stored, dict) else stored,
                revalidation_failure=failures[0] if failures else None, revalidation_failures=failures,
                employee_feedback=[], regression_count=len(json.loads(row["regression_baseline"] or "{}")),
                regression_report=json.loads(row["regression_report"] or "null"),
                revalidation_visible_kbs=set(),
            )
        group = result[row["id"]]
        group["revalidation_visible_kbs"].add(row["kb_id"])
        if group["department_only"]:
            feedback = json.loads(row["resolution_feedback"] or "{}")
            if feedback:
                group["employee_feedback"].append({"question": row["sample"], "status": feedback["status"],
                                                   "parts": feedback["parts"], "note": feedback["note"]})
            if not row["regression_baseline"] and row["resolution_notice"]:
                group["regression_count"] += 1
        group["frequency"] += 1
        group["askers"].add(row["user_id"])
        if viewer_department is None or row["department"] == viewer_department:
            group["departments"].add(row["department"])
            if len(group["samples"]) < 3 and row["sample"] not in group["samples"]:
                group["samples"].append(row["sample"])
        group["sources"].update(json.loads(row["triggers"]))
        group["first_at"] = min(group["first_at"], row["first_seen"])
        if row["closed_at"] and row["first_seen"] > row["closed_at"]:
            group["new_since_closed"] += 1
        group["citation_issues"] += row["citation_issue"]

    visible_documents = None
    if viewer_department is not None and any(group["document_refs"] or group["revalidation_generation"] for group in result.values()):
        document_filter, document_params = access.predicate(scope)
        visible_documents = {row["id"] for row in connection.execute(
            f"""SELECT d.id FROM documents d JOIN knowledge_bases k ON k.id=d.kb_id
                WHERE k.deleting=0 AND {permitted} AND {document_filter}""", (*params, *document_params),
        )}
    for group in result.values():
        group["asker_count"] = len(group.pop("askers"))
        visible_kbs = group.pop("revalidation_visible_kbs")
        group["can_close_manually"] = ((viewer_department is None or group["department_only"]) and group["status"] == "in_review"
            and group["revalidation_result"] == "failed" and not group["revalidation_failures"] and group["revalidation_reason"] in gap_revalidation.MANUAL_REASONS)
        if viewer_department is not None:
            refs = [ref for ref in group["document_refs"] if visible_documents and ref["id"] in visible_documents]
            group["document_refs"] = refs
            group["document_id"] = refs[0]["id"] if refs else None
            group["document_version"] = refs[0]["version"] if refs else None
            for field in ("revalidation_generation", "revalidation_evidence"):
                group[field] = [item for item in group[field]
                                if item["kb_id"] in visible_kbs and visible_documents is not None
                                and item["document_id"] in visible_documents]
        group["departments"] = sorted(group["departments"])
        if viewer_department and group["domain"] == "待分类":
            group["topic"] = group["samples"][0][:36] if group["samples"] else "待分类问题"
        group["sources"] = {key: group["sources"][key] for key in SOURCE_NAMES if group["sources"][key]}
        if group["citation_issues"] * 2 >= group["frequency"]:
            group["suggested_type"] = "核对原文版本与索引；" + group["suggested_type"]
    if viewer_department is not None:
        return sorted(result.values(), key=lambda item: (item["status"] not in {"resolved", "ignored"},
                      bool(item["new_since_closed"]), item["asker_count"], item["frequency"], item["latest_at"], item["id"]), reverse=True)
    return sorted(result.values(), key=lambda item: (item["frequency"], item["latest_at"], item["id"]), reverse=True)


def facets(connection, viewer_department=None):
    scope = access.Scope("department_admin", viewer_department) if viewer_department is not None else access.Scope("admin")
    permitted, params = access.knowledge_predicate(scope)
    domains = [row[0] for row in connection.execute(f"""
        SELECT DISTINCT g.domain FROM knowledge_gaps g JOIN gap_occurrences o ON o.gap_id=g.id
        JOIN conversations c ON c.id=o.conversation_id JOIN knowledge_bases k ON k.id=c.kb_id AND k.deleting=0
        WHERE {permitted} AND (? IS NOT NULL OR g.rule_version<>?) AND (? IS NULL OR g.owner_department=?) ORDER BY g.domain
    """, (*params, viewer_department, DEPARTMENT_RULE, viewer_department, viewer_department))]
    if viewer_department is not None:
        return {"domains": domains, "departments": []}
    return {
        "domains": domains,
        "departments": [row[0] for row in connection.execute("""
            SELECT DISTINCT o.department FROM gap_occurrences o JOIN conversations c ON c.id=o.conversation_id
            JOIN knowledge_bases k ON k.id=c.kb_id AND k.deleting=0 JOIN knowledge_gaps g ON g.id=o.gap_id
            WHERE g.rule_version<>? ORDER BY o.department
        """, (DEPARTMENT_RULE,))],
    }


def affected_knowledge_base(connection, gap_id, kb_id):
    return connection.execute("""
        SELECT 1 FROM gap_occurrences o JOIN conversations c ON c.id=o.conversation_id
        WHERE o.gap_id=? AND c.kb_id=? LIMIT 1
    """, (gap_id, kb_id)).fetchone() is not None


def supporting_documents(connection, gap_id, department, document_ids=None, *, viewer=None):
    permitted, params = access.knowledge_predicate(viewer or access.Scope("admin"))
    bases = db.rows(connection.execute(f"""
        SELECT DISTINCT k.id,k.name FROM knowledge_bases k JOIN conversations c ON c.kb_id=k.id
        JOIN gap_occurrences o ON o.conversation_id=c.id WHERE o.gap_id=? AND k.deleting=0 AND {permitted} ORDER BY k.name,k.id
    """, (gap_id, *params)))
    selected = f"AND d.id IN ({','.join('?' for _ in document_ids)})" if document_ids else ""
    documents = db.rows(connection.execute(f"""
        SELECT d.id,d.filename,d.version,d.kb_id,d.department FROM documents d
        JOIN knowledge_bases k ON k.id=d.kb_id AND k.deleting=0
        WHERE {permitted} AND d.status='ready' AND d.source_indexed=1 AND d.classification='shared'
          AND (d.department IS NULL OR d.department=?) {selected}
          AND EXISTS (SELECT 1 FROM gap_occurrences o JOIN conversations c ON c.id=o.conversation_id
                      WHERE o.gap_id=? AND c.kb_id=d.kb_id)
        ORDER BY d.filename,d.id
    """, (*params, department, *(document_ids or ()), gap_id)))
    return {"knowledge_bases": bases, "documents": documents}


def writable_answer_documents(connection, kb_id, requester, *, target_id=None):
    permitted, params = access.knowledge_predicate(requester)
    doc_permitted, doc_params = access.predicate(requester)
    return db.rows(connection.execute(f"""
        SELECT d.id,d.kb_id,d.filename,d.classification,d.department,d.version FROM documents d
        JOIN knowledge_bases k ON k.id=d.kb_id AND k.deleting=0
        WHERE d.kb_id=? AND {permitted} AND {doc_permitted}
          AND d.status='ready' AND d.source_indexed=1 AND (? IS NULL OR d.id=?)
          AND NOT EXISTS (SELECT 1 FROM closure_reviews r WHERE r.document_id=d.id AND
              (r.outcome='publish' OR (r.outcome='answered' AND COALESCE(r.suggestion,'')<>'append'
                 AND NOT (LOWER(d.filename) LIKE '%.txt' OR LOWER(d.filename) LIKE '%.md' OR LOWER(d.filename) LIKE '%.markdown'))))
        ORDER BY d.filename,d.id
    """, (kb_id, *params, *doc_params, target_id, target_id)))


def stored_document_refs(row):
    if row["document_refs"]:
        return json.loads(row["document_refs"])
    if row["document_id"]:
        return [{"id": row["document_id"], "version": row["document_version"], "kb_id": None}]
    return []


def public_evidence_required(connection, gap_id, department):
    return {row[0] for row in connection.execute("""
        SELECT DISTINCT c.kb_id FROM gap_occurrences o JOIN conversations c ON c.id=o.conversation_id
        JOIN knowledge_bases k ON k.id=c.kb_id AND k.deleting=0
        WHERE o.gap_id=? AND (? IS NULL OR o.department<>?)
    """, (gap_id, department, department))}


def missing_evidence_bases(knowledge_bases, documents, needs_public=()):
    covered = {doc["kb_id"] for doc in documents if doc["kb_id"] not in needs_public or doc["department"] is None}
    return [kb["name"] for kb in knowledge_bases if kb["id"] not in covered]


def current_evidence_covers_gap(connection, gap_id, department, refs):
    versions = {ref["id"]: ref["version"] for ref in refs}
    if not versions:
        return False
    reviewed = reviewed_answer_refs(connection, gap_id, versions)
    if reviewed and all(ref["version"] == versions[ref["id"]] for ref in reviewed):
        return True
    options = supporting_documents(connection, gap_id, department, versions)
    current = [doc for doc in options["documents"] if doc["version"] == versions[doc["id"]]]
    needs_public = public_evidence_required(connection, gap_id, department)
    return not missing_evidence_bases(options["knowledge_bases"], current, needs_public)


def verify_document_refs(connection, gap_id, department, payload, submitted, *, admin_submit=False, viewer=None):
    if payload.document_id is not None and payload.document_ids is not None:
        raise HTTPException(422, "请选择一组补充文档")
    selected = payload.document_ids if payload.document_ids is not None else [payload.document_id] if payload.document_id else None
    if selected is None:
        selected = [ref["id"] for ref in submitted] if payload.action in APPROVALS else []
    selected = list(dict.fromkeys(selected))
    if not selected or any(not doc_id or len(doc_id) > 128 for doc_id in selected):
        raise HTTPException(422, "请关联已完成索引的补充文档")
    if admin_submit or (payload.action in APPROVALS and viewer in (None, "admin")):
        reviewed = reviewed_answer_refs(connection, gap_id, selected)
        if reviewed:
            versions = {ref["id"]: ref["version"] for ref in submitted}
            if payload.action in APPROVALS and any(versions.get(ref["id"], ref["version"]) != ref["version"] for ref in reviewed):
                raise HTTPException(409, "补充文档已更新，请重新提交")
            return reviewed
    if viewer is None and payload.action == "submit" and not admin_submit:
        viewer = access.Scope(access.DEPARTMENT_ADMIN, department)
    options = supporting_documents(connection, gap_id, department, selected, viewer=viewer)
    documents = {doc["id"]: doc for doc in options["documents"]}
    if set(selected) != documents.keys():
        raise HTTPException(409, "部分补充文档已不可检索，请关联有效文档")
    missing = missing_evidence_bases(options["knowledge_bases"], documents.values())
    if missing:
        raise HTTPException(422, "请补充以下知识库的文档：" + "、".join(missing))
    if payload.action in APPROVALS:
        versions = {ref["id"]: ref["version"] for ref in submitted}
        if any(doc_id in versions and versions[doc_id] != documents[doc_id]["version"] for doc_id in selected):
            raise HTTPException(409, "补充文档已更新，请退回后重新提交")
    needs_public = public_evidence_required(connection, gap_id, department)
    private_only = missing_evidence_bases(options["knowledge_bases"], documents.values(), needs_public)
    if private_only and not (payload.action == "submit" and not admin_submit and payload.request_public_evidence):
        raise HTTPException(422, "以下知识库有其他部门的提问，请关联可供全员检索的文档：" + "、".join(private_only))
    return [{key: documents[doc_id][key] for key in ("id", "version", "kb_id")} for doc_id in selected]


def approval_cases(connection, gap_id):
    rows = connection.execute("""
        SELECT q.id AS question_id,q.content AS question,c.kb_id,k.name AS kb_name,c.user_id,c.id AS room_id,a.id AS answer_id,
               k.change_seq,u.username,u.active,u.token_version,u.department,u.role,u.department_admin,
               CASE WHEN u.id IS NULL OR u.active=0 THEN 1 ELSE 0 END AS original_account_unavailable,
               a.citation_status,e.reason_codes
        FROM gap_occurrences o
        JOIN conversations c ON c.id=o.conversation_id
        JOIN knowledge_bases k ON k.id=c.kb_id AND k.deleting=0
        JOIN messages q ON q.id=o.question_message_id AND q.conversation_id=c.id AND q.role='user'
        JOIN messages a ON a.id=o.answer_message_id AND a.conversation_id=c.id
        LEFT JOIN users u ON u.id=c.user_id
        LEFT JOIN confidence_events e ON e.message_id=a.id AND e.conversation_id=c.id
        WHERE o.gap_id=? ORDER BY q.id,a.id
    """, (gap_id,))
    cases = {}
    for row in rows:
        key = row["kb_id"], row["user_id"], row["question"]
        if key not in cases:
            case = dict(row)
            case["reasons"] = []
            case["notice_targets"] = {}
            cases[key] = case
        cases[key]["notice_targets"].setdefault(row["room_id"], row["answer_id"])
        reasons = json.loads(row["reason_codes"] or "[]")
        if row["citation_status"] == "unverified":
            reasons.append("invalid_citation")
        cases[key]["reasons"] = sorted(set(cases[key]["reasons"]) | set(reasons))
    return list(cases.values())


def resolution_history(connection, conversation_id, kb_id, role, *, feedback_message=None, changes_only=False):
    notices = {}
    rows = connection.execute("""
        SELECT o.answer_message_id,o.resolution_notice,o.resolution_feedback,o.department,g.closed_at,q.content AS question FROM gap_occurrences o
        JOIN knowledge_gaps g ON g.id=o.gap_id AND g.rule_version=?
        JOIN messages q ON q.id=o.question_message_id AND q.conversation_id=o.conversation_id
        WHERE o.conversation_id=? AND o.resolution_notice IS NOT NULL
          AND ((? IS NULL AND g.status='resolved') OR o.answer_message_id=?)
    """, (DEPARTMENT_RULE, conversation_id, feedback_message, feedback_message))
    for row in rows:
        saved = json.loads(row["resolution_notice"])
        if saved.get("answer_changed") and row["department"] != getattr(role, "department", None):
            continue
        if changes_only and not saved.get("answer_changed"):
            continue
        refs = [citations.current_snapshot(connection, ref, kb_id, role) for ref in saved["citations"]]
        if not refs or any(ref is None for ref in refs):
            continue
        policy = confidence.Settings.from_env(row["question"]).publication_policy
        if policy and any(citations.temporal_proof(connection, doc_id, policy, {}, (kb_id, role))["blocked"]
                          for doc_id in {ref["document_id"] for ref in refs}):
            continue
        edition = hashlib.sha256(((row["closed_at"] or "") + row["resolution_notice"]).encode()).hexdigest()
        feedback = json.loads(row["resolution_feedback"] or "{}")
        notices[row["answer_message_id"]] = {"resolution_notice": {
            "content": saved["content"], "citations": refs, "edition": edition,
            "answer_changed": saved.get("answer_changed", False),
            "parts": list(dict.fromkeys(redact(slot) for slot in confidence.requested_slots(row["question"])))[:12],
            "feedback": feedback.get("status") if feedback.get("edition") == edition else None,
        }}
    return notices


def regression_baseline(connection, gap_id, stored):
    if stored:
        return json.loads(stored)
    # Older closures saved verified answers on the delivered occurrences.
    legacy = {}
    for row in connection.execute("""SELECT question_message_id,resolution_notice FROM gap_occurrences
            WHERE gap_id=? AND resolution_notice IS NOT NULL""", (gap_id,)):
        legacy[str(row["question_message_id"])] = regression_expectation(json.loads(row["resolution_notice"]))
    return legacy


def deliver_resolution(connection, gap_id, approval, baseline):
    # The caller rechecked cases, current users, KB visibility and generation
    # inside this closing transaction. Each answer owns one card per room.
    delivered = set()
    comparisons = []
    for case in approval["cases"]:
        answer = approval["answers"].get(case["question_id"])
        if not answer or not answer["citations"]:
            continue
        role = requester_scope(case)
        if role is None or not all(citations.current_snapshot(connection, ref, case["kb_id"], role)
                                   for ref in answer["citations"]):
            continue
        key = str(case["question_id"])
        actual = regression_expectation(answer)
        if key in baseline:
            comparisons.append(compare_regression(case["question"], baseline[key], actual))
        else:
            baseline[key] = actual
        payload = json.dumps({**answer, "answer_changed": baseline[key]["hash"] != actual["hash"]}, ensure_ascii=False)
        edition = tuple(sorted((ref["document_id"], ref["version"], ref["chunk_id"]) for ref in answer["citations"]))
        for room, message in case["notice_targets"].items():
            key = room, answer["content"], edition
            if key in delivered:
                continue
            delivered.add(key)
            connection.execute("""UPDATE gap_occurrences SET resolution_notice=? WHERE gap_id=?
                AND conversation_id=? AND answer_message_id=?""", (payload, gap_id, room, message))

    report = json.dumps({"at": timestamp(), "cases": comparisons}) if comparisons else None
    connection.execute("UPDATE knowledge_gaps SET regression_baseline=?,regression_report=? WHERE id=?",
                       (json.dumps(baseline), report, gap_id))


def compare_regression(question, expected, actual):
    same = expected == actual
    return {"question": redact(question), "state": "passed" if same else "changed",
            "detail": "答案一致，引用可核验" if same else "当前答复、引用片段或版本与已解决时不同，请核对变更"}


def regression_expectation(answer):
    text = re.sub(r"\[\d+\]", "", answer["content"]).strip()
    refs = answer["citations"]
    spans = {(ref["chunk_id"], ref["locator"]["start"], ref["locator"]["end"],
              hashlib.sha256(ref["excerpt"].encode()).hexdigest()) for ref in refs}
    return {"hash": hashlib.sha256(text.encode()).hexdigest(),
            "documents": [list(pair) for pair in sorted({(ref["document_id"], ref["version"]) for ref in refs})],
            "spans": [list(span) for span in sorted(spans)]}


def requester_scope(case):
    return access.Scope(case["role"], case["department"]) if not case["original_account_unavailable"] else None


def answer_options(connection, gap_id):
    questions, targets, target_sets = [], {}, {}
    for case in approval_cases(connection, gap_id):
        kb_id, requester = case["kb_id"], requester_scope(case)
        group = (kb_id, str(requester), case["department"])
        if group not in target_sets:
            docs = writable_answer_documents(connection, kb_id, requester) if requester is not None else []
            targets.update((doc["id"], doc) for doc in docs)
            target_sets[group] = [doc["id"] for doc in docs]
        doc = (citations.gap_answer_document(connection, kb_id, requester, case["question"])
               if requester is not None else None)
        status = doc["status"] if doc else None
        questions.append({"id": case["question_id"], "kb_id": kb_id, "label": redact(case["question"], 2000),
                          "requester": case["username"], "target_ids": target_sets[group],
                          "document_id": doc["id"] if doc else None,
                          "status": "indexing" if status == "ready" and not doc["source_indexed"] else status})
    return {"questions": questions, "answer_targets": list(targets.values())}


def appended_answer_refs(connection, gap_id, *, require_ready=True):
    """Collect the exact editions for all original askers, including pending indexes at enqueue time."""
    docs = {}
    for case in approval_cases(connection, gap_id):
        requester = requester_scope(case)
        if requester is None:
            return None
        kb_id = case["kb_id"]
        doc = citations.gap_answer_document(connection, kb_id, requester, case["question"])
        if not doc or doc["suggestion"] != "append":
            return None
        if require_ready and (doc["status"] != "ready" or not doc["source_indexed"]):
            return None
        docs[doc["id"]] = {"id": doc["id"], "version": doc["version"], "kb_id": kb_id}
    return docs


def reviewed_answer_refs(connection, gap_id, selected):
    """Allow closure on individually reviewed answers accessible to every original asker."""
    docs = appended_answer_refs(connection, gap_id)
    if docs and set(docs) == set(selected):
        return [docs[doc_id] for doc_id in selected]
    return None


def approval_generation(connection, references):
    result = []
    for reference in references:
        row = connection.execute(f"""
            SELECT d.id AS document_id,d.kb_id,d.version,{citations.PUBLICATION_FIELDS}
            FROM documents d {citations.PUBLICATION_JOINS}
            WHERE d.id=? AND d.kb_id=? AND d.version=? AND d.status='ready' AND d.source_indexed=1
        """, (reference["id"], reference["kb_id"], reference["version"])).fetchone()
        if row is None or citations.publication_reason(row):
            raise HTTPException(409, "补充文档未处于当前发布代，请退回后重新提交")
        result.append({key: row[key] for key in (
            "kb_id", "document_id", "version", "index_generation", "published_index_attempt_no",
        )})
    return sorted(result, key=lambda item: (item["kb_id"], item["document_id"]))


def record_revalidation(connection, gap_id, result, generation, evidence, reason, resolved_by=None, *, failed_cases=None):
    if failed_cases:
        evidence = {"references": evidence, "failed_cases": failed_cases}
    connection.execute("""
        UPDATE knowledge_gaps SET revalidation_result=?,revalidated_at=?,revalidation_generation=?,
            revalidation_evidence=?,revalidation_reason=?,resolved_by=? WHERE id=?
    """, (result, timestamp(), json.dumps(generation), json.dumps(evidence), reason, resolved_by, gap_id))


TRANSITIONS = {
    "start": ({"pending"}, "in_progress", "开始补充知识缺口"),
    "submit": ({"pending", "in_progress"}, "in_review", "提交知识缺口复核"),
    "approve": ({"in_review"}, "resolved", "复核关闭知识缺口"),
    "approve-manual": ({"in_review"}, "resolved", "人工确认关闭知识缺口"),
    "return": ({"in_review"}, "in_progress", "退回知识缺口补充"),
    "ignore": ({"pending", "in_progress", "in_review"}, "ignored", "忽略知识缺口"),
    "reopen": ({"resolved", "ignored"}, "pending", "重新打开知识缺口"),
    "assign": ({"pending", "in_progress", "in_review"}, "pending", "分派知识缺口"),
}


def check_transition(current, payload, is_admin, *, department_reviewer=False):
    action = payload.action
    if action == "start" and is_admin:
        raise HTTPException(403, "总管理员可直接补充并提交复核")
    department_review = current["rule_version"] == DEPARTMENT_RULE and (action in APPROVALS or (department_reviewer and action == "return"))
    if action not in {"start", "submit"} and not is_admin and not department_review:
        raise HTTPException(403, "此操作需要总管理员权限")
    if payload.revision != current["revision"]:
        raise HTTPException(409, "缺口已更新，请刷新后重试")
    allowed, next_status, audit_action = TRANSITIONS[action]
    if action == "submit" and current["rule_version"] == DEPARTMENT_RULE:
        allowed = allowed | {"in_review"}
    if current["workflow_status"] not in allowed:
        raise HTTPException(409, "当前状态无法执行此操作")
    note = redact(payload.note, limit=500)
    if not note and is_admin and action == "submit":
        note = "总管理员提交补充资料"
    if not note and action == "approve":
        note = "按原提问权限自动复验"
    if action in {"assign", "submit", "return", "ignore"} | APPROVALS and not note:
        raise HTTPException(422, "请填写处理说明")
    return next_status, audit_action, note


def transition(connection, current, payload, username, is_admin, *, approval=None, automated=False, department_reviewer=False):
    action = payload.action
    next_status, audit_action, note = check_transition(current, payload, is_admin, department_reviewer=department_reviewer)
    gap_id = current["id"]
    department = current["owner_department"]
    assignee = current["assigned_username"]
    if not automated and not is_admin and not department_reviewer and assignee and assignee != username:
        raise HTTPException(403, "此缺口已分派给其他管理员")
    original_refs = stored_document_refs(current)
    document_refs = original_refs
    submitted_by, submission_note = current["submitted_by"], current["submission_note"]
    if action == "return":
        if not any(person["username"] == submitted_by and person["department"] == department
                   for person in assignment_options(connection, gap_id)):
            raise HTTPException(409, "原补充人无法接收退回，请自行补充或重新分派")
        assignee = submitted_by
    if action == "assign":
        department = access.normalize_department(payload.department)
        if department == UNKNOWN_DEPARTMENT or department not in access.departments(connection):
            raise HTTPException(422, "请选择有效的责任部门")
        assignee = payload.assigned_username
        if assignee and not any(row["username"] == assignee and row["department"] == department
                                for row in assignment_options(connection, gap_id)):
            raise HTTPException(422, "请选择可以处理该缺口的在职部门管理员")
        if department == current["owner_department"] and assignee == current["assigned_username"]:
            raise HTTPException(409, "该部门已负责此缺口")
        document_refs = []
        submitted_by = submission_note = None
    if action == "start" and not note:
        note = current["note"]
    if action in {"start", "submit"} and not department and not is_admin:
        raise HTTPException(409, "请先分派责任部门")
    if action in {"submit"} | APPROVALS:
        viewer = access.Scope("admin") if is_admin else access.Scope(access.DEPARTMENT_ADMIN, department)
        document_refs = verify_document_refs(connection, gap_id, department, payload, original_refs,
                                             admin_submit=is_admin, viewer=viewer)
        if action == "submit":
            submitted_by, submission_note = username, note
    if action in APPROVALS and (approval is None or approval["references"] != document_refs):
        raise HTTPException(409, "补充文档已变化，请重新复验")
    now = timestamp()
    closed_at = now if next_status in {"resolved", "ignored"} else current["closed_at"]
    if action in {"assign", "reopen"}:
        closed_at = None
    stage = next_status if next_status in {"in_progress", "in_review"} else None
    primary = document_refs[0] if document_refs else {}
    stored_refs = json.dumps(document_refs) if document_refs and document_refs[0]["kb_id"] else None
    connection.execute("""
        UPDATE knowledge_gaps SET auto_review=NULL,status=?,open_stage=?,owner_department=?,assigned_username=?,note=?,document_id=?,document_version=?,
            document_refs=?,submitted_by=?,submission_note=?,closed_at=?,updated_at=?,updated_by=?,revision=revision+1 WHERE id=?
    """, ("pending" if stage else next_status, stage, department, assignee, note, primary.get("id"), primary.get("version"),
          stored_refs, submitted_by, submission_note, closed_at, now, username, gap_id))
    if approval is not None:
        if current["rule_version"] == DEPARTMENT_RULE:
            baseline = regression_baseline(connection, gap_id, current["regression_baseline"])
            connection.execute("UPDATE knowledge_gaps SET feedback_hold_at=NULL,regression_baseline=? WHERE id=?",
                               (json.dumps(baseline) if baseline else None, gap_id))
            connection.execute("UPDATE gap_occurrences SET resolution_notice=NULL WHERE gap_id=? AND resolution_notice IS NOT NULL",
                               (gap_id,))
            if approval.get("answers"):
                deliver_resolution(connection, gap_id, approval, baseline)
        reason = approval.get("reason") or (note if action == "approve-manual" else None)
        record_revalidation(connection, gap_id, approval["result"], approval["generation"], approval["evidence"],
                            reason, username)
    elif action in {"assign", "return", "submit", "reopen"}:
        connection.execute("""
            UPDATE knowledge_gaps SET revalidation_result=NULL,revalidated_at=NULL,revalidation_generation=NULL,
                revalidation_evidence=NULL,revalidation_reason=NULL,resolved_by=NULL WHERE id=?
        """, (gap_id,))
    return audit_action


def csv_cell(value):
    value = str(value)
    if re.match(r"^[\s\ufeff\u200b-\u200d]*[=+\-@]", unicodedata.normalize("NFKC", value)) or value.startswith(("\t", "\r", "\n")):
        return "'" + value
    return value


def export_csv(items):
    output = io.StringIO(newline="")
    writer = csv.writer(output)
    writer.writerow([
        "业务域", "主题", "频次", "涉及部门", "责任部门", "部门管理员", "状态", "关闭后新增", "触发来源",
        "建议补充的知识类型", "脱敏问题样例", "最近出现时间", "规则版本",
    ])
    for item in items:
        writer.writerow(map(csv_cell, [
            item["domain"], item["topic"], item["frequency"], "、".join(item["departments"]),
            item["owner_department"] or "待分派", "、".join(item["responsible_accounts"]),
            STATUS_NAMES[item["status"]], item["new_since_closed"],
            "、".join(f"{SOURCE_NAMES[key]} {count}" for key, count in item["sources"].items()),
            item["suggested_type"], " | ".join(item["samples"]), item["latest_at"], item["rule_version"],
        ]))
    return output.getvalue().encode("utf-8-sig")
