"""Add workbench and gap revalidation fields to an existing installation with services stopped."""

import argparse
import json
import sqlite3
from contextlib import closing
from pathlib import Path

import pymysql

from db import WORKBENCH_COLUMNS, _init_workbench


def migrate_sqlite(path):
    uri = Path(path).absolute().as_uri() + "?mode=rw"
    with closing(sqlite3.connect(uri, uri=True)) as connection, connection:
        connection.execute("BEGIN IMMEDIATE")
        _init_workbench(connection)


def migrate(config_path):
    config = json.loads(Path(config_path).read_text(encoding="utf-8-sig"))
    options = {key: config[key] for key in ("host", "port", "user", "password", "database")}
    with pymysql.connect(**options, charset="utf8mb4", autocommit=True) as connection, connection.cursor() as cursor:
        schema = Path(__file__).with_name("mysql_schema.sql").read_text(encoding="utf-8")
        for name in ("policy_forecasts", "publication_tasks", "ontology_tasks", "ontology_passages",
                     "ontology_links", "ontology_models", "ontology_drafts", "ontology_evaluations",
                     "ontology_versions", "ontology_rechecks", "ontology_processes"):
            statement = next(ddl.strip() for ddl in schema.split(";") if f"CREATE TABLE `{name}`" in ddl)
            cursor.execute(statement.replace("CREATE TABLE", "CREATE TABLE IF NOT EXISTS", 1))
        for table, fields in WORKBENCH_COLUMNS.items():
            cursor.execute(f"SHOW COLUMNS FROM `{table}`")
            columns = {row[0] for row in cursor.fetchall()}
            additions = [f"ADD COLUMN `{field}` {mysql_type}"
                         for field, (_, mysql_type) in fields.items() if field not in columns]
            if additions:
                # InnoDB applies all columns of this table in a single atomic DDL statement.
                cursor.execute(f"ALTER TABLE `{table}` " + ", ".join(additions))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--config", help="MySQL migration-account JSON file")
    source.add_argument("--sqlite", help="Existing SQLite database file")
    args = parser.parse_args()
    if args.sqlite:
        migrate_sqlite(args.sqlite)
    else:
        migrate(args.config)
    print("知识缺口与问答记忆迁移完成")
