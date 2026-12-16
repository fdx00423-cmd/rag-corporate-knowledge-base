"""Add the optional graph thread ID to an existing MySQL deployment."""
import argparse
import json
from pathlib import Path

import pymysql


def migrate(config_path):
    config = json.loads(Path(config_path).read_text(encoding="utf-8-sig"))
    options = {key: config[key] for key in ("host", "port", "user", "password", "database")}
    with pymysql.connect(**options, charset="utf8mb4", autocommit=True) as connection, connection.cursor() as cursor:
        cursor.execute("SELECT GET_LOCK(CONCAT(DATABASE(),':graph_checkpoint'),30)")
        if cursor.fetchone()[0] != 1:
            raise RuntimeError("graph_checkpoint_migration_busy")
        try:
            cursor.execute("SHOW COLUMNS FROM messages WHERE Field='graph_thread_id'")
            if cursor.fetchone() is None:
                cursor.execute("ALTER TABLE messages ADD COLUMN graph_thread_id VARCHAR(160) NULL")
            cursor.execute("SHOW COLUMNS FROM messages WHERE Field='graph_initial_state'")
            if cursor.fetchone() is None:
                cursor.execute("ALTER TABLE messages ADD COLUMN graph_initial_state LONGTEXT NULL")
        finally:
            cursor.execute("SELECT RELEASE_LOCK(CONCAT(DATABASE(),':graph_checkpoint'))")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", required=True)
    migrate(parser.parse_args().config)
    print("问答检查点关联字段已就绪")
