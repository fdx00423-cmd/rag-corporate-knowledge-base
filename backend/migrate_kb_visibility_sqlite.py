"""Incrementally upgrade SQLite knowledge-base visibility. Safe to run repeatedly."""

import argparse
import sqlite3
from contextlib import closing
from pathlib import Path

from kb_visibility import init_sqlite


def migrate(path):
    target = Path(path).resolve()
    with closing(sqlite3.connect(target.as_uri() + '?mode=rw', uri=True, timeout=30)) as connection:
        with connection:
            connection.execute('BEGIN IMMEDIATE')
            init_sqlite(connection)
            if connection.execute('PRAGMA integrity_check').fetchone()[0] != 'ok':
                raise ValueError('sqlite_integrity_check_failed')


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--database', required=True)
    migrate(parser.parse_args().database)
    print('知识库可见性迁移完成')
