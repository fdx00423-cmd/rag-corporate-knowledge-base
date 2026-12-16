"""Upgrade MySQL 8.0.16+ visibility with services stopped; DDL steps are resumable."""

import argparse
import json
from pathlib import Path

import pymysql

from kb_visibility import VISIBILITY_CHECK, DEPARTMENT_CHECK


def migrate(config_path):
    config = json.loads(Path(config_path).read_text(encoding='utf-8-sig'))
    options = {key: config[key] for key in ('host', 'port', 'user', 'password', 'database')}
    with pymysql.connect(**options, charset='utf8mb4', autocommit=True) as connection, connection.cursor() as cursor:
        cursor.execute('SELECT VERSION()')
        version = tuple(int(part) for part in cursor.fetchone()[0].split('-')[0].split('.')[:3])
        if version < (8, 0, 16):
            raise ValueError('mysql_check_constraints_require_8_0_16')
        cursor.execute("SELECT GET_LOCK(CONCAT(DATABASE(),':kb_visibility'),30)")
        if cursor.fetchone()[0] != 1:
            raise ValueError('kb_visibility_migration_busy')
        try:
            department_check = DEPARTMENT_CHECK.replace('length(', 'char_length(')
            cursor.execute('SHOW COLUMNS FROM knowledge_bases')
            columns = {row[0]: row for row in cursor.fetchall()}
            if 'visibility' not in columns:
                # NULL distinguishes pre-upgrade rows even if interrupted before backfill.
                cursor.execute('ALTER TABLE knowledge_bases ADD COLUMN visibility VARCHAR(16) NULL DEFAULT NULL')
            if 'department' not in columns:
                cursor.execute('ALTER TABLE knowledge_bases ADD COLUMN department VARCHAR(80) NULL')
            cursor.execute("UPDATE knowledge_bases SET visibility='public' WHERE visibility IS NULL")
            cursor.execute("ALTER TABLE knowledge_bases MODIFY visibility VARCHAR(16) NOT NULL DEFAULT 'admin'")
            cursor.execute("""SELECT c.CONSTRAINT_NAME,c.CHECK_CLAUSE FROM information_schema.CHECK_CONSTRAINTS c
                JOIN information_schema.TABLE_CONSTRAINTS t ON t.CONSTRAINT_SCHEMA=c.CONSTRAINT_SCHEMA
                AND t.CONSTRAINT_NAME=c.CONSTRAINT_NAME
                WHERE t.TABLE_SCHEMA=DATABASE() AND t.TABLE_NAME='knowledge_bases'""")
            checks = dict(cursor.fetchall())
            for name, condition in (('kb_visibility_enum', VISIBILITY_CHECK), ('kb_visibility_department', department_check)):
                if name not in checks:
                    cursor.execute(f'ALTER TABLE knowledge_bases ADD CONSTRAINT {name} CHECK ({condition})')
            cursor.execute("SHOW INDEX FROM knowledge_bases WHERE Key_name='knowledge_bases_visibility'")
            if not cursor.fetchone():
                cursor.execute('CREATE INDEX knowledge_bases_visibility ON knowledge_bases(visibility,department,deleting)')
            cursor.execute(f'SELECT COUNT(*) FROM knowledge_bases WHERE NOT ({VISIBILITY_CHECK}) OR NOT ({department_check})')
            if cursor.fetchone()[0]:
                raise ValueError('invalid_kb_visibility_rows')
        finally:
            cursor.execute("SELECT RELEASE_LOCK(CONCAT(DATABASE(),':kb_visibility'))")


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config', required=True)
    migrate(parser.parse_args().config)
    print('知识库可见性迁移完成')
