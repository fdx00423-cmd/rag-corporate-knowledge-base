"""Stored alarm assignments, inbox messages and optional SMTP delivery."""
from gaps import UNKNOWN_DEPARTMENT
import logging
import os
import re
import smtplib
import sqlite3
import ssl
import time
from dataclasses import dataclass
from email.message import EmailMessage
from email.utils import formatdate
from urllib.parse import urlsplit, urlunsplit

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

log = logging.getLogger(__name__)
TABLES = ("environment_notice_settings", "environment_alarm_owners", "environment_notices", "environment_notice_reads")
SCHEMA = """
CREATE TABLE IF NOT EXISTS environment_notice_settings (
    device_id VARCHAR(32) NOT NULL PRIMARY KEY,
    owner_id BIGINT NOT NULL,
    recipient_email VARCHAR(254),
    reminder_seconds INTEGER,
    FOREIGN KEY (device_id) REFERENCES environment_devices(id) ON DELETE CASCADE
);
CREATE TABLE IF NOT EXISTS environment_alarm_owners (
    alarm_id VARCHAR(32) NOT NULL PRIMARY KEY,
    owner_id BIGINT NOT NULL,
    recipient_email VARCHAR(254),
    reminder_at DOUBLE,
    FOREIGN KEY (alarm_id) REFERENCES environment_alarms(id) ON DELETE CASCADE
);
CREATE TABLE IF NOT EXISTS environment_notices (
    alarm_id VARCHAR(32) NOT NULL,
    kind VARCHAR(12) NOT NULL,
    created_at DOUBLE NOT NULL,
    read_at DOUBLE,
    email_state VARCHAR(12) NOT NULL,
    email_attempts INTEGER NOT NULL DEFAULT 0,
    email_due_at DOUBLE,
    PRIMARY KEY (alarm_id, kind),
    FOREIGN KEY (alarm_id) REFERENCES environment_alarm_owners(alarm_id) ON DELETE CASCADE
);
CREATE TABLE IF NOT EXISTS environment_notice_reads (
    alarm_id VARCHAR(32) NOT NULL, kind VARCHAR(12) NOT NULL, user_id BIGINT NOT NULL,
    read_at DOUBLE NOT NULL,
    PRIMARY KEY (alarm_id,kind,user_id),
    FOREIGN KEY (alarm_id,kind) REFERENCES environment_notices(alarm_id,kind) ON DELETE CASCADE
);
"""
DEFAULT_POLICY = {"owner_id": None, "owner_username": None, "recipient_email": None, "reminder_seconds": 900}
MAX_ATTEMPTS = 3
LEASE_SECONDS = 180

# Accept a single conventional mailbox. Prevent lists, display names and control characters.
MAILBOX = re.compile(r"[A-Za-z0-9_+!#$%&'*=/^{}`~|?-]+(?:\.[A-Za-z0-9_+!#$%&'*=/^{}`~|?-]+)*"
                     r"@[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?"
                     r"(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)+", re.ASCII)


class NoticePolicy(BaseModel):
    model_config = ConfigDict(extra="forbid")
    owner_id: int | None = Field(None, gt=0)
    recipient_email: str | None = Field(None, max_length=254)
    reminder_seconds: int | None = Field(900, ge=15, le=86400)

    @field_validator("recipient_email")
    @classmethod
    def check_email(cls, value):
        if value is not None and not MAILBOX.fullmatch(value):
            raise ValueError("请填写一个有效的邮箱")
        return value

    @model_validator(mode="after")
    def check_owner(self):
        if self.recipient_email and not self.owner_id:
            raise ValueError("请先选择负责人")
        return self


def init_sqlite(connection):
    for statement in SCHEMA.split(";"):
        if statement.strip():
            connection.execute(statement)
    connection.execute("CREATE INDEX IF NOT EXISTS environment_notice_owner ON environment_alarm_owners(owner_id)")
    connection.execute("CREATE INDEX IF NOT EXISTS environment_notice_reminder ON environment_alarm_owners(reminder_at)")
    connection.execute("CREATE INDEX IF NOT EXISTS environment_notice_email ON environment_notices(email_state,email_due_at)")


def policy(connection, device_id):
    row = connection.execute("""
        SELECT s.owner_id,u.username AS owner_username,s.recipient_email,s.reminder_seconds
        FROM environment_notice_settings s LEFT JOIN users u ON u.id=s.owner_id AND u.active=1
        WHERE s.device_id=?
    """, (device_id,)).fetchone()
    return dict(row) if row is not None else DEFAULT_POLICY.copy()


