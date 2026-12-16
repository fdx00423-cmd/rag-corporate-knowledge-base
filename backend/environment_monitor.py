"""Device telemetry and the administrator's environment monitoring workbench."""
import hashlib
import json
import time
from contextlib import contextmanager
from typing import Annotated, Literal
from uuid import uuid4

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from fastapi.concurrency import run_in_threadpool
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

import db
import org_policy
import access
import environment_analysis as analysis
import environment_notices as notices
import environment_security as security
import environment_temperature_rules as temperature_rules
import environment_work_orders as orders

SAMPLE_INTERVAL = 2
OFFLINE_AFTER = 15
MAX_SAMPLE_GAP = 8
READING_RETENTION = 7 * 24 * 60 * 60
TABLES = ("environment_devices", "environment_readings", "environment_alarms",
          temperature_rules.TABLE, temperature_rules.ALARM_TABLE, *notices.TABLES, *orders.TABLES, *security.TABLES)
METRICS = (
    ("temperature", "温度", "℃", "temperature_limit"),
    ("humidity", "相对湿度", "%RH", "humidity_limit"),
)
SCHEMA = """
CREATE TABLE IF NOT EXISTS environment_devices (
    id VARCHAR(32) NOT NULL PRIMARY KEY,
    name VARCHAR(80) NOT NULL,
    location VARCHAR(120) NOT NULL,
    mode VARCHAR(12) NOT NULL,
    secret_hash VARCHAR(64),
    kb_id VARCHAR(128),
    temperature_limit DOUBLE NOT NULL,
    humidity_limit DOUBLE NOT NULL,
    hold_seconds INTEGER NOT NULL,
    temperature_since DOUBLE,
    humidity_since DOUBLE,
    last_seen DOUBLE,
    last_cleanup DOUBLE
);
CREATE TABLE IF NOT EXISTS environment_readings (
    device_id VARCHAR(32) NOT NULL,
    received_at DOUBLE NOT NULL,
    temperature DOUBLE NOT NULL,
    humidity DOUBLE NOT NULL,
    PRIMARY KEY (device_id, received_at),
    FOREIGN KEY (device_id) REFERENCES environment_devices(id) ON DELETE CASCADE
);
CREATE TABLE IF NOT EXISTS environment_alarms (
    id VARCHAR(32) NOT NULL PRIMARY KEY,
    device_id VARCHAR(32) NOT NULL,
    metric VARCHAR(16) NOT NULL,
    opened_at DOUBLE NOT NULL,
    recovered_at DOUBLE,
    reading DOUBLE NOT NULL,
    threshold_value DOUBLE NOT NULL,
    location VARCHAR(120) NOT NULL,
    device_name VARCHAR(80) NOT NULL,
    resolved_at DOUBLE,
    resolved_by VARCHAR(255),
    resolution VARCHAR(500),
    FOREIGN KEY (device_id) REFERENCES environment_devices(id) ON DELETE CASCADE
);
"""

Label = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=80)]
Location = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=120)]


class Payload(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)


class TemperatureRuleSelection(Payload):
    document_id: str = Field(min_length=1, max_length=128)
    id: str = Field(pattern=r"^[a-f0-9]{64}$")


class ExampleRuleUpload(Payload):
    kb_id: str = Field(min_length=1, max_length=128)


class Settings(Payload):
    name: Label
    location: Location
    kb_id: str | None = Field(default=None, min_length=1, max_length=128)
    temperature_limit: float = Field(default=30, ge=-40, le=85)
    humidity_limit: float = Field(default=70, ge=0, le=100)
    hold_seconds: int = Field(default=10, ge=0, le=600)
    temperature_rule: TemperatureRuleSelection | None = None


class Registration(Settings):
    mode: Literal["live", "demo"]
    credential_account_id: int | None = Field(default=None, gt=0)


class KeyIssue(Payload):
    account_id: int | None = Field(default=None, gt=0)
    ttl_seconds: int = Field(default=security.KEY_TTL, ge=300, le=2592000)


class DeviceStatus(Payload):
    enabled: bool


