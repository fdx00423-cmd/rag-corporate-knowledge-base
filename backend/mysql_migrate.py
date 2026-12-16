"""Copy an activated SQLite snapshot to MySQL after validating its Qdrant collection."""

import argparse
import json
import re
import shutil
import sqlite3
from collections import Counter
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory

import db
import index_cutover
import mysql_storage
import document_digest
import environment_monitor
import org_schema
import vector_integrity


FROZEN_TASK_FIELDS = """operation_id tenant_id kb_id document_id task_generation anchor_change_revision
hash_rule_version origin source_version source_classification source_content_digest source_filename source_url
previous_index_generation prev_version_hash new_version_hash""".split()


def ident(name):
    if not re.fullmatch(r"[A-Za-z_]\w*", name):
        raise ValueError("invalid_schema_identifier")
    return f"`{name}`"


def create_triggers(cursor):
    def trigger(table, action, name, expression, error):
        cursor.execute(f"""CREATE TRIGGER {ident(name)} BEFORE {action} ON {ident(table)}
            FOR EACH ROW BEGIN
                IF {expression} THEN SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='{error}'; END IF;
            END""")

    publication = """NEW.published_index_attempt_no IS NOT NULL AND NOT EXISTS (
        SELECT 1 FROM document_index_tasks t JOIN document_index_attempts a
        ON a.operation_id=t.operation_id AND a.attempt_no=t.published_attempt_no
        WHERE t.operation_id=NEW.index_generation AND t.published_attempt_no=NEW.published_index_attempt_no
        AND t.document_id=NEW.id AND t.kb_id=NEW.kb_id AND t.state='published' AND a.state='published')"""
    for action in ("INSERT", "UPDATE"):
        trigger("documents", action, "rag_publication_" + action.lower(), publication, "invalid_index_publication")
    changed_input = " OR ".join(f"NOT (NEW.{field}<=>OLD.{field})" for field in FROZEN_TASK_FIELDS)
    trigger("document_index_tasks", "UPDATE", "rag_task_immutable", f"""({changed_input}) OR
        (OLD.state='published' AND (NEW.state<>'published' OR NOT (NEW.published_attempt_no<=>OLD.published_attempt_no)))""",
            "immutable_index_task")
    trigger("document_index_attempts", "UPDATE", "rag_attempt_transition", """
        NEW.operation_id<>OLD.operation_id OR NEW.attempt_no<>OLD.attempt_no
        OR (OLD.state IN ('abandoned','retired','cleanup_pending','cleaned')
            AND NEW.state NOT IN ('abandoned','retired','cleanup_pending','cleaned'))
        OR (NEW.state<>'published' AND EXISTS (SELECT 1 FROM documents d
            WHERE d.index_generation=OLD.operation_id AND d.published_index_attempt_no=OLD.attempt_no))""",
            "invalid_index_attempt_transition")


