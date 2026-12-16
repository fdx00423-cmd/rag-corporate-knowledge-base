"""Install transactional snapshot revisions using a MySQL migration account."""

from argparse import ArgumentParser
import json
from pathlib import Path


NONCE = 'LOWER(HEX(RANDOM_BYTES(16)))'
DOCUMENT_FIELDS = ('id','kb_id','filename','content','version','status','source_indexed',
                   'index_generation','classification','department','source_url')


def install(cursor):
    # Keep readers on the old path until all tables, triggers and backfill exist.
    cursor.execute('CREATE TABLE IF NOT EXISTS snapshot_cache_ready (id INT PRIMARY KEY) ENGINE=InnoDB')
    cursor.execute('DELETE FROM snapshot_cache_ready WHERE id=1')
    tables = dict(kb_snapshot_revisions='knowledge_bases',document_parse_revisions='documents')
    for table, parent in tables.items():
        cursor.execute(f"""CREATE TABLE IF NOT EXISTS {table} (
            id VARCHAR(128) PRIMARY KEY, revision CHAR(32) NOT NULL,
            FOREIGN KEY(id) REFERENCES {parent}(id) ON DELETE CASCADE ON UPDATE CASCADE
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin""")

    def trigger(name, table, event, body):
        cursor.execute('SELECT 1 FROM information_schema.triggers WHERE trigger_schema=DATABASE() AND trigger_name=%s', (name,))
        if cursor.fetchone() is None:
            cursor.execute(f'CREATE TRIGGER {name} AFTER {event} ON {table} FOR EACH ROW BEGIN {body} END')

    trigger('perf_kb_insert','knowledge_bases','INSERT',f'INSERT INTO kb_snapshot_revisions VALUES(NEW.id,{NONCE});')
    touch_kb = f'UPDATE kb_snapshot_revisions SET revision={NONCE}'
    touch_doc = f'UPDATE document_parse_revisions SET revision={NONCE} WHERE id=NEW.id;'
    trigger('perf_doc_insert','documents','INSERT',f'INSERT INTO document_parse_revisions VALUES(NEW.id,{NONCE}); {touch_kb} WHERE id=NEW.kb_id;')
    trigger('perf_doc_delete','documents','DELETE',f'{touch_kb} WHERE id=OLD.kb_id;')
    changed = lambda fields: ' OR '.join(f'NOT (NEW.{field}<=>OLD.{field})' for field in fields)
    trigger('perf_doc_update','documents','UPDATE',f"""
        IF {changed(('id','filename','content','version'))} THEN {touch_doc} END IF;
        IF {changed(DOCUMENT_FIELDS)} THEN {touch_kb} WHERE id IN (NEW.kb_id,OLD.kb_id); END IF;
    """)
    for operation, identifiers in (('INSERT','NEW.document_id'),('DELETE','OLD.document_id'),
                                   ('UPDATE','NEW.document_id,OLD.document_id')):
        update=f'{touch_kb} WHERE id IN (SELECT kb_id FROM documents WHERE id IN ({identifiers}));'
        if operation=='UPDATE':
            update=f"IF {changed(('document_id','indexed_at'))} THEN {update} END IF;"
        trigger('perf_chunk_'+operation.lower(),'document_chunks',operation,update)
    for table,parent in tables.items():
        # Re-key any entries left by a prior interrupted migration before activation.
        cursor.execute(f'UPDATE {table} SET revision={NONCE}')
        cursor.execute(f"""INSERT INTO {table}(id,revision)
            SELECT p.id,{NONCE} FROM {parent} p LEFT JOIN {table} r ON r.id=p.id WHERE r.id IS NULL""")
    cursor.execute('INSERT INTO snapshot_cache_ready(id) VALUES(1)')


def migrate(config_path):
    import pymysql

    config=json.loads(Path(config_path).read_text(encoding='utf-8-sig'))
    options={key:config[key] for key in ('host','port','user','password','database')}
    with pymysql.connect(**options,charset='utf8mb4',autocommit=True) as db, db.cursor() as cursor:
        cursor.execute("SELECT GET_LOCK(CONCAT(DATABASE(),':snapshot_cache'),30)")
        if cursor.fetchone()[0]!=1:
            raise RuntimeError('snapshot_cache_migration_busy')
        try:
            install(cursor)
        finally:
            cursor.execute("SELECT RELEASE_LOCK(CONCAT(DATABASE(),':snapshot_cache'))")


if __name__=='__main__':
    parser=ArgumentParser(description=__doc__)
    parser.add_argument('--config',required=True)
    migrate(parser.parse_args().config)
    print('Snapshot cache revisions installed')
