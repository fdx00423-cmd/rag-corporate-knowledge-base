"""Add tables for environment monitoring to an existing MySQL database."""
import argparse
import json
import re
from pathlib import Path

import pymysql

import evaluation_remediation
from environment_monitor import TABLES
from environment_security import DEVICE_COLUMNS


def statements():
    schema = Path(__file__).with_name("mysql_schema.sql").read_text(encoding="utf-8")
    for table in (*TABLES, "closure_reviews", "closure_alerts", *evaluation_remediation.TABLES):
        pattern = rf"CREATE TABLE `?{table}`? \(.*?\) ENGINE=InnoDB[^;]*;"
        yield re.search(pattern, schema, re.S)[0].replace("CREATE TABLE", "CREATE TABLE IF NOT EXISTS", 1)


def migrate(config_path):
    config = json.loads(Path(config_path).read_text(encoding="utf-8-sig"))
    options = {key: config[key] for key in ("host", "port", "user", "password", "database")}
    with pymysql.connect(**options, charset="utf8mb4", autocommit=True) as connection, connection.cursor() as cursor:
        for statement in statements():
            cursor.execute(statement)
        cursor.execute("SELECT column_name FROM information_schema.columns WHERE table_schema=DATABASE() AND table_name='environment_devices'")
        columns = {row[0] for row in cursor.fetchall()}
        for name, ddl in DEVICE_COLUMNS.items():
            if name not in columns:
                cursor.execute(f'ALTER TABLE environment_devices ADD COLUMN {name} {ddl}')
        cursor.execute("SHOW COLUMNS FROM closure_reviews LIKE 'archive_note'")
        if cursor.fetchone() is None:
            cursor.execute("ALTER TABLE closure_reviews ADD COLUMN archive_note VARCHAR(1000)")
        for name, ddl in (("source_chunk_id", "VARCHAR(128)"), ("source_version", "BIGINT"), ("source_excerpt", "LONGTEXT"),
                             ("source_recheck", "INTEGER NOT NULL DEFAULT 0")):
            cursor.execute("SHOW COLUMNS FROM closure_reviews LIKE %s", (name,))
            if cursor.fetchone() is None:
                cursor.execute(f"ALTER TABLE closure_reviews ADD COLUMN {name} {ddl}")
        cursor.execute("""UPDATE closure_reviews r JOIN document_chunks c ON c.chunk_id=r.source_chunk_id
            AND c.document_id=r.document_id AND c.version=r.source_version SET r.source_excerpt=c.excerpt
            WHERE r.outcome='existing' AND r.source_excerpt IS NULL""")
        # Existing unbound keys fail closed until explicitly reissued by an administrator.
        cursor.execute('''UPDATE environment_devices d JOIN knowledge_bases k ON k.id=d.kb_id
                          SET d.tenant_id=k.tenant_id WHERE d.credential_account_id IS NULL''')


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", required=True)
    migrate(parser.parse_args().config)
    print("环境监测表迁移完成")
