"""Add the durable vector secondary-write ledger to SQLite or MySQL. Idempotent."""

import argparse
import json
from pathlib import Path
import sqlite3
from contextlib import closing

import vector_sync


def migrate(*, sqlite_path=None, config_path=None):
    if sqlite_path is not None:
        path = Path(sqlite_path).resolve(strict=True)
        with closing(sqlite3.connect(path, timeout=10)) as connection, connection:
            connection.execute('BEGIN IMMEDIATE')
            vector_sync.init_schema(connection)
        return 'sqlite'
    import pymysql
    config = json.loads(Path(config_path).read_text(encoding='utf-8-sig'))
    options = {key: config[key] for key in ('host', 'port', 'user', 'password', 'database')}
    schema = Path(__file__).with_name('mysql_schema.sql').read_text(encoding='utf-8')
    ddl = next(statement.strip() for statement in schema.split(';')
               if statement.strip().startswith('CREATE TABLE `vector_sync_failures`'))
    ddl = ddl.replace('CREATE TABLE ', 'CREATE TABLE IF NOT EXISTS ', 1)
    with pymysql.connect(**options, charset='utf8mb4', autocommit=True) as connection, connection.cursor() as cursor:
        cursor.execute(ddl)
    return 'mysql'


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument('--sqlite', type=Path, help='Existing SQLite app.sqlite3 path')
    source.add_argument('--config', type=Path, help='MySQL migration-account JSON file')
    args = parser.parse_args()
    print(json.dumps({'backend': migrate(sqlite_path=args.sqlite, config_path=args.config), 'migrated': True}))
