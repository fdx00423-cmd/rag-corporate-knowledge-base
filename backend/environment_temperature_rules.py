"""Extract explicit temperature rules from documents and store device rule snapshots."""
import hashlib
import json
import re
from pathlib import Path

from fastapi import HTTPException

import access
import sources


TABLE = "environment_temperature_rules"
ALARM_TABLE = "environment_temperature_alarm_rules"
SCHEMA = """
CREATE TABLE IF NOT EXISTS environment_temperature_rules (
    device_id VARCHAR(32) NOT NULL PRIMARY KEY,
    rule_snapshot TEXT NOT NULL,
    FOREIGN KEY (device_id) REFERENCES environment_devices(id) ON DELETE CASCADE
);
CREATE TABLE IF NOT EXISTS environment_temperature_alarm_rules (
    alarm_id VARCHAR(32) NOT NULL PRIMARY KEY,
    rule_snapshot TEXT NOT NULL,
    FOREIGN KEY (alarm_id) REFERENCES environment_alarms(id) ON DELETE CASCADE
);
"""
EXAMPLE = Path(__file__).with_name("examples") / "办公环境温度报警规则示例.md"
MAX_RULES = 100
MAX_INLINE_BYTES = 512 * 1024

_NUMBER = r"(?P<temperature>-?\d{1,2}(?:\.\d{1,2})?)\s*(?:℃|°\s*C)"
_DURATION = r"(?P<duration>\d{1,5})\s*(?P<unit>分钟|秒)"
_FIELDS = re.compile(
    r"^[ \t]*(?:[-*][ \t]+)?规则名称[ \t]*[：:][ \t]*(?P<name>[^\r\n]{1,80})\r?\n"
    r"(?:[ \t]*(?:[-*][ \t]+)?用途[ \t]*[：:][ \t]*(?P<demo>仅限模拟)[ \t]*\r?\n)?"
    r"[ \t]*(?:[-*][ \t]+)?温度报警上限[ \t]*[：:][ \t]*" + _NUMBER + r"[ \t]*\r?\n"
    r"[ \t]*(?:[-*][ \t]+)?持续超限时间[ \t]*[：:][ \t]*" + _DURATION + r"[ \t]*$",
    re.MULTILINE,
)
_SENTENCE = re.compile(
    r"^[ \t]*(?:[-*][ \t]+)?(?:当)?(?:环境|室内|办公室)?温度(?:严格)?(?:超过|高于|大于)[ \t]*"
    + _NUMBER + r"[ \t]*[，,、]?[ \t]*持续[ \t]*" + _DURATION
    + r"[ \t]*(?:后|时)?[ \t]*(?:触发|发出)?(?:温度|高温)?报警[。.]?[ \t]*$",
    re.MULTILINE,
)


def parse_rules(text):
    for pattern in (_FIELDS, _SENTENCE):
        for match in pattern.finditer(text):
            values = match.groupdict()
            threshold = float(values["temperature"])
            duration = int(values["duration"]) * (60 if values["unit"] == "分钟" else 1)
            if -40 <= threshold < 85 and 0 <= duration <= 86400:
                yield {
                    "name": (values.get("name") or "温度超限报警").strip(),
                    "threshold": threshold,
                    "hold_seconds": duration,
                    "demo_only": bool(values.get("demo")),
                    "excerpt": match[0].strip(),
                }


def document_sections(connection, document):
    if Path(document["filename"]).suffix.lower() in (".md", ".markdown", ".txt"):
        row = connection.execute(
            "SELECT content FROM documents WHERE id=? AND length(content)<=?", (document["id"], MAX_INLINE_BYTES)
        ).fetchone()
        if row is not None:
            try:
                for section in sources.sections(document["filename"], row["content"]):
                    yield sources.label(section.locator), section.text.replace("\r\n", "\n").replace("\r", "\n")
            except sources.DocumentContentError:
                pass
            return
    if document["status"] == "ready" and document["source_indexed"]:
        for chunk in connection.execute("""
            SELECT locator,excerpt FROM document_chunks WHERE document_id=? AND version=? ORDER BY chunk_id
        """, (document["id"], document["version"])):
            yield sources.label(json.loads(chunk["locator"])), chunk["excerpt"].replace("\r\n", "\n").replace("\r", "\n")


def candidates(connection, kb_id, scope, document_id=None):
    predicate, args = access.predicate(scope)
    docs = connection.execute(f"""
        SELECT d.id,d.filename,d.version,d.content_digest,d.status,d.source_indexed FROM documents d
        WHERE d.kb_id=? AND d.status<>'deleting' AND {predicate} AND (? IS NULL OR d.id=?)
        ORDER BY d.filename,d.id
    """, (kb_id, *args, document_id, document_id)).fetchall()
    rules = {}
    for document in docs:
        for rule in document_rules(connection, document):
            rules[rule["id"]] = rule
            if len(rules) == MAX_RULES:
                return list(rules.values())
    return list(rules.values())


def document_rules(connection, document):
    for location, text in document_sections(connection, document):
        for rule in parse_rules(text):
            content = [document["id"], document["version"], document["content_digest"], location, rule["excerpt"]]
            rule_id = hashlib.sha256(json.dumps(content, ensure_ascii=False).encode()).hexdigest()
            yield {
                **rule, "id": rule_id, "document_id": document["id"], "filename": document["filename"],
                "location": location, "version": document["version"], "content_digest": document["content_digest"],
            }


def resolve(connection, kb_id, scope, selection, mode):
    if not kb_id:
        raise HTTPException(422, "请先关联知识库")
    rule = next((rule for rule in candidates(connection, kb_id, scope, selection.document_id)
                 if rule["id"] == selection.id), None)
    if rule is None:
        raise HTTPException(409, "来源资料已更新或不可用，请刷新规则列表后重新选择")
    if rule["demo_only"] and mode != "demo":
        raise HTTPException(422, "此规则仅限模拟设备使用")
    return rule


def configured(connection, device_id):
    row = connection.execute(f"SELECT rule_snapshot FROM {TABLE} WHERE device_id=?", (device_id,)).fetchone()
    return json.loads(row["rule_snapshot"]) if row else None


def store(connection, device_id, rule):
    connection.execute(f"DELETE FROM {TABLE} WHERE device_id=?", (device_id,))
    if rule is not None:
        connection.execute(f"INSERT INTO {TABLE}(device_id,rule_snapshot) VALUES(?,?)", (device_id, json.dumps(rule, ensure_ascii=False)))


def record_alarm_rule(connection, alarm_id, rule):
    connection.execute(f"INSERT INTO {ALARM_TABLE}(alarm_id,rule_snapshot) VALUES(?,?)",
                       (alarm_id, json.dumps(rule, ensure_ascii=False)))


def rule_details(rule):
    return {key: value for key, value in rule.items() if key != "content_digest"}


def effective_rule(connection, device, saved):
    """Follow the selected rule within its original document and knowledge base."""
    if saved is None:
        return None, False
    doc = connection.execute("""
        SELECT id,filename,version,content_digest,status,source_indexed FROM documents
        WHERE kb_id=? AND id=? AND status<>'deleting'
    """, (device["kb_id"], saved["document_id"])).fetchone()
    if doc is not None:
        if all(doc[key] == saved[key] for key in ("filename", "version", "content_digest")):
            return saved, False
        matches = {rule["id"]: rule for rule in document_rules(connection, doc)
                   if rule["name"] == saved["name"]}
        if len(matches) == 1:
            rule = next(iter(matches.values()))
            if device["mode"] == "demo" or not rule["demo_only"]:
                return rule, False
    return saved, True