class Reading(Payload):
    temperature: float = Field(ge=-40, le=85)
    humidity: float = Field(ge=0, le=100)

    @model_validator(mode="before")
    @classmethod
    def reject_boolean_readings(cls, values):
        if isinstance(values, dict) and any(isinstance(values.get(k), bool) for k in ("temperature", "humidity")):
            raise ValueError("温湿度必须是数字")
        return values


class Resolution(Payload):
    note: orders.Text
    cause: orders.Cause | None = None


def schema_statements():
    return [statement.strip() for statement in (SCHEMA + temperature_rules.SCHEMA + orders.SCHEMA).split(";") if statement.strip()]


def init_sqlite(connection):
    for statement in schema_statements():
        connection.execute(statement)
    connection.execute("CREATE INDEX IF NOT EXISTS environment_alarm_history ON environment_alarms(device_id, opened_at)")
    connection.execute("CREATE INDEX IF NOT EXISTS environment_alarm_open ON environment_alarms(device_id, recovered_at)")
    notices.init_sqlite(connection)
    security.init_sqlite(connection)


@contextmanager
def connection_for_environment(*, write=False):
    with db.connect() as connection:
        if db.mysql_enabled():
            placeholders = ",".join("?" for _ in TABLES)
            names = {row[0] for row in connection.execute(f"""
                SELECT table_name FROM information_schema.tables WHERE table_schema=DATABASE()
                AND table_name IN ({placeholders})
            """, TABLES)}
            if names != set(TABLES):
                raise HTTPException(503, "请先完成环境监测的 MySQL 迁移")
            columns = {row[1] for row in connection.execute('PRAGMA table_info(environment_devices)')}
            if not security.DEVICE_COLUMNS.keys() <= columns:
                raise HTTPException(503, "请先完成环境监测安全迁移")
        connection.execute("BEGIN IMMEDIATE" if write else "BEGIN")
        yield connection


def digest(secret):
    return hashlib.sha256(secret.encode()).hexdigest()


def get_device(connection, device_id):
    return connection.execute("SELECT * FROM environment_devices WHERE id=?", (device_id,)).fetchone()


def require_device(connection, device_id):
    row = get_device(connection, device_id)
    if row is None:
        raise HTTPException(404, "设备不存在")
    return row


def public_device(connection, row, now):
    data = {key: row[key] for key in ("id", "name", "location", "mode", "kb_id", "temperature_limit",
                                     "humidity_limit", "hold_seconds", "last_seen", "enabled", "key_expires_at", "credential_account_id")}
    rule = temperature_rules.configured(connection, row["id"])
    rule, stale = temperature_rules.effective_rule(connection, row, rule)
    data["temperature_rule"] = (temperature_rules.rule_details(rule) | {"stale": stale}) if rule else None
    data["online"] = row["mode"] == "live" and row["last_seen"] is not None and now - row["last_seen"] <= OFFLINE_AFTER
    return data