def import_sqlite(source, target):
    with mysql_storage.raw_connection() as raw, raw.cursor() as cursor:
        cursor.execute("SELECT table_name FROM information_schema.tables WHERE table_schema=DATABASE()")
        if cursor.fetchone():
            raise ValueError("mysql_destination_must_be_empty")
        schema = Path(__file__).with_name("mysql_schema.sql").read_text(encoding="utf-8")
        for ddl in schema.split(";"):
            if ddl.strip():
                cursor.execute(ddl)
        source_tables = {row[0] for row in source.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")}
        source_tables.difference_update({'kb_snapshot_revisions', 'document_parse_revisions'})
        cursor.execute("SELECT table_name FROM information_schema.tables WHERE table_schema=DATABASE() AND table_name<>'rag_write_guard'")
        target_tables = {row[0] for row in cursor.fetchall()}
        # Older snapshots predate the additive, initially empty sync ledger.
        if target_tables - source_tables - {'ontology_processes','ontology_versions','ontology_rechecks','ontology_evaluations','ontology_drafts','ontology_models','ontology_passages','ontology_links','ontology_tasks','publication_tasks','policy_forecasts','review_ticket_answers','vector_sync_failures','vector_retirement_jobs',
                                            'evaluation_runs','evaluation_results','closure_reviews','closure_alerts','evaluation_remediations','evaluation_retries','quality_weekly_reports','evaluation_initial_failures','evaluation_edition_tasks','evaluation_remediation_events',*environment_monitor.TABLES,*org_schema.TABLES} or source_tables - target_tables:
            raise ValueError("sqlite_mysql_schema_tables_mismatch")
        cursor.execute("SET SESSION FOREIGN_KEY_CHECKS=0")
        counts = {}
        try:
            raw.begin()
            for table in sorted(source_tables):
                quoted = ident(table)
                fields = [row[1] for row in source.execute(f"PRAGMA table_info({quoted})")]
                source_fields = [ident(field) for field in fields]
                target_fields = source_fields.copy()
                if table == "knowledge_bases":
                    for field, default in (("visibility", "'public'"), ("department", "NULL")):
                        if field not in fields:
                            source_fields.append(default)
                            target_fields.append(ident(field))
                if table in mysql_storage.ORDERED_TABLES:
                    source_fields.insert(0, "rowid")
                    target_fields.insert(0, "`_sqlite_order`")
                records = source.execute(f"SELECT {','.join(source_fields)} FROM {quoted}").fetchall()
                if table == "index_cutover_state":
                    if len(records) != 1:
                        raise ValueError("activated_sqlite_snapshot_required")
                    index = fields.index("data_dir")
                    records = [records[0][:index] + (str(target),) + records[0][index + 1:]]
                cursor.execute("SELECT column_name FROM information_schema.columns WHERE table_schema=DATABASE() AND table_name=%s", (table,))
                target_columns = {row[0] for row in cursor.fetchall()}
                expected_columns = {name.strip("`") for name in target_fields}
                # Older activated SQLite snapshots predate these additive fields.
                expected_columns.update(db.WORKBENCH_COLUMNS.get(table, {}))
                if table == "users":
                    expected_columns.update({"department_session_from", "department_session_to"})
                if table == "closure_reviews":
                    expected_columns.update({"archive_note", "source_chunk_id", "source_version", "source_excerpt", "source_recheck"})
                if table == "review_tickets":
                    expected_columns.update(db.REVIEW_WORKFLOW_COLUMNS)
                if table == "documents":
                    expected_columns.add("content_digest")
                if table == "messages":
                    expected_columns.update({"open_conversation", "graph_thread_id", "graph_initial_state"})
                if target_columns != expected_columns:
                    raise ValueError("sqlite_mysql_schema_columns_mismatch")
                if records:
                    marks = ",".join(["%s"] * len(target_fields))
                    cursor.executemany(f"INSERT INTO {quoted} ({','.join(target_fields)}) VALUES ({marks})", records)
                cursor.execute(f"SELECT {','.join(target_fields)} FROM {quoted}")
                if Counter(records) != Counter(cursor.fetchall()):
                    raise ValueError(f"mysql_copy_mismatch:{table}")
                counts[table] = len(records)
            cursor.execute("""UPDATE closure_reviews r JOIN document_chunks c ON c.chunk_id=r.source_chunk_id
                AND c.document_id=r.document_id AND c.version=r.source_version SET r.source_excerpt=c.excerpt
                WHERE r.outcome='existing' AND r.source_excerpt IS NULL""")
            document_digest.backfill(document_digest.mysql_executor(cursor))
            raw.commit()
        except BaseException:
            raw.rollback()
            raise
        finally:
            cursor.execute("SET SESSION FOREIGN_KEY_CHECKS=1")
        create_triggers(cursor)
        from migrate_snapshot_cache_mysql import install
        install(cursor)
        return counts


def migrate(source_data, target):
    source_data = source_data.resolve(strict=True)
    target = target.resolve()
    if target.exists() or target.is_relative_to(source_data) or source_data.is_relative_to(target) or db.DATA != target:
        raise ValueError("new_isolated_target_must_match_KB_DATA_DIR")
    if not db.mysql_enabled():
        raise ValueError("KB_SQL_BACKEND_must_be_mysql")
    with TemporaryDirectory(dir=target.parent, prefix="rag-mysql-snapshot-", ignore_cleanup_errors=True) as scratch:
        staged = Path(scratch) / "source"
        before = index_cutover.manifest(source_data)
        shutil.copytree(source_data, staged, ignore=shutil.ignore_patterns("app.sqlite3-shm", ".index-worker.lock"))
        if index_cutover.manifest(staged) != before or index_cutover.manifest(source_data) != before:
            raise ValueError("sqlite_changed_during_snapshot")
        with closing(sqlite3.connect((staged / "app.sqlite3").as_uri() + "?mode=ro", uri=True)) as snapshot:
            if snapshot.execute("PRAGMA integrity_check").fetchone()[0] != "ok" or snapshot.execute("PRAGMA foreign_key_check").fetchone():
                raise ValueError("sqlite_snapshot_integrity_failed")
            if snapshot.execute("SELECT 1 FROM documents WHERE status IN ('queued','indexing','deleting') LIMIT 1").fetchone():
                raise ValueError("snapshot_index_queue_not_drained")
            if snapshot.execute("SELECT 1 FROM messages WHERE status='streaming' LIMIT 1").fetchone():
                raise ValueError("snapshot_has_active_answer")
            _, verified, _ = vector_integrity.verify_sql_snapshot(snapshot)
            counts = import_sqlite(snapshot, target)
        shutil.copytree(staged, target, ignore=shutil.ignore_patterns("app.sqlite3", "app.sqlite3-wal", "app.sqlite3-shm", "chroma"))
        # The application checks this marker before serving any writes. MySQL
        # DDL commits independently, so an interrupted copy is never startable.
        with mysql_storage.raw_connection() as raw, raw.cursor() as cursor:
            cursor.execute("INSERT INTO rag_write_guard VALUES (1)")
    return {"tables": len(counts), "rows": counts, "verified_vectors": verified}


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--source-data", type=Path, required=True)
    parser.add_argument("--target-data", type=Path, required=True)
    args = parser.parse_args()
    print(json.dumps(migrate(args.source_data, args.target_data), ensure_ascii=True))
