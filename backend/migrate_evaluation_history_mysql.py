"""Add evaluation history to a stopped MySQL 8.0.16+ deployment; rerunnable."""

import argparse
import json
from pathlib import Path
import re

import pymysql

import evaluation_history


def statements():
    # Use the fresh-install DDL too, so an upgrade has exactly the same keys.
    schema = Path(__file__).with_name("mysql_schema.sql").read_text(encoding="utf-8")
    return [re.search(rf"CREATE TABLE `{table}` \(.*?\) ENGINE=InnoDB[^;]*;", schema, re.S)[0]
            .replace("CREATE TABLE", "CREATE TABLE IF NOT EXISTS", 1) for table in evaluation_history.COLUMNS]


def migrate(config_path):
    config = json.loads(Path(config_path).read_text(encoding="utf-8-sig"))
    options = {key: config[key] for key in ("host", "port", "user", "password", "database")}
    with pymysql.connect(**options, charset="utf8mb4", autocommit=True) as connection, connection.cursor() as cursor:
        cursor.execute("SELECT VERSION()")
        version = tuple(int(part) for part in cursor.fetchone()[0].split("-")[0].split(".")[:3])
        if version < (8, 0, 16):
            raise ValueError("mysql_check_constraints_require_8_0_16")
        cursor.execute("SELECT GET_LOCK(CONCAT(DATABASE(),':evaluation_history'),30)")
        if cursor.fetchone()[0] != 1:
            raise ValueError("evaluation_history_migration_busy")
        try:
            for statement in statements():
                cursor.execute(statement)
            for table, required in evaluation_history.COLUMNS.items():
                cursor.execute(f"SHOW COLUMNS FROM `{table}`")
                if required - {row[0] for row in cursor.fetchall()}:
                    raise ValueError("evaluation_history_schema_incomplete")
        finally:
            cursor.execute("SELECT RELEASE_LOCK(CONCAT(DATABASE(),':evaluation_history'))")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", required=True)
    migrate(parser.parse_args().config)
    print("评测运行历史迁移完成")