def record_reading(connection, device, reading, now):
    device_id = device["id"]
    previous = device["last_seen"]
    if previous is not None and now - previous < 0.75:
        security.reject('sample_interval_exceeded',429,retry=0.75-(now-previous))
    connection.execute("""
        INSERT INTO environment_readings(device_id,received_at,temperature,humidity) VALUES(?,?,?,?)
    """, (device_id, now, reading.temperature, reading.humidity))
    ongoing = {row["metric"]: row["id"] for row in connection.execute("""
        SELECT id,metric FROM environment_alarms WHERE device_id=? AND recovered_at IS NULL
    """, (device_id,))}
    saved = temperature_rules.configured(connection, device_id)
    temperature_rule, _ = temperature_rules.effective_rule(connection, device, saved)
    temperature_changed = False
    if temperature_rule != saved:
        temperature_changed = any(saved[key] != temperature_rule[key] for key in ("threshold", "hold_seconds"))
        connection.execute(f"UPDATE {temperature_rules.TABLE} SET rule_snapshot=? WHERE device_id=? AND rule_snapshot=?",
                           (json.dumps(temperature_rule, ensure_ascii=False), device_id, json.dumps(saved, ensure_ascii=False)))
    starts = []
    for metric, _, _, limit in METRICS:
        rule = temperature_rule if metric == "temperature" else None
        value = getattr(reading, metric)
        threshold = rule["threshold"] if rule else device[limit]
        hold_seconds = rule["hold_seconds"] if rule else device["hold_seconds"]
        started = None if metric == "temperature" and temperature_changed else device[metric + "_since"]
        if value <= threshold:
            if alarm_id := ongoing.pop(metric, None):
                connection.execute("UPDATE environment_alarms SET recovered_at=? WHERE id=?", (now, alarm_id))
            started = None
        else:
            if started is None or previous is None or now - previous > MAX_SAMPLE_GAP:
                started = now
            if metric not in ongoing and now - started >= hold_seconds:
                alarm_id = uuid4().hex
                connection.execute("""
                    INSERT INTO environment_alarms
                      (id,device_id,metric,opened_at,reading,threshold_value,location,device_name)
                    VALUES(?,?,?,?,?,?,?,?)
                """, (alarm_id, device_id, metric, now, value, threshold, device["location"], device["name"]))
                if rule:
                    temperature_rules.record_alarm_rule(connection, alarm_id, rule)
                orders.opened(connection, device, alarm_id, now)
                ongoing[metric] = alarm_id
        starts.append(started)

    cleanup = device["last_cleanup"]
    if cleanup is None or now - cleanup >= 3600:
        connection.execute("DELETE FROM environment_readings WHERE device_id=? AND received_at<?",
                           (device_id, now - READING_RETENTION))
        cleanup = now
    connection.execute("""
        UPDATE environment_devices SET temperature_since=?,humidity_since=?,last_seen=?,last_cleanup=? WHERE id=?
    """, (*starts, now, cleanup, device_id))
    return {"alarm_ids": sorted(ongoing.values()), "sample_interval_seconds": SAMPLE_INTERVAL}


def require_alarm(connection, device_id, alarm_id):
    row = connection.execute("SELECT * FROM environment_alarms WHERE device_id=? AND id=?",
                             (device_id, alarm_id)).fetchone()
    if row is None:
        raise HTTPException(404, "报警不存在")
    return row