def save_policy(connection, device_id, mode, data):
    if data.owner_id is None:
        connection.execute("DELETE FROM environment_notice_settings WHERE device_id=?", (device_id,))
    else:
        if connection.execute("SELECT 1 FROM users WHERE id=? AND active=1", (data.owner_id,)).fetchone() is None:
            raise HTTPException(422, "请选择仍在启用的负责人账号")
        email = data.recipient_email if mode == "live" else None
        connection.execute("""
            INSERT INTO environment_notice_settings(device_id,owner_id,recipient_email,reminder_seconds)
            VALUES(?,?,?,?) ON CONFLICT(device_id) DO UPDATE SET owner_id=excluded.owner_id,
                recipient_email=excluded.recipient_email,reminder_seconds=excluded.reminder_seconds
        """, (device_id, data.owner_id, email, data.reminder_seconds))
    return policy(connection, device_id)


def notify(connection, alarm_id, kind, now, email):
    connection.execute("""
        INSERT INTO environment_notices(alarm_id,kind,created_at,email_state,email_due_at) VALUES(?,?,?,?,?)
    """, (alarm_id, kind, now, "pending" if email else "off", now if email else None))


def assign(connection, device_id, alarm_id, now):
    row = connection.execute("""
        SELECT s.owner_id,s.recipient_email,s.reminder_seconds
        FROM environment_notice_settings s JOIN users u ON u.id=s.owner_id AND u.active=1
        WHERE s.device_id=?
    """, (device_id,)).fetchone()
    if row is None:
        return
    due = now + row["reminder_seconds"] if row["reminder_seconds"] is not None else None
    connection.execute("""
        INSERT INTO environment_alarm_owners(alarm_id,owner_id,recipient_email,reminder_at) VALUES(?,?,?,?)
    """, (alarm_id, row["owner_id"], row["recipient_email"], due))
    notify(connection, alarm_id, "opened", now, row["recipient_email"])


def dispatch(connection, device_id, alarm_id, owner_id, now, *, by_email=True):
    owner = connection.execute("SELECT username FROM users WHERE id=? AND active=1", (owner_id,)).fetchone()
    if owner is None:
        raise HTTPException(422, "请选择仍在启用的维修负责人")
    settings = policy(connection, device_id)
    recipient = settings["recipient_email"] if by_email and settings["owner_id"] == owner_id else None
    interval = settings["reminder_seconds"]
    due = now + interval if interval is not None else None
    connection.execute("""
        INSERT INTO environment_alarm_owners(alarm_id,owner_id,recipient_email,reminder_at) VALUES(?,?,?,?)
        ON CONFLICT(alarm_id) DO UPDATE SET owner_id=excluded.owner_id,recipient_email=excluded.recipient_email,
            reminder_at=excluded.reminder_at
    """, (alarm_id, owner_id, recipient, due))
    connection.execute("DELETE FROM environment_notices WHERE alarm_id=?", (alarm_id,))
    notify(connection, alarm_id, "opened", now, recipient)
    return owner["username"]


def assigned_to(connection, alarm_id, user_id):
    return connection.execute("""
        SELECT 1 FROM environment_alarm_owners WHERE alarm_id=? AND owner_id=?
    """, (alarm_id, user_id)).fetchone() is not None


# Both notification endpoints and the alarm detail use the current owner's department.
VISIBLE = "(o.owner_id=? OR u.department=?)"
# Older submissions did not acknowledge the owner's existing notices.
READ_AT = """CASE WHEN o.owner_id=? THEN COALESCE(n.read_at,
    CASE WHEN a.resolved_by=u.username AND a.resolved_at>=n.created_at THEN a.resolved_at END)
    ELSE r.read_at END"""


def department_for(scope):
    if scope in ("department_manager", "department_admin") and scope.department and scope.department != UNKNOWN_DEPARTMENT:
        return scope.department
    return None


def visible_device(connection, alarm_id, user_id, department):
    return connection.execute(f"""SELECT a.device_id FROM environment_alarms a JOIN environment_alarm_owners o ON a.id=o.alarm_id
        JOIN users u ON u.id=o.owner_id WHERE a.id=? AND {VISIBLE}""", (alarm_id,user_id,department)).fetchone()


