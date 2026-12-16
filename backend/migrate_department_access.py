"""Add document department metadata to an existing MySQL installation.

Stop the application and back up SQL/Chroma before running. The application
account keeps its existing DML permissions; only this migration needs ALTER.
"""

import argparse
import json
from pathlib import Path

import pymysql


def migrate(config_path):
    config = json.loads(Path(config_path).read_text(encoding="utf-8-sig"))
    options = {key: config[key] for key in ("host", "port", "user", "password", "database")}
    with pymysql.connect(**options, charset="utf8mb4", autocommit=True) as connection, connection.cursor() as cursor:
        cursor.execute("SELECT COUNT(*) FROM documents WHERE status IN ('queued','indexing','deleting')")
        if cursor.fetchone()[0]:
            raise ValueError("请先停止写入并排空索引任务，再执行迁移")
        cursor.execute("SELECT column_name FROM information_schema.columns WHERE table_schema=DATABASE() AND table_name='documents'")
        columns = {row[0] for row in cursor.fetchall()}
        if "department" not in columns:
            cursor.execute("ALTER TABLE documents ADD COLUMN department VARCHAR(128) COLLATE utf8mb4_0900_bin")
        cursor.execute("SHOW INDEX FROM documents WHERE Key_name='documents_department'")
        if not cursor.fetchone():
            cursor.execute("CREATE INDEX documents_department ON documents(kb_id,department,status)")
        cursor.execute("SELECT column_name FROM information_schema.columns WHERE table_schema=DATABASE() AND table_name='users'")
        user_columns = {row[0] for row in cursor.fetchall()}
        for column in ("department_session_from", "department_session_to"):
            if column not in user_columns:
                cursor.execute(f"ALTER TABLE users ADD COLUMN {column} BIGINT")
    return {"ok": True, "column": "documents.department"}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", required=True, help="MySQL migration-account JSON file; do not use the application account")
    args = parser.parse_args()
    print(json.dumps(migrate(args.config)))