def build_router(admin, current_user, fresh_role, require_kb, ask, index_lock, insert_document_upload):
    router = APIRouter(prefix="/api/environment", tags=["环境监测"])

    async def write_budget(request: Request, actor=Depends(current_user)):
        try:
            payload = await request.json()
        except ValueError:
            payload = {}
        await run_in_threadpool(security.account_budget,request,actor,
                               kb_id=payload.get('kb_id') if isinstance(payload,dict) else None,
                               sampling=request.url.path.endswith('/simulate'))

    async def signed_device(request: Request):
        return await security.authenticate_device(request)

    def require_admin(connection, actor):
        scope = fresh_role(connection, actor)
        if scope != "admin":
            raise HTTPException(403, "需要总管理员权限")
        return scope

    def accessible_alarm(connection, device_id, alarm_id, actor, *, team=False):
        scope = fresh_role(connection, actor)
        alarm = require_alarm(connection, device_id, alarm_id)
        department = notices.department_for(scope) if team else None
        if scope != "admin" and not org_policy.device_access(connection, scope, device_id) and not notices.visible_device(
                connection, alarm_id, actor["id"], department):
            raise HTTPException(404, "报警不存在")
        return alarm

    @router.get("/notification-owners")
    def notification_owners(actor=Depends(current_user)):
        with connection_for_environment() as connection:
            scope = fresh_role(connection, actor)
            if scope != "admin":
                org_policy.require(scope in access.DEPARTMENT_ROLES and scope.department)
                return db.rows(connection.execute("""SELECT id,username,department FROM users WHERE active=1
                    AND role='user' AND department_admin IN (0,1) AND department=? ORDER BY username,id""",
                    (scope.department,)))
            return db.rows(connection.execute("SELECT id,username,department FROM users WHERE active=1 ORDER BY username,id"))

    @router.get("/notifications")
    def inbox(alarm_id: str | None = Query(None, max_length=32),
              offset: int = Query(0, ge=0), actor=Depends(current_user)):
        with connection_for_environment() as connection:
            department = notices.department_for(fresh_role(connection, actor))
            return notices.inbox(connection, actor["id"], alarm_id, 0 if alarm_id else offset, department=department)

    @router.get("/notifications/unread")
    def unread(actor=Depends(current_user)):
        with connection_for_environment() as connection:
            department = notices.department_for(fresh_role(connection, actor))
            return {"count": notices.unread_count(connection, actor["id"], department=department)}

    @router.post("/notifications/{alarm_id}/read", status_code=204, dependencies=[Depends(write_budget)])
    def read_notification(alarm_id: str, actor=Depends(current_user)):
        with connection_for_environment(write=True) as connection:
            department = notices.department_for(fresh_role(connection, actor))
            notices.read_for(connection, alarm_id, actor["id"], department, time.time())

    @router.get("/work-orders")
    def work_orders(mode: Literal["live", "demo"] = "live", state: orders.State | None = None,
                    attention: bool = False, offset: int = Query(0, ge=0), actor=Depends(admin)):
        with connection_for_environment() as connection:
            require_admin(connection, actor)
            return orders.queue(connection, mode, state, attention, offset, time.time())

    @router.get("/analysis/repeats")
    def repeat_analysis(days: int = Query(7, ge=1, le=30), mode: Literal["live", "demo"] = "live",
                        actor=Depends(admin)):
        with connection_for_environment() as connection:
            require_admin(connection, actor)
            start, end = analysis.window(time.time(), days)
            return analysis.summary(connection, mode, start, end)

    @router.get("/analysis/repeats/{device_id}")
    def repeat_details(device_id: str, metric: Literal["temperature", "humidity"],
                       location: str = Query(min_length=1, max_length=120),
                       days: int = Query(7, ge=1, le=30), mode: Literal["live", "demo"] = "live",
                       as_of: float | None = Query(None, ge=0, allow_inf_nan=False),
                       offset: int = Query(0, ge=0), actor=Depends(admin)):
        with connection_for_environment() as connection:
            require_admin(connection, actor)
            if require_device(connection, device_id)["mode"] != mode:
                raise HTTPException(404, "所选数据来源中没有此设备")
            start, end = analysis.window(time.time(), days, as_of)
            return analysis.details(connection, device_id, location, metric, start, end, offset)

    @router.get("/temperature-rules")
    def list_temperature_rules(kb_id: str = Query(min_length=1, max_length=128), actor=Depends(admin)):
        with connection_for_environment() as connection:
            scope = require_admin(connection, actor)
            require_kb(connection, kb_id, actor)
            return [temperature_rules.rule_details(rule) for rule in temperature_rules.candidates(connection, kb_id, scope)]

    @router.post("/temperature-rules/example", status_code=202, dependencies=[Depends(write_budget)])
    def import_example(payload: ExampleRuleUpload, actor=Depends(admin)):
        example = temperature_rules.EXAMPLE
        with index_lock, connection_for_environment(write=True) as connection:
            require_admin(connection, actor)
            require_kb(connection, payload.kb_id, actor)
            result = insert_document_upload(
                connection, kb_id=payload.kb_id, filename=example.name, content=example.read_bytes(),
                classification="shared", department=None, source_url=None,
            )
            db.audit(connection, actor["username"], "environment_temperature_rule_example_imported", result["id"])
            return result

    @router.get("/devices")
    def list_devices(actor=Depends(admin)):
        with connection_for_environment() as connection:
            require_admin(connection, actor)
            now = time.time()
            devices = connection.execute("SELECT * FROM environment_devices ORDER BY name,id").fetchall()
            return [public_device(connection, row, now) for row in devices]

    @router.post("/devices", status_code=201, dependencies=[Depends(write_budget)])
    def register(payload: Registration, response: Response, actor=Depends(admin)):
        device_id = uuid4().hex
        with connection_for_environment(write=True) as connection:
            scope = require_admin(connection, actor)
            if payload.kb_id:
                kb = require_kb(connection, payload.kb_id, actor)
                tenant = kb['tenant_id']
            else:
                tenant = 'local'
            connection.execute("""
                INSERT INTO environment_devices(id,name,location,mode,secret_hash,kb_id,temperature_limit,
                                                humidity_limit,hold_seconds) VALUES(?,?,?,?,?,?,?,?,?)
            """, (device_id, payload.name, payload.location, payload.mode, None,
                  payload.kb_id, payload.temperature_limit, payload.humidity_limit, payload.hold_seconds))
            connection.execute('UPDATE environment_devices SET tenant_id=? WHERE id=?',(tenant,device_id))
            if payload.temperature_rule:
                rule = temperature_rules.resolve(connection, payload.kb_id, scope, payload.temperature_rule, payload.mode)
                temperature_rules.store(connection, device_id, rule)
            issued = security.issue(connection,device_id,payload.credential_account_id or actor['id']) if payload.mode=='live' else {'device_key':None}
            db.audit(connection, actor["username"], "environment_device_created", device_id)
            response.headers["Cache-Control"] = "no-store"
            return {**public_device(connection, require_device(connection, device_id), time.time()), **issued}

    @router.put("/devices/{device_id}", dependencies=[Depends(write_budget)])
    def save_settings(device_id: str, payload: Settings, actor=Depends(admin)):
        with connection_for_environment(write=True) as connection:
            scope = require_admin(connection, actor)
            device = require_device(connection, device_id)
            if payload.kb_id:
                kb = require_kb(connection, payload.kb_id, actor)
                if kb['tenant_id'] != device['tenant_id']:
                    raise HTTPException(409, '设备不能跨租户移动，请在目标租户重新登记')
            old_rule = temperature_rules.configured(connection, device_id)
            same_kb = payload.kb_id == device["kb_id"]
            selection = payload.temperature_rule
            rule = None
            if same_kb and "temperature_rule" not in payload.model_fields_set:
                rule = old_rule
            elif selection:
                if same_kb and old_rule and (selection.document_id, selection.id) == (old_rule["document_id"], old_rule["id"]):
                    rule = old_rule
                else:
                    rule = temperature_rules.resolve(connection, payload.kb_id, scope, selection, device["mode"])
            if rule != old_rule:
                temperature_rules.store(connection, device_id, rule)
            temperature_changed = rule != old_rule or (rule is None and
                (device["temperature_limit"], device["hold_seconds"]) != (payload.temperature_limit, payload.hold_seconds))
            humidity_changed = (device["humidity_limit"], device["hold_seconds"]) != (
                payload.humidity_limit, payload.hold_seconds)
            connection.execute("""
                UPDATE environment_devices SET name=?,location=?,kb_id=?,temperature_limit=?,humidity_limit=?,
                    hold_seconds=?,temperature_since=?,humidity_since=? WHERE id=?
            """, (payload.name, payload.location, payload.kb_id, payload.temperature_limit, payload.humidity_limit,
                  payload.hold_seconds, None if temperature_changed else device["temperature_since"],
                  None if humidity_changed else device["humidity_since"], device_id))
            db.audit(connection, actor["username"], "environment_device_updated", device_id)
            return public_device(connection, require_device(connection, device_id), time.time())

    @router.get("/devices/{device_id}/notification-settings")
    def notice_settings(device_id: str, actor=Depends(admin)):
        with connection_for_environment() as connection:
            require_admin(connection, actor)
            require_device(connection, device_id)
            return {**notices.policy(connection, device_id), "smtp_ready": notices.MailConfig.from_env() is not None}

    @router.put("/devices/{device_id}/notification-settings", dependencies=[Depends(write_budget)])
    def update_notice_settings(device_id: str, payload: notices.NoticePolicy, actor=Depends(admin)):
        with connection_for_environment(write=True) as connection:
            require_admin(connection, actor)
            device = require_device(connection, device_id)
            dept = org_policy.device_department(connection, device_id)
            if dept and payload.owner_id is not None:
                org_policy.require(org_policy.member(connection, payload.owner_id, dept), "请选择点位所属部门人员", 422)
            result = notices.save_policy(connection, device_id, device["mode"], payload)
            if payload.owner_id is not None:
                orders.dispatch_waiting(connection, time.time(), device_id=device_id)
            db.audit(connection, actor["username"], "environment_notification_settings_changed", device_id)
            return result

    @router.post("/devices/{device_id}/key", dependencies=[Depends(write_budget)])
    def rotate_key(device_id: str, response: Response, payload: KeyIssue | None = None, actor=Depends(admin)):
        with connection_for_environment(write=True) as connection:
            require_admin(connection, actor)
            device = require_device(connection, device_id)
            if device["mode"] != "live":
                raise HTTPException(409, "模拟设备无需密钥")
            payload = payload or KeyIssue()
            issued = security.issue(connection,device_id,payload.account_id or device['credential_account_id'] or actor['id'],ttl=payload.ttl_seconds)
            db.audit(connection, actor["username"], "environment_device_key_rotated", device_id)
        response.headers["Cache-Control"] = "no-store"
        return issued

    @router.delete('/devices/{device_id}/key', status_code=204, dependencies=[Depends(write_budget)])
    def revoke_key(device_id: str, actor=Depends(admin)):
        with connection_for_environment(write=True) as connection:
            require_admin(connection,actor)
            require_device(connection,device_id)
            connection.execute('UPDATE environment_devices SET secret_hash=NULL,secret_ciphertext=NULL,key_expires_at=NULL WHERE id=?',(device_id,))
            db.audit(connection,actor['username'],'environment_device_key_revoked',device_id)

    @router.patch('/devices/{device_id}/status', dependencies=[Depends(write_budget)])
    def device_status(device_id: str, payload: DeviceStatus, actor=Depends(admin)):
        with connection_for_environment(write=True) as connection:
            require_admin(connection,actor)
            require_device(connection,device_id)
            connection.execute('UPDATE environment_devices SET enabled=? WHERE id=?',(int(payload.enabled),device_id))
            db.audit(connection,actor['username'],'environment_device_status_changed',device_id)
            return public_device(connection, require_device(connection, device_id), time.time())

    @router.get("/devices/{device_id}")
    def snapshot(device_id: str, source_limit: int = Query(default=60, ge=1, le=300),
                 since_sample: float | None = None, actor=Depends(admin)):
        with connection_for_environment() as connection:
            require_admin(connection, actor)
            device = require_device(connection, device_id)
            if since_sample is not None and device["last_seen"] == since_sample:
                return Response(status_code=204, headers={"Cache-Control": "no-store"})
            now = time.time()
            readings = list(reversed(db.rows(connection.execute("""
                SELECT received_at,temperature,humidity FROM environment_readings
                WHERE device_id=? AND received_at>=? ORDER BY received_at DESC LIMIT ?
            """, (device_id, now - READING_RETENTION, source_limit)))))
            rows = connection.execute(f"""
                SELECT {orders.ORDER_COLUMNS}, r.rule_snapshot FROM environment_alarms a
                {orders.ORDER_JOINS}
                LEFT JOIN environment_temperature_alarm_rules r ON r.alarm_id=a.id
                WHERE a.device_id=?
                ORDER BY CASE WHEN a.recovered_at IS NULL THEN 0 ELSE 1 END, a.opened_at DESC, a.id DESC LIMIT 50
            """, (device_id,)).fetchall()
            status = notices.status_by_alarm(connection, [row["id"] for row in rows])
            alarms = []
            for row in rows:
                alarm = orders.public_summary(row, now)
                alarm["notification"] = status.get(row["id"])
                rule = row["rule_snapshot"]
                alarm["temperature_rule"] = temperature_rules.rule_details(json.loads(rule)) if rule else None
                alarms.append(alarm)
            return {"device": public_device(connection, device, now), "readings": readings, "alarms": alarms}

    @router.post("/devices/{device_id}/telemetry")
    def telemetry(device_id: str, payload: Reading, credential=Depends(signed_device)):
        with connection_for_environment(write=True) as connection:
            return record_reading(connection, security.recheck(connection,credential), payload, time.time())

    @router.post("/devices/{device_id}/simulate", dependencies=[Depends(write_budget)])
    def simulate(device_id: str, payload: Reading, actor=Depends(admin)):
        with connection_for_environment(write=True) as connection:
            require_admin(connection, actor)
            device = require_device(connection, device_id)
            if device["mode"] != "demo":
                raise HTTPException(409, "请在模拟设备中录入模拟数据")
            return record_reading(connection, device, payload, time.time())

    @router.get("/devices/{device_id}/alarms/{alarm_id}/work-order")
    def get_work_order(device_id: str, alarm_id: str, actor=Depends(current_user)):
        with connection_for_environment() as connection:
            accessible_alarm(connection, device_id, alarm_id, actor, team=True)
            is_admin = fresh_role(connection, actor) == "admin"
            return orders.detail(connection, orders.order_row(connection, alarm_id), actor, is_admin, time.time())

    @router.patch("/devices/{device_id}/alarms/{alarm_id}/work-order", dependencies=[Depends(write_budget)])
    def change_work_order(device_id: str, alarm_id: str, payload: orders.Change, actor=Depends(current_user)):
        with connection_for_environment(write=True) as connection:
            accessible_alarm(connection, device_id, alarm_id, actor)
            is_admin = fresh_role(connection, actor) == "admin"
            return orders.change(connection, orders.order_row(connection, alarm_id), actor, is_admin, payload, time.time())

    @router.post("/devices/{device_id}/alarms/{alarm_id}/resolve", dependencies=[Depends(write_budget)])
    def resolve(device_id: str, alarm_id: str, payload: Resolution, actor=Depends(current_user)):
        with connection_for_environment(write=True) as connection:
            accessible_alarm(connection, device_id, alarm_id, actor)
            row = orders.order_row(connection, alarm_id)
            submission = orders.Change(action="submit", revision=row["revision"], note=payload.note, cause=payload.cause)
            return orders.change(connection, row, actor, fresh_role(connection, actor) == "admin", submission, time.time())

    @router.post("/devices/{device_id}/alarms/{alarm_id}/guidance", dependencies=[Depends(write_budget)])
    async def guidance(device_id: str, alarm_id: str, actor=Depends(current_user)):
        def prepare():
            with connection_for_environment() as connection:
                alarm = accessible_alarm(connection, device_id, alarm_id, actor, team=True)
                device = require_device(connection, device_id)
                if not device["kb_id"]:
                    raise HTTPException(409, "请在设备配置中关联知识库")
                require_kb(connection, device["kb_id"], actor)
                _, label, unit, _ = next(item for item in METRICS if item[0] == alarm["metric"])
                mode = "模拟演示" if device["mode"] == "demo" else "真实采集"
                question = (
                    f"在{mode}场景中，{alarm['location']}的{alarm['device_name']}报告{label}超限，"
                    f"报警读数为 {alarm['reading']:g}{unit}，报警上限为 {alarm['threshold_value']:g}{unit}。"
                    "根据知识库中的环境异常处理流程，先检查哪些项目，应采取哪些措施，什么时候需要报修？"
                )
                point = "模拟点位" if device["mode"] == "demo" else "现场点位"
                return device["kb_id"], question, f"{point}{label}超限后应如何处理？"

        kb_id, question, general_question = await run_in_threadpool(prepare)
        answer = await ask(kb_id, question, actor)
        if answer["citation_status"] != "withheld" or (answer.get("disposition") or {}).get("type") != "refuse":
            return answer

        # Recheck the alarm and its current book before asking a narrower question.
        if await run_in_threadpool(prepare) != (kb_id, question, general_question):
            raise HTTPException(409, "报警关联的知识库已变更，请重新查询")
        general = await ask(kb_id, general_question, actor, conversation_id=answer["conversation_id"])
        if general["citation_status"] == "verified" and general["citations"]:
            return {**general, "general_guidance": True}
        return answer

    return router
