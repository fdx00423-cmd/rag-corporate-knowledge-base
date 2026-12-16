"""Add organization tables to an existing MySQL installation without changing accounts."""
import argparse
import json
from pathlib import Path
import re

import pymysql
from org_schema import REQUEST_INDEXES, TABLES


def statements():
    schema = Path(__file__).with_name("mysql_schema.sql").read_text(encoding="utf-8")
    for name in TABLES:
        ddl = re.search(rf"CREATE TABLE `{name}` \(.*?\) ENGINE=InnoDB[^;]*;", schema, re.S)[0]
        yield ddl.replace("CREATE TABLE", "CREATE TABLE IF NOT EXISTS", 1)


def migrate(cursor):
    for sql in statements():
        cursor.execute(sql)
    # CREATE TABLE IF NOT EXISTS leaves the previous deployment's indexes unchanged.
    cursor.execute("""SELECT index_name,column_name FROM information_schema.statistics
        WHERE table_schema=DATABASE() AND table_name='org_requests' ORDER BY index_name,seq_in_index""")
    existing = {}
    for name, column in cursor.fetchall():
        existing.setdefault(name, []).append(column)
    additions = []
    for name, fields in REQUEST_INDEXES.items():
        if name not in existing:
            additions.append(f"ADD INDEX {name}({fields})")
        elif existing[name] != fields.split(","):
            raise ValueError(f"org_requests 索引定义不匹配，请核对 {name}")
    if additions:
        cursor.execute("ALTER TABLE org_requests " + ", ".join(additions))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", required=True)
    config = json.loads(Path(parser.parse_args().config).read_text(encoding="utf-8-sig"))
    options = {key: config[key] for key in ("host", "port", "user", "password", "database")}
    with pymysql.connect(**options, charset="utf8mb4", autocommit=True) as conn, conn.cursor() as cursor:
        migrate(cursor)
    print("组织与审批表、待办索引已就绪，部门将在应用启动时登记")
