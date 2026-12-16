"""Upgrade an existing MySQL review queue with services stopped."""

import argparse
import json
from pathlib import Path

import pymysql

from db import REVIEW_WORKFLOW_COLUMNS


def migrate(config_path):
    config = json.loads(Path(config_path).read_text(encoding="utf-8-sig"))
    options = {key: config[key] for key in ("host", "port", "user", "password", "database")}
    with pymysql.connect(**options, charset="utf8mb4", autocommit=True) as connection, connection.cursor() as cursor:
        cursor.execute("SHOW COLUMNS FROM review_tickets")
        columns = {row[0]: row for row in cursor.fetchall()}
        if columns["event_id"][2] == "NO":
            cursor.execute("ALTER TABLE review_tickets MODIFY event_id VARCHAR(128) NULL")
        for field, (_, mysql_type) in REVIEW_WORKFLOW_COLUMNS.items():
            if field not in columns:
                cursor.execute(f"ALTER TABLE review_tickets ADD COLUMN `{field}` {mysql_type}")
        schema = Path(__file__).with_name("mysql_schema.sql").read_text(encoding="utf-8")
        links = next(sql.strip() for sql in schema.split(";") if "CREATE TABLE `review_ticket_answers`" in sql)
        cursor.execute(links.replace("CREATE TABLE", "CREATE TABLE IF NOT EXISTS", 1))
        for index, definition in (
            ("review_tickets_repeat", "CREATE INDEX review_tickets_repeat ON review_tickets(owner_id,department_key)"),
            ("review_tickets_answer", "CREATE UNIQUE INDEX review_tickets_answer ON review_tickets(conversation_id,answer_message_id)"),
            ("review_tickets_department", "CREATE INDEX review_tickets_department ON review_tickets(department,status,created_at)"),
        ):
            cursor.execute("SHOW INDEX FROM review_tickets WHERE Key_name=%s", (index,))
            if not cursor.fetchone():
                cursor.execute(definition)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", required=True, help="MySQL migration-account JSON file")
    args = parser.parse_args()
    migrate(args.config)
    print("人工工单流程迁移完成")
