"""Idempotent retirement-outbox migration for SQLite and MySQL."""
import argparse
from contextlib import closing
import json
from pathlib import Path
import sqlite3

import vector_sync


def migrate(*, sqlite_path=None, config_path=None):
    if sqlite_path is not None:
        path = Path(sqlite_path)
        if not path.exists():
            raise FileNotFoundError(f"SQLite database does not exist: {path}")
        uri = path.absolute().as_uri() + "?mode=rw"
        with closing(sqlite3.connect(uri, uri=True)) as connection, connection:
            connection.execute('BEGIN IMMEDIATE')
            vector_sync.init_schema(connection)
        return 'sqlite'
    import migrate_vector_sync
    import pymysql
    migrate_vector_sync.migrate(config_path=config_path)
    config = json.loads(Path(config_path).read_text(encoding='utf-8-sig'))
    options = {key:config[key] for key in ('host','port','user','password','database')}
    ddl = next(statement.strip() for statement in Path(__file__).with_name('mysql_schema.sql').read_text(encoding='utf8').split(';')
               if statement.strip().startswith('CREATE TABLE `vector_retirement_jobs`'))
    ddl = ddl.replace('CREATE TABLE ','CREATE TABLE IF NOT EXISTS ',1)
    with pymysql.connect(**options,autocommit=True,charset='utf8mb4') as connection, connection.cursor() as cursor:
        cursor.execute(ddl)
    return 'mysql'


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument('--sqlite',type=Path)
    source.add_argument('--config',type=Path)
    args = parser.parse_args()
    print(json.dumps(dict(backend=migrate(sqlite_path=args.sqlite,config_path=args.config),migrated=True)))