def inbox(connection, user_id, alarm_id=None, offset=0, *, department=None):
    return [dict(row) for row in connection.execute(f"""
        SELECT n.kind,n.created_at,{READ_AT} AS read_at,d.mode,a.*,u.username AS owner,
               (o.owner_id=?) AS mine, e.action AS current_action,
               COALESCE(w.state,CASE WHEN a.resolved_at IS NULL THEN 'assigned' ELSE 'legacy_processed' END) AS state
        FROM (
            SELECT a.id FROM environment_alarm_owners o JOIN environment_alarms a ON a.id=o.alarm_id
            JOIN users u ON u.id=o.owner_id
            WHERE {VISIBLE} AND (? IS NULL OR a.id=?)
            ORDER BY a.opened_at DESC,a.id DESC LIMIT 26 OFFSET ?
        ) visible JOIN environment_alarms a ON visible.id=a.id
        JOIN environment_alarm_owners o ON o.alarm_id=a.id JOIN users u ON u.id=o.owner_id
        JOIN environment_notices n ON n.alarm_id=a.id JOIN environment_devices d ON d.id=a.device_id
        LEFT JOIN environment_notice_reads r ON r.alarm_id=n.alarm_id AND r.kind=n.kind AND r.user_id=?
        LEFT JOIN environment_alarm_workflows w ON w.alarm_id=a.id
        LEFT JOIN environment_alarm_workflow_events e ON e.alarm_id=w.alarm_id AND e.revision=w.revision
        ORDER BY a.opened_at DESC,a.id DESC,n.created_at DESC,n.kind
    """, (user_id,user_id,user_id,department,alarm_id,alarm_id,offset,user_id))]


def unread_count(connection, user_id, *, department=None):
    return connection.execute(f"""
        SELECT COUNT(*) FROM environment_notices n JOIN environment_alarm_owners o ON n.alarm_id=o.alarm_id
        JOIN environment_alarms a ON a.id=n.alarm_id
        JOIN users u ON u.id=o.owner_id
        LEFT JOIN environment_notice_reads r ON r.alarm_id=n.alarm_id AND r.kind=n.kind AND r.user_id=?
        WHERE {VISIBLE} AND ({READ_AT}) IS NULL
    """, (user_id,user_id,department,user_id)).fetchone()[0]


def read_for(connection, alarm_id, user_id, department, now):
    if assigned_to(connection, alarm_id, user_id):
        mark_read(connection, alarm_id, now)
        return
    if not visible_device(connection, alarm_id, user_id, department):
        raise HTTPException(404, "通知不存在")
    for item in connection.execute("SELECT kind FROM environment_notices WHERE alarm_id=?", (alarm_id,)).fetchall():
        connection.execute("""INSERT INTO environment_notice_reads(alarm_id,kind,user_id,read_at) VALUES(?,?,?,?)
            ON CONFLICT(alarm_id,kind,user_id) DO NOTHING""", (alarm_id,item["kind"],user_id,now))


def mark_read(connection, alarm_id, now):
    connection.execute("UPDATE environment_notices SET read_at=? WHERE alarm_id=? AND read_at IS NULL", (now, alarm_id))


def status_by_alarm(connection, alarm_ids):
    grouped = {}
    if not alarm_ids:
        return grouped
    placeholders = ",".join("?" for _ in alarm_ids)
    for row in connection.execute(f"""
        SELECT n.alarm_id,n.kind,n.email_state,u.username AS owner_username
        FROM environment_notices n JOIN environment_alarm_owners o ON n.alarm_id=o.alarm_id
        LEFT JOIN users u ON u.id=o.owner_id
        WHERE n.alarm_id IN ({placeholders})
    """, alarm_ids):
        alarm = grouped.setdefault(row["alarm_id"], {"owner": row["owner_username"], "events": {}})
        alarm["events"][row["kind"]] = row["email_state"]
    return grouped


def create_reminders(connection, now):
    rows = connection.execute("""
        SELECT o.alarm_id,o.recipient_email
        FROM environment_alarm_owners o JOIN environment_alarms a ON a.id=o.alarm_id
        JOIN users u ON u.id=o.owner_id AND u.active=1
        WHERE o.reminder_at<=? AND a.resolved_at IS NULL AND a.recovered_at IS NULL
        ORDER BY o.reminder_at,o.alarm_id LIMIT 100
    """, (now,)).fetchall()
    for row in rows:
        notify(connection, row["alarm_id"], "reminder", now, row["recipient_email"])
        connection.execute("UPDATE environment_alarm_owners SET reminder_at=NULL WHERE alarm_id=?", (row["alarm_id"],))


@dataclass(frozen=True)
class MailConfig:
    host: str
    port: int
    sender: str
    username: str
    password: str
    tls: str
    portal_url: str

    @classmethod
    def from_env(cls):
        get = os.environ.get
        mode = get("ENV_SMTP_TLS", "starttls")
        host, sender = get("ENV_SMTP_HOST", "").strip(), get("ENV_SMTP_FROM", "").strip()
        if not host or not MAILBOX.fullmatch(sender) or mode not in {"ssl", "starttls"}:
            return None
        try:
            port = int(get("ENV_SMTP_PORT", "") or (465 if mode == "ssl" else 587))
        except ValueError:
            return None
        if not 1 <= port <= 65535:
            return None
        return cls(host, port, sender, get("ENV_SMTP_USERNAME", ""), get("ENV_SMTP_PASSWORD", ""),
                   mode, get("ENV_NOTICE_PORTAL_URL", "").strip())


