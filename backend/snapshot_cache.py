"""Bounded process-local caches backed by transactionally read revisions."""

from collections import OrderedDict
import sqlite3
from threading import Lock


class BoundedCache:
    def __init__(self, entries, budget=None):
        self.entries = entries
        self.budget = budget
        self._values = OrderedDict()
        self._weight = 0
        self._lock = Lock()
        self._load_locks = tuple(Lock() for _ in range(32))

    def get(self, key, load, *, weight=lambda value: 1):
        if key is None:
            return load()
        with self._lock:
            if key in self._values:
                self._values.move_to_end(key)
                return self._values[key][0]
        with self._load_locks[hash(key) % len(self._load_locks)]:
            with self._lock:
                if key in self._values:
                    self._values.move_to_end(key)
                    return self._values[key][0]
            value = load()
            if value is None:
                return None
            size = weight(value)
            with self._lock:
                if self.budget is not None and size > self.budget:
                    return value
                self._values[key] = (value, size)
                self._weight += size
                while len(self._values) > self.entries or (self.budget is not None and self._weight > self.budget):
                    _, (_, evicted) = self._values.popitem(last=False)
                    self._weight -= evicted
            return value

    def usage(self):
        with self._lock:
            return len(self._values), self._weight

    def peek(self, key):
        with self._lock:
            if key in self._values:
                self._values.move_to_end(key)
                return self._values[key][0]
        return None


def init_sqlite(connection):
    # A random revision also distinguishes rollbacks, recreated IDs, and independent databases.
    for table, parent in (('kb_snapshot_revisions', 'knowledge_bases'), ('document_parse_revisions', 'documents')):
        connection.execute(f"""CREATE TABLE IF NOT EXISTS {table} (
            id TEXT PRIMARY KEY REFERENCES {parent}(id) ON DELETE CASCADE ON UPDATE CASCADE,
            revision TEXT NOT NULL)""")
        connection.execute(f"""INSERT OR IGNORE INTO {table}(id,revision)
            SELECT id,lower(hex(randomblob(16))) FROM {parent} WHERE id NOT IN (SELECT id FROM {table})""")
    connection.execute("""CREATE TRIGGER IF NOT EXISTS kb_snapshot_insert AFTER INSERT ON knowledge_bases
        BEGIN INSERT INTO kb_snapshot_revisions VALUES(NEW.id,lower(hex(randomblob(16)))); END""")
    connection.execute("""CREATE TRIGGER IF NOT EXISTS document_parse_insert AFTER INSERT ON documents
        BEGIN INSERT INTO document_parse_revisions VALUES(NEW.id,lower(hex(randomblob(16)))); END""")
    connection.execute("""CREATE TRIGGER IF NOT EXISTS document_parse_update
        AFTER UPDATE OF id,filename,content,version ON documents
        BEGIN UPDATE document_parse_revisions SET revision=lower(hex(randomblob(16))) WHERE id=NEW.id; END""")
    for operation, rows in (('INSERT', 'NEW.kb_id'), ('DELETE', 'OLD.kb_id'), ('UPDATE', 'OLD.kb_id, NEW.kb_id')):
        event = ('UPDATE OF id,kb_id,filename,content,version,status,source_indexed,index_generation,classification,department,source_url'
                 if operation == 'UPDATE' else operation)
        connection.execute(f"""CREATE TRIGGER IF NOT EXISTS kb_snapshot_document_{operation.lower()}
            AFTER {event} ON documents BEGIN
                UPDATE kb_snapshot_revisions SET revision=lower(hex(randomblob(16))) WHERE id IN ({rows});
            END""")
    for operation, rows in (('INSERT', 'NEW.document_id'), ('DELETE', 'OLD.document_id'),
                            ('UPDATE', 'OLD.document_id, NEW.document_id')):
        event = 'UPDATE OF document_id,indexed_at' if operation == 'UPDATE' else operation
        connection.execute(f"""CREATE TRIGGER IF NOT EXISTS kb_snapshot_chunk_{operation.lower()}
            AFTER {event} ON document_chunks BEGIN
                UPDATE kb_snapshot_revisions SET revision=lower(hex(randomblob(16)))
                WHERE id IN (SELECT kb_id FROM documents WHERE id IN ({rows}));
            END""")


def revision(connection, kb_id):
    if not connection.in_transaction:
        return None
    mysql = getattr(connection, 'is_mysql', False)
    # At READ COMMITTED two SELECTs can observe different snapshots.
    guard = ("JOIN snapshot_cache_ready a ON a.id=1 AND @@transaction_isolation IN "
             "('REPEATABLE-READ','SERIALIZABLE')" if mysql else '')
    try:
        row = connection.execute(f"""SELECT k.change_seq,k.protocol_version,k.epoch,r.revision
            FROM knowledge_bases k JOIN kb_snapshot_revisions r ON r.id=k.id {guard} WHERE k.id=?""", (kb_id,)).fetchone()
    except sqlite3.OperationalError:
        return None
    return (kb_id, *tuple(row)) if row is not None else None