def portal_link(url, alarm_id):
    try:
        parts = urlsplit(url)
        if parts.scheme in {"https", "http"} and parts.hostname and not parts.username and not parts.password:
            return urlunsplit((parts.scheme, parts.netloc, parts.path or "/", "environment_alarm=" + alarm_id, ""))
    except ValueError:
        pass
    return ""


def send_email(config, item):
    message = EmailMessage()
    message["From"] = config.sender
    message["To"] = item["recipient_email"]
    message["Subject"] = "环境报警待处理提醒" if item["kind"] == "reminder" else "新的环境报警"
    message["Date"] = formatdate(item["created_at"], usegmt=True)
    message["Message-ID"] = f"<env.{item['alarm_id']}.{item['kind']}@{config.sender.split('@')[1]}>"
    label, unit = ("温度", "℃") if item["metric"] == "temperature" else ("相对湿度", "%RH")
    link = portal_link(config.portal_url, item["alarm_id"])
    message.set_content(
        f"监测点位：{item['device_name']} / {item['location']}\n"
        f"{label}报警读数：{item['reading']:g} {unit}，设定上限：{item['threshold_value']:g} {unit}\n"
        + (f"查看和处理：{link}\n" if link else "请登录企业知识库，打开「环境通知」查看和处理。\n")
    )
    context = ssl.create_default_context()
    if config.tls == "ssl":
        client = smtplib.SMTP_SSL(config.host, config.port, timeout=8, context=context)
    else:
        client = smtplib.SMTP(config.host, config.port, timeout=8)
    with client:
        if config.tls == "starttls":
            client.starttls(context=context)
        if config.username:
            client.login(config.username, config.password)
        client.send_message(message)


def claim_email(connection, now):
    row = connection.execute("""
        SELECT n.alarm_id,n.kind,n.created_at,n.email_attempts,o.recipient_email,
               a.device_name,a.location,a.metric,a.reading,a.threshold_value,
               a.recovered_at,a.resolved_at,u.active,d.mode
        FROM environment_notices n JOIN environment_alarm_owners o ON o.alarm_id=n.alarm_id
        JOIN environment_alarms a ON a.id=n.alarm_id JOIN environment_devices d ON d.id=a.device_id
        LEFT JOIN users u ON u.id=o.owner_id
        WHERE n.email_state='pending' AND n.email_due_at<=?
          AND (n.kind='opened' OR NOT EXISTS (
              SELECT 1 FROM environment_notices initial
              WHERE initial.alarm_id=n.alarm_id AND initial.kind='opened' AND initial.email_state='pending'
          ))
        ORDER BY n.email_due_at,n.alarm_id,n.kind LIMIT 1
    """, (now,)).fetchone()
    if row is None:
        return None
    key = (row["alarm_id"], row["kind"])
    cancelled = (row["active"] != 1 or row["mode"] != "live" or not row["recipient_email"]
                 or row["resolved_at"] is not None
                 or (row["kind"] == "reminder" and row["recovered_at"] is not None))
    if cancelled or row["email_attempts"] >= MAX_ATTEMPTS:
        connection.execute("""
            UPDATE environment_notices SET email_state=?,email_due_at=NULL WHERE alarm_id=? AND kind=?
        """, ("cancelled" if cancelled else "failed", *key))
        return None
    connection.execute("""
        UPDATE environment_notices SET email_attempts=email_attempts+1,email_due_at=? WHERE alarm_id=? AND kind=?
    """, (now + LEASE_SECONDS, *key))
    return {**dict(row), "email_attempts": row["email_attempts"] + 1}


def notification_tick(connect, now, config=None):
    with connect(write=True) as connection:
        create_reminders(connection, now)
        item = claim_email(connection, now) if config else None
    if item is None:
        return
    try:
        send_email(config, item)
        state, due = "sent", None
    except (OSError, ValueError, smtplib.SMTPException) as error:
        log.warning("Environment notice SMTP failure (%s)", type(error).__name__)
        state = "failed" if item["email_attempts"] >= MAX_ATTEMPTS else "pending"
        due = now + 120 * item["email_attempts"] if state == "pending" else None
    with connect(write=True) as connection:
        connection.execute("""
            UPDATE environment_notices SET email_state=?,email_due_at=?
            WHERE alarm_id=? AND kind=? AND created_at=? AND email_state='pending' AND email_attempts=?
        """, (state, due, item["alarm_id"], item["kind"], item["created_at"], item["email_attempts"]))


def worker(stop, connect):
    delay = 5
    while not stop.is_set():
        try:
            notification_tick(connect, time.time(), MailConfig.from_env())
            delay = 5
        except (HTTPException, sqlite3.DatabaseError) as error:
            if delay == 5:
                log.warning("Environment notification storage unavailable (%s)", type(error).__name__)
            delay = 60
        stop.wait(delay)
