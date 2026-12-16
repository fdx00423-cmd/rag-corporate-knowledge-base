import json
import os
import sqlite3
from contextlib import closing, contextmanager
from pathlib import Path

from dotenv import load_dotenv

import document_digest
import index_tasks

BASE = Path(__file__).resolve().parent
load_dotenv(BASE.parent / ".env")
DATA = Path(os.getenv("KB_DATA_DIR", str(BASE / "data"))).resolve()


def mysql_enabled():
    backend = os.getenv("KB_SQL_BACKEND", "sqlite")
    if backend not in {"sqlite", "mysql"}:
        raise ValueError("invalid_database_backend")
    return backend == "mysql"


class DependencyMigrationConflict(RuntimeError):
    """Observable, content-free failure; callers may inspect report before retrying."""

    def __init__(self, report):
        self.report = report
        # Only answer IDs, counts and a fixed error code; no locators/text/digests.
        super().__init__(json.dumps({"error_code": "dependency_migration_conflict", **report}, sort_keys=True))


def preflight_answer_dependencies(connection=None):
    """Read-only new-key conflict report. Does NOT call init or modify caller state.

    Conflicting rows counts ALL rows in ambiguous groups; excess rows counts N-1
    per group. No automatic deduplication is permitted. The returned answer list
    is complete, ordered by answer_message_id, and contains IDs and counts only.
    Without a connection, open the configured database with mode=ro and query_only;
    a missing database raises rather than silently creating an empty database.
    init runs this again under BEGIN IMMEDIATE, so a standalone preflight cannot
    introduce a check/use race during the actual migration.
    """
    if connection is None:
        uri = (DATA / "app.sqlite3").resolve().as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True, timeout=10)) as readonly:
            readonly.execute("PRAGMA query_only=ON")
            readonly.execute("BEGIN")
            return preflight_answer_dependencies(readonly)
    exists = connection.execute("""
        SELECT 1 FROM sqlite_master WHERE type='table' AND name='answer_dependencies'
    """).fetchone() is not None
    answers = []
    if exists:
        cursor = connection.execute("""
            WITH conflicting_keys AS (
                SELECT answer_message_id,count(*) AS row_count
                FROM answer_dependencies
                GROUP BY tenant_id,answer_message_id,document_id,chunk_id,version
                HAVING count(*)>1
            )
            SELECT answer_message_id,count(*) AS conflicting_groups,
                   sum(row_count) AS conflicting_rows,sum(row_count-1) AS excess_rows
            FROM conflicting_keys GROUP BY answer_message_id ORDER BY answer_message_id
        """)
        fields = ("answer_message_id", "conflicting_groups", "conflicting_rows", "excess_rows")
        answers = [dict(zip(fields, row)) for row in cursor]
    return {
        "table_exists": exists,
        "conflicting_groups": sum(row["conflicting_groups"] for row in answers),
        "conflicting_rows": sum(row["conflicting_rows"] for row in answers),
        "excess_rows": sum(row["excess_rows"] for row in answers),
        "answers": answers,
    }


class CacheGateMigrationConflict(RuntimeError):
    """Mode migration blocked; expose metadata/counts, never answer/source text."""

    def __init__(self, report):
        self.report = report
        super().__init__(json.dumps({"error_code": "cache_gate_migration_blocked", **report}, sort_keys=True))


def preflight_cache_gate_schema(connection=None):
    """Read-only, no init/DDL. Repeat under init's BEGIN IMMEDIATE before writes.

    Legacy missing/NULL mode maps to pre_b_gate ONLY for checking/copying rows.
    Missing/NULL decision_kind maps to unknown in EVERY mode; never infer from
    reason_code. Conflict checks use the full seven-column target key.
    Conflicts are reported, never merged. Unknown provenance is informational:
    preserve it for the future reader's fail-closed whitelist, never promote it.
    """
    if connection is None:
        uri = (DATA / "app.sqlite3").resolve().as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True, timeout=10)) as readonly:
            readonly.execute("PRAGMA query_only=ON")
            readonly.execute("BEGIN")
            return preflight_cache_gate_schema(readonly)
    tables = {}
    required = {
        "answer_freshness": ("seq_source", "seq_protocol_version", "seq_epoch"),
        "knowledge_bases": ("protocol_version", "epoch", "ready"),
    }
    for table, fields in required.items():
        columns = {row[1] for row in connection.execute(f"PRAGMA table_info({table})")}
        tables[table] = {
            "exists": bool(columns), "missing_columns": [field for field in fields if field not in columns],
            "rows": connection.execute(f"SELECT count(*) FROM {table}").fetchone()[0] if columns else 0,
        }
        if table == "answer_freshness":
            tables[table]["unknown_source_answer_ids"] = [row[0] for row in connection.execute("""
                SELECT answer_message_id FROM answer_freshness
                WHERE seq_source IS NULL OR seq_source NOT IN ('legacy_unverified','generated_verified','backfilled')
                ORDER BY answer_message_id
            """)] if "seq_source" in columns else []
            tables[table]["incomplete_basis_answer_ids"] = [row[0] for row in connection.execute("""
                SELECT answer_message_id FROM answer_freshness
                WHERE seq_source IN ('generated_verified','backfilled')
                  AND (seq_protocol_version IS NULL OR seq_epoch IS NULL OR checked_change_seq IS NULL)
                ORDER BY answer_message_id
            """)] if {"seq_source", "seq_protocol_version", "seq_epoch", "checked_change_seq"} <= columns else []
        else:
            tables[table]["invalid_protocol_kb_ids"] = [row[0] for row in connection.execute("""
                SELECT id FROM knowledge_bases WHERE ready IS NULL OR ready NOT IN (0,1)
                  OR (protocol_version IS NOT NULL AND (typeof(protocol_version)!='integer' OR protocol_version<1))
                  OR (epoch IS NOT NULL AND (typeof(epoch)!='integer' OR epoch<1))
                  OR (ready=1 AND (protocol_version IS NULL OR epoch IS NULL)) ORDER BY id
            """)] if {"protocol_version", "epoch", "ready"} <= columns else []
    columns = {row[1] for row in connection.execute("PRAGMA table_info(cache_fallback_daily_counts)")}
    expected = {"tenant_id", "bucket_date", "kb_id", "metric_type", "reason_code", "attempt_count", "updated_at"}
    mode = {"table_exists": bool(columns), "has_mode": "mode" in columns,
            "has_decision_kind": "decision_kind" in columns, "rows": 0,
            "missing_required_columns": sorted(expected - columns) if columns else [],
            "null_mode_rows": 0, "invalid_mode_rows": 0, "invalid_data_rows": 0,
            "null_decision_kind_rows": 0, "invalid_decision_kind_rows": 0,
            "conflicting_groups": 0, "conflicting_rows": 0, "excess_rows": 0, "conflicts": []}
    if columns:
        mode["rows"] = connection.execute("SELECT count(*) FROM cache_fallback_daily_counts").fetchone()[0]
    if columns and not mode["missing_required_columns"]:
        expression = "coalesce(mode,'pre_b_gate')" if mode["has_mode"] else "'pre_b_gate'"
        kind_expression = "coalesce(decision_kind,'unknown')" if mode["has_decision_kind"] else "'unknown'"
        if mode["has_decision_kind"]:
            mode["null_decision_kind_rows"], mode["invalid_decision_kind_rows"] = connection.execute("""
                SELECT coalesce(sum(decision_kind IS NULL),0),coalesce(sum(
                    decision_kind IS NOT NULL AND (decision_kind NOT IN ('unknown','soft','hard')
                    OR (metric_type!='fallback' AND decision_kind!='unknown'))),0)
                FROM cache_fallback_daily_counts
            """).fetchone()
        if mode["has_mode"]:
            mode["null_mode_rows"], mode["invalid_mode_rows"] = connection.execute("""
                SELECT coalesce(sum(mode IS NULL),0),coalesce(sum(mode IS NOT NULL AND mode NOT IN
                    ('pre_b_gate','observe','enforce')),0) FROM cache_fallback_daily_counts
            """).fetchone()
        mode["invalid_data_rows"] = connection.execute("""
            SELECT count(*) FROM cache_fallback_daily_counts
            WHERE tenant_id IS NULL OR bucket_date IS NULL OR kb_id IS NULL OR updated_at IS NULL
               OR metric_type IS NULL OR reason_code IS NULL OR attempt_count IS NULL
               OR typeof(attempt_count)!='integer' OR attempt_count<0
               OR NOT ((metric_type IN ('lookup_attempt','candidate_hit') AND reason_code='none')
                    OR (metric_type='fallback' AND reason_code IN (
                        'missing_dependency_snapshot','knowledge_changed_since_snapshot',
                        'change_seq_unavailable','change_seq_regressed','source_not_fresh')))
        """).fetchone()[0]
        fields = ("tenant_id", "bucket_date", "kb_id", "mode", "metric_type", "decision_kind", "reason_code",
                  "conflicting_rows", "excess_rows")
        rows = connection.execute(f"""
            SELECT tenant_id,bucket_date,kb_id,{expression} AS target_mode,metric_type,
                   {kind_expression} AS target_kind,reason_code,count(*),count(*)-1
            FROM cache_fallback_daily_counts WHERE {expression} IN ('pre_b_gate','observe','enforce')
                AND {kind_expression} IN ('unknown','soft','hard')
                AND ((metric_type IN ('lookup_attempt','candidate_hit') AND reason_code='none')
                    OR (metric_type='fallback' AND reason_code IN (
                        'missing_dependency_snapshot','knowledge_changed_since_snapshot',
                        'change_seq_unavailable','change_seq_regressed','source_not_fresh')))
            GROUP BY tenant_id,bucket_date,kb_id,{expression},metric_type,{kind_expression},reason_code
            HAVING count(*)>1 ORDER BY tenant_id,bucket_date,kb_id,target_mode,metric_type,target_kind,reason_code
        """)
        mode["conflicts"] = [dict(zip(fields, row)) for row in rows]
        mode["conflicting_groups"] = len(mode["conflicts"])
        mode["conflicting_rows"] = sum(row["conflicting_rows"] for row in mode["conflicts"])
        mode["excess_rows"] = sum(row["excess_rows"] for row in mode["conflicts"])
    staging = connection.execute("""
        SELECT 1 FROM sqlite_master WHERE name='cache_fallback_daily_counts_v2'
    """).fetchone() is not None
    return {"fields": tables, "mode": mode, "staging_exists": staging,
            "blocking": bool(mode["missing_required_columns"] or mode["invalid_mode_rows"]
                             or mode["invalid_decision_kind_rows"] or mode["invalid_data_rows"]
                             or mode["conflicting_groups"] or staging)}


class AuditMigrationConflict(RuntimeError):
    """Audit migration blocked: metadata/counts only, never audit contents."""

    def __init__(self, report):
        self.report = report
        super().__init__(json.dumps({"error_code": "audit_migration_blocked", **report}, sort_keys=True))


def preflight_audit_events(connection=None):
    """Read-only; no init/DDL. Recheck under init's write lock BEFORE all DDL.

    Existing target already belongs to the old schema. Only source/reason_code
    are additive; no new unique key and no historical UPDATE/reclassification.
    Missing source will read as its DDL DEFAULT legacy after ADD COLUMN.
    """
    if connection is None:
        uri = (DATA / "app.sqlite3").resolve().as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True, timeout=10)) as readonly:
            readonly.execute("PRAGMA query_only=ON")
            readonly.execute("BEGIN")
            return preflight_audit_events(readonly)
    columns = {row[1] for row in connection.execute("PRAGMA table_info(audit_events)")}
    required = {"id", "actor", "action", "target", "created_at"}
    missing = sorted(required - columns) if columns else []
    rows = connection.execute("SELECT count(*) FROM audit_events").fetchone()[0] if columns else 0
    conflicts = connection.execute("""SELECT count(*) FROM (
        SELECT id FROM audit_events GROUP BY id HAVING count(*)>1)""").fetchone()[0] if "id" in columns else 0
    invalid = connection.execute("""SELECT count(*) FROM audit_events
        WHERE id IS NULL OR actor IS NULL OR action IS NULL OR target IS NULL OR created_at IS NULL
        """).fetchone()[0] if columns and not missing else 0
    invalid_source = connection.execute("""SELECT count(*) FROM audit_events
        WHERE source IS NULL OR source NOT IN ('legacy','http','cli')
        """).fetchone()[0] if "source" in columns else 0
    return {"table_exists": bool(columns), "rows": rows, "missing_required_columns": missing,
            "missing_additive_columns": [name for name in ("source", "reason_code") if name not in columns],
            "conflicting_id_groups": conflicts, "invalid_required_rows": invalid,
            "invalid_source_rows": invalid_source,
            "blocking": bool(missing or conflicts or invalid or invalid_source)}


@contextmanager
def connect():
    if mysql_enabled():
        from mysql_storage import connect as mysql_connect

        with mysql_connect() as connection:
            yield connection
        return
    db = sqlite3.connect(DATA / "app.sqlite3", timeout=10)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA foreign_keys=ON")
    try:
        with db:
            yield db
    finally:
        db.close()


def init(*, after_schema=None):
    DATA.mkdir(parents=True, exist_ok=True)
    if mysql_enabled():
        if after_schema is not None:
            raise ValueError("mysql_migration_required")
        with connect() as connection:
            if connection.execute("SELECT id FROM rag_write_guard WHERE id=1").fetchone() is None:
                raise ValueError("mysql_migration_required")
            columns = {row[1] for row in connection.execute("PRAGMA table_info(documents)")}
            if "department" not in columns:
                raise ValueError("department_migration_required: run backend/migrate_department_access.py with a migration account")
            user_columns = {row[1] for row in connection.execute("PRAGMA table_info(users)")}
            if not {"department_session_from", "department_session_to"} <= user_columns:
                raise ValueError("department_session_migration_required: run backend/migrate_department_access.py")
            require_workbench_schema(connection)
            require_document_digest_schema(connection)
            require_ontology_schema(connection)
            document_digest.require_mysql_backfill(connection)
            require_review_workflow_schema(connection)
            import kb_visibility
            kb_visibility.require_schema(connection)
            import vector_retirement
            vector_retirement.require_schema(connection)
            import vector_sync
            vector_sync.require_schema(connection)
            import evaluation_history
            evaluation_history.require_schema(connection)
            import evaluation_remediation
            for table in evaluation_remediation.TABLES:
                if not list(connection.execute(f"PRAGMA table_info({table})")):
                    raise ValueError("evaluation_remediation_migration_required: run backend/migrate_environment_mysql.py")
            connection.execute("BEGIN IMMEDIATE")
            import org_schema
            org_schema.initialize(connection, mysql=True)
            evaluation_remediation.backfill(connection)
            for table, required in (("environment_alarm_review_scopes", {"alarm_id", "kb_id"}),
                                    ("closure_reviews", {"kind", "source_id", "archive_note", "source_chunk_id", "source_version", "source_excerpt", "source_recheck", "suggestion", "outcome", "document_id"}),
                                    ("closure_alerts", {"kind", "source_id", "stage", "due", "recipient", "level"})):
                columns = {row[1] for row in connection.execute(f"PRAGMA table_info({table})")}
                if not required <= columns:
                    raise ValueError("closure_migration_required: run backend/migrate_environment_mysql.py")
            import closure
            closure.backfill_alarm_scopes(connection)
        return
    with connect() as db:
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("BEGIN IMMEDIATE")
        report = preflight_answer_dependencies(db)
        if report["conflicting_groups"]:
            raise DependencyMigrationConflict(report)
        gate_report = preflight_cache_gate_schema(db)
        if gate_report["blocking"]:
            raise CacheGateMigrationConflict(gate_report)
        audit_report = preflight_audit_events(db)
        if audit_report["blocking"]:
            raise AuditMigrationConflict(audit_report)
        index_report = index_tasks.preflight(db)
        if index_report["schema_errors"]:
            raise index_tasks.IndexTaskMigrationConflict(index_report["schema_errors"])
        # This fixed bootstrap DDL contains only simple statements, no triggers
        # or semicolons in literals. Do NOT use executescript: its implicit commit
        # would release the preflight write lock and break full migration rollback.
        for statement in """
            CREATE TABLE IF NOT EXISTS users (
                id INTEGER PRIMARY KEY,
                username TEXT UNIQUE NOT NULL,
                password_hash TEXT NOT NULL,
                role TEXT NOT NULL CHECK(role IN ('admin', 'user'))
            );
            CREATE TABLE IF NOT EXISTS audit_events (
                id INTEGER PRIMARY KEY,
                actor TEXT NOT NULL,
                action TEXT NOT NULL,
                target TEXT NOT NULL,
                created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
            );
            CREATE TABLE IF NOT EXISTS knowledge_bases (
                id TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                description TEXT NOT NULL,
                deleting INTEGER NOT NULL DEFAULT 0
            );
            CREATE TABLE IF NOT EXISTS documents (
                id TEXT PRIMARY KEY,
                kb_id TEXT NOT NULL REFERENCES knowledge_bases(id) ON DELETE CASCADE,
                filename TEXT NOT NULL,
                content BLOB NOT NULL,
                content_digest VARCHAR(64),
                status TEXT NOT NULL DEFAULT 'queued',
                error TEXT,
                chunk_count INTEGER NOT NULL DEFAULT 0
            );
            CREATE INDEX IF NOT EXISTS documents_kb ON documents(kb_id, status);
            CREATE INDEX IF NOT EXISTS documents_delete_queue ON documents(id) WHERE status='deleting';
            CREATE TABLE IF NOT EXISTS document_chunks (
                chunk_id TEXT PRIMARY KEY,
                document_id TEXT NOT NULL REFERENCES documents(id) ON DELETE CASCADE,
                version INTEGER NOT NULL,
                locator TEXT NOT NULL,
                excerpt TEXT NOT NULL,
                digest TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS chunks_document ON document_chunks(document_id, version);
            CREATE TABLE IF NOT EXISTS citation_checks (
                id INTEGER PRIMARY KEY,
                conversation_id TEXT NOT NULL,
                message_id INTEGER NOT NULL,
                number INTEGER,
                chunk_id TEXT,
                result TEXT NOT NULL,
                reason TEXT,
                created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
            );
            CREATE INDEX IF NOT EXISTS citation_checks_message ON citation_checks(conversation_id, message_id);
            CREATE TABLE IF NOT EXISTS conversations (
                id TEXT PRIMARY KEY,
                user_id INTEGER NOT NULL REFERENCES users(id),
                kb_id TEXT NOT NULL REFERENCES knowledge_bases(id) ON DELETE CASCADE,
                title TEXT NOT NULL DEFAULT '新会话'
            );
            CREATE INDEX IF NOT EXISTS conversations_owner ON conversations(user_id, kb_id);
            CREATE TABLE IF NOT EXISTS messages (
                id INTEGER PRIMARY KEY,
                conversation_id TEXT NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
                role TEXT NOT NULL,
                content TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'done',
                citations TEXT NOT NULL DEFAULT '[]'
            );
            CREATE INDEX IF NOT EXISTS messages_history ON messages(conversation_id, id);
            CREATE UNIQUE INDEX IF NOT EXISTS messages_one_stream ON messages(conversation_id)
                WHERE status = 'streaming';
            CREATE TABLE IF NOT EXISTS confidence_events (
                id TEXT PRIMARY KEY,
                conversation_id TEXT NOT NULL,
                message_id INTEGER NOT NULL,
                state TEXT NOT NULL DEFAULT 'pending',
                level TEXT,
                score REAL,
                raw_score REAL,
                signals TEXT,
                reason_codes TEXT NOT NULL DEFAULT '[]',
                thresholds TEXT NOT NULL,
                rule_version TEXT NOT NULL,
                disposition TEXT,
                clarification TEXT,
                created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
                UNIQUE(conversation_id, message_id)
            );
            CREATE INDEX IF NOT EXISTS confidence_events_time ON confidence_events(created_at);
            CREATE TABLE IF NOT EXISTS review_tickets (
                id TEXT PRIMARY KEY,
                event_id TEXT UNIQUE REFERENCES confidence_events(id),
                conversation_id TEXT NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
                owner_id INTEGER NOT NULL REFERENCES users(id),
                question TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'pending' CHECK(status IN ('pending','in_progress','resolved')),
                created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
                updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
            );
            CREATE INDEX IF NOT EXISTS review_tickets_conversation ON review_tickets(conversation_id);
            CREATE INDEX IF NOT EXISTS review_tickets_status ON review_tickets(status, created_at);
            CREATE TABLE IF NOT EXISTS answer_feedback (
                conversation_id TEXT NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
                answer_message_id INTEGER NOT NULL REFERENCES messages(id) ON DELETE CASCADE,
                user_id INTEGER NOT NULL REFERENCES users(id),
                created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
                PRIMARY KEY(conversation_id, answer_message_id)
            );
            CREATE TABLE IF NOT EXISTS knowledge_gaps (
                id TEXT PRIMARY KEY,
                domain TEXT NOT NULL,
                topic TEXT NOT NULL,
                suggested_type TEXT NOT NULL,
                rule_version TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'pending' CHECK(status IN ('pending','resolved','ignored')),
                updated_at TEXT,
                updated_by TEXT,
                closed_at TEXT,
                revalidation_generation TEXT,
                revalidated_at TEXT,
                revalidation_result TEXT,
                revalidation_evidence TEXT,
                revalidation_reason TEXT,
                resolved_by TEXT,
                note TEXT NOT NULL DEFAULT ''
            );
            CREATE INDEX IF NOT EXISTS knowledge_gaps_status ON knowledge_gaps(status, domain);
            CREATE TABLE IF NOT EXISTS gap_occurrences (
                conversation_id TEXT NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
                answer_message_id INTEGER NOT NULL REFERENCES messages(id) ON DELETE CASCADE,
                question_message_id INTEGER NOT NULL REFERENCES messages(id) ON DELETE CASCADE,
                gap_id TEXT NOT NULL REFERENCES knowledge_gaps(id),
                department TEXT NOT NULL,
                sample TEXT NOT NULL,
                triggers TEXT NOT NULL,
                citation_issue INTEGER NOT NULL DEFAULT 0,
                first_seen TEXT NOT NULL,
                last_seen TEXT NOT NULL,
                PRIMARY KEY(conversation_id, answer_message_id)
            );
            CREATE INDEX IF NOT EXISTS gap_occurrences_group ON gap_occurrences(gap_id, last_seen);
            CREATE TABLE IF NOT EXISTS retrieval_traces (
                conversation_id TEXT NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
                answer_message_id INTEGER NOT NULL REFERENCES messages(id) ON DELETE CASCADE,
                trace TEXT NOT NULL,
                PRIMARY KEY(conversation_id, answer_message_id)
            );
            CREATE TABLE IF NOT EXISTS feedback_revisions (
                id INTEGER PRIMARY KEY,
                conversation_id TEXT NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
                answer_message_id INTEGER NOT NULL REFERENCES messages(id) ON DELETE CASCADE,
                user_id INTEGER NOT NULL REFERENCES users(id),
                kind TEXT NOT NULL CHECK(kind IN ('reaction','correction')),
                version INTEGER NOT NULL,
                payload TEXT NOT NULL,
                created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
                UNIQUE(conversation_id, answer_message_id, kind, version)
            );
            CREATE TABLE IF NOT EXISTS badcases (
                id TEXT PRIMARY KEY,
                conversation_id TEXT NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
                answer_message_id INTEGER NOT NULL REFERENCES messages(id) ON DELETE CASCADE,
                status TEXT NOT NULL DEFAULT 'pending',
                cause TEXT,
                tags TEXT NOT NULL DEFAULT '[]',
                review_refs TEXT,
                note TEXT NOT NULL DEFAULT '',
                updated_by TEXT,
                updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
                UNIQUE(conversation_id, answer_message_id)
            );
            CREATE INDEX IF NOT EXISTS badcases_status ON badcases(status,cause);
            CREATE TABLE IF NOT EXISTS evaluation_samples (
                id TEXT PRIMARY KEY,
                badcase_id TEXT NOT NULL REFERENCES badcases(id) ON DELETE CASCADE,
                version INTEGER NOT NULL,
                fingerprint TEXT NOT NULL,
                correction_id INTEGER REFERENCES feedback_revisions(id) ON DELETE CASCADE,
                question TEXT NOT NULL,
                expected_action TEXT NOT NULL,
                expected_answer TEXT NOT NULL,
                citations TEXT NOT NULL,
                cause TEXT NOT NULL,
                reviewed_by TEXT NOT NULL,
                created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
                UNIQUE(badcase_id, version),
                UNIQUE(badcase_id, fingerprint)
            );
            CREATE TABLE IF NOT EXISTS semantic_cache_entries (
                id TEXT PRIMARY KEY,
                namespace TEXT NOT NULL,
                query_fingerprint TEXT NOT NULL,
                semantic_fingerprint TEXT NOT NULL,
                guard TEXT NOT NULL,
                embedding TEXT NOT NULL,
                payload TEXT NOT NULL,
                tokens INTEGER NOT NULL,
                token_basis TEXT NOT NULL,
                created_at REAL NOT NULL,
                expires_at REAL NOT NULL
            );
            CREATE INDEX IF NOT EXISTS semantic_cache_namespace ON semantic_cache_entries(namespace,created_at DESC);
            CREATE INDEX IF NOT EXISTS semantic_cache_expiry ON semantic_cache_entries(expires_at);
            CREATE TABLE IF NOT EXISTS cache_events (
                conversation_id TEXT NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
                message_id INTEGER NOT NULL REFERENCES messages(id) ON DELETE CASCADE,
                outcome TEXT NOT NULL CHECK(outcome IN ('hit','miss')),
                reason TEXT,
                cache_id TEXT,
                similarity REAL,
                saved_tokens INTEGER NOT NULL DEFAULT 0,
                token_basis TEXT,
                verdict TEXT CHECK(verdict IN ('correct','incorrect')),
                reviewed_by TEXT,
                created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
                PRIMARY KEY(conversation_id,message_id)
            );
        """.split(";"):
            if statement.strip():
                db.execute(statement)
        columns = {column["name"] for column in db.execute("PRAGMA table_info(users)")}
        if "active" not in columns:
            db.execute("ALTER TABLE users ADD COLUMN active INTEGER NOT NULL DEFAULT 1")
        if "token_version" not in columns:
            db.execute("ALTER TABLE users ADD COLUMN token_version INTEGER NOT NULL DEFAULT 0")
        for column in ("department_session_from", "department_session_to"):
            if column not in columns:
                db.execute(f"ALTER TABLE users ADD COLUMN {column} INTEGER")
        if "department" not in columns:
            db.execute("ALTER TABLE users ADD COLUMN department TEXT")
        columns = {column["name"] for column in db.execute("PRAGMA table_info(documents)")}
        if "department" not in columns:
            db.execute("ALTER TABLE documents ADD COLUMN department TEXT")
        db.execute("CREATE INDEX IF NOT EXISTS documents_department ON documents(kb_id,department,status)")
        if "version" not in columns:
            db.execute("ALTER TABLE documents ADD COLUMN version INTEGER NOT NULL DEFAULT 1")
        if "classification" not in columns:
            db.execute("ALTER TABLE documents ADD COLUMN classification TEXT NOT NULL DEFAULT 'shared' CHECK(classification IN ('shared','restricted'))")
        if "source_url" not in columns:
            db.execute("ALTER TABLE documents ADD COLUMN source_url TEXT")
        if "source_indexed" not in columns:
            db.execute("ALTER TABLE documents ADD COLUMN source_indexed INTEGER NOT NULL DEFAULT 0")
        if "index_generation" not in columns:
            db.execute("ALTER TABLE documents ADD COLUMN index_generation TEXT")
        columns = {column["name"] for column in db.execute("PRAGMA table_info(messages)")}
        if "citation_status" not in columns:
            db.execute("ALTER TABLE messages ADD COLUMN citation_status TEXT")
        if "question_department" not in columns:
            db.execute("ALTER TABLE messages ADD COLUMN question_department TEXT")
        if "asked_at" not in columns:
            db.execute("ALTER TABLE messages ADD COLUMN asked_at TEXT")
        if "graph_thread_id" not in columns:
            db.execute("ALTER TABLE messages ADD COLUMN graph_thread_id TEXT")
        if "graph_initial_state" not in columns:
            db.execute("ALTER TABLE messages ADD COLUMN graph_initial_state TEXT")
        columns = {column["name"] for column in db.execute("PRAGMA table_info(confidence_events)")}
        if "question_message_id" not in columns:
            db.execute("ALTER TABLE confidence_events ADD COLUMN question_message_id INTEGER")
        columns = {column["name"] for column in db.execute("PRAGMA table_info(answer_feedback)")}
        if "reaction" not in columns:
            db.execute("ALTER TABLE answer_feedback ADD COLUMN reaction TEXT NOT NULL DEFAULT 'down' CHECK(reaction IN ('up','down'))")
        columns = {column["name"] for column in db.execute("PRAGMA table_info(document_chunks)")}
        if "indexed_at" not in columns:
            db.execute("ALTER TABLE document_chunks ADD COLUMN indexed_at TEXT")
            db.execute("""
                UPDATE document_chunks SET indexed_at=strftime('%Y-%m-%dT%H:%M:%fZ', 'now')
                WHERE document_id IN (SELECT id FROM documents WHERE status='ready' AND source_indexed=1)
            """)
        _init_freshness(db)
        import kb_visibility
        kb_visibility.init_sqlite(db)
        _init_cache_gate_fields(db)
        _init_audit_fields(db)
        _init_workbench(db)
        require_document_digest_schema(db)
        document_digest.init_sqlite(db)
        _init_review_workflow(db)
        import evaluation_history
        evaluation_history.init_schema(db)
        import evaluation_remediation
        for table, columns in evaluation_remediation.TABLES.items():
            db.execute(f"CREATE TABLE IF NOT EXISTS {table} ({columns})")
        evaluation_remediation.backfill(db)
        import environment_monitor
        environment_monitor.init_sqlite(db)
        import closure
        db.execute(closure.SCHEMA)
        db.execute(closure.ALERT_SCHEMA)
        closure.backfill_alarm_scopes(db)
        if "archive_note" not in {row[1] for row in db.execute("PRAGMA table_info(closure_reviews)")}:
            db.execute("ALTER TABLE closure_reviews ADD COLUMN archive_note VARCHAR(1000)")
        review_columns = {row[1] for row in db.execute("PRAGMA table_info(closure_reviews)")}
        for column, ddl in (("source_chunk_id", "VARCHAR(128)"), ("source_version", "BIGINT"), ("source_excerpt", "LONGTEXT"),
                             ("source_recheck", "INTEGER NOT NULL DEFAULT 0")):
            if column not in review_columns:
                db.execute(f"ALTER TABLE closure_reviews ADD COLUMN {column} {ddl}")
        if "source_excerpt" not in review_columns:
            db.execute("""UPDATE closure_reviews SET source_excerpt=(SELECT c.excerpt FROM document_chunks c
                WHERE c.chunk_id=closure_reviews.source_chunk_id AND c.document_id=closure_reviews.document_id
                AND c.version=closure_reviews.source_version) WHERE outcome='existing' AND source_chunk_id IS NOT NULL""")
        index_tasks.init_schema(db)
        import vector_sync
        vector_sync.init_schema(db)
        import snapshot_cache
        snapshot_cache.init_sqlite(db)
        import org_schema
        org_schema.initialize(db)
        if after_schema is not None:
            return after_schema(db)


ONTOLOGY_TASK_SCHEMA = """CREATE TABLE IF NOT EXISTS ontology_tasks (
    id VARCHAR(64) PRIMARY KEY, kb_id VARCHAR(128) NOT NULL REFERENCES knowledge_bases(id) ON DELETE CASCADE,
    document_id VARCHAR(128) NOT NULL, version BIGINT NOT NULL, department VARCHAR(128) NOT NULL,
    state VARCHAR(16) NOT NULL, revision BIGINT NOT NULL, snapshot TEXT NOT NULL, history TEXT NOT NULL,
    updated_at VARCHAR(48) NOT NULL,
    CHECK(state IN ('assigned','submitted','returned','closed','cancelled')))"""

FORECAST_SCHEMA = """CREATE TABLE IF NOT EXISTS policy_forecasts (
    id VARCHAR(64) PRIMARY KEY, kb_id VARCHAR(128) NOT NULL REFERENCES knowledge_bases(id) ON DELETE CASCADE,
    binding VARCHAR(64) NOT NULL, forecast LONGTEXT NOT NULL, created_at DOUBLE NOT NULL)"""


PUBLICATION_TASK_SCHEMA = """CREATE TABLE IF NOT EXISTS publication_tasks (
    id VARCHAR(64) PRIMARY KEY, document_id VARCHAR(128) NOT NULL REFERENCES documents(id) ON DELETE CASCADE,
    version BIGINT NOT NULL, gap_id VARCHAR(128) NOT NULL, question_id BIGINT NOT NULL,
    department VARCHAR(128) NOT NULL, reason VARCHAR(32) NOT NULL, created_at DOUBLE NOT NULL,
    reviewed_by VARCHAR(255), reviewed_at DOUBLE)"""


WORKBENCH_COLUMNS = {
    "evaluation_samples": {
        "initial_state": ("TEXT", "VARCHAR(16)"),
        "initial_token": ("TEXT", "VARCHAR(32)"),
        "initial_due": ("REAL", "DOUBLE"),
        "initial_run_id": ("TEXT", "VARCHAR(128)"),
    },
    "documents": {
        "gap_review_origin": ("TEXT", "VARCHAR(16)"),
        "policy_publication": ("TEXT", "LONGTEXT"),
        "release_impact": ("TEXT", "LONGTEXT"),
        "impact_pending": ("INTEGER NOT NULL DEFAULT 0", "BIGINT NOT NULL DEFAULT 0"),
    },
    "gap_occurrences": {"resolution_notice": ("TEXT", "LONGTEXT"), "resolution_feedback": ("TEXT", "LONGTEXT")},
    "conversations": {"memory_question_id": ("INTEGER", "BIGINT")},
    "users": {"department_admin": ("INTEGER NOT NULL DEFAULT 0", "BIGINT NOT NULL DEFAULT 0")},
    "knowledge_gaps": {
        "owner_department": ("TEXT", "VARCHAR(128)"),
        "assigned_username": ("TEXT", "VARCHAR(128)"),
        "open_stage": ("TEXT", "VARCHAR(48)"),
        "revision": ("INTEGER NOT NULL DEFAULT 0", "BIGINT NOT NULL DEFAULT 0"),
        "document_id": ("TEXT", "VARCHAR(128)"),
        "document_version": ("INTEGER", "BIGINT"),
        "document_refs": ("TEXT", "LONGTEXT"),
        "submitted_by": ("TEXT", "VARCHAR(128)"),
        "submission_note": ("TEXT", "LONGTEXT"),
        "auto_review": ("TEXT", "LONGTEXT"),
        "feedback_hold_at": ("TEXT", "VARCHAR(48)"),
        "regression_baseline": ("TEXT", "LONGTEXT"),
        "regression_report": ("TEXT", "LONGTEXT"),
        "regression_job": ("TEXT", "LONGTEXT"),
        "regression_trigger": ("TEXT", "LONGTEXT"),
        "regression_boundaries": ("TEXT", "LONGTEXT"),
        "policy_review_signature": ("TEXT", "VARCHAR(64)"),
        "ticket_review_signature": ("TEXT", "VARCHAR(64)"),
        "revalidation_generation": ("TEXT", "LONGTEXT"),
        "revalidated_at": ("TEXT", "VARCHAR(128)"),
        "revalidation_result": ("TEXT", "VARCHAR(48)"),
        "revalidation_evidence": ("TEXT", "LONGTEXT"),
        "revalidation_reason": ("TEXT", "LONGTEXT"),
        "resolved_by": ("TEXT", "VARCHAR(128)"),
    },
}


ONTOLOGY_SCHEMA = """CREATE TABLE IF NOT EXISTS ontology_drafts (
    id TEXT PRIMARY KEY, kb_id TEXT NOT NULL,
    document_id TEXT NOT NULL REFERENCES documents(id) ON DELETE CASCADE,
    version INTEGER NOT NULL, actor_id INTEGER NOT NULL, token_version INTEGER NOT NULL,
    state TEXT NOT NULL, result TEXT, updated_at TEXT NOT NULL,
    UNIQUE(document_id,version)
);
CREATE INDEX IF NOT EXISTS ontology_draft_queue ON ontology_drafts(state,updated_at);
CREATE TABLE IF NOT EXISTS ontology_processes (
    document_id TEXT PRIMARY KEY REFERENCES documents(id) ON DELETE CASCADE,
    kb_id TEXT NOT NULL REFERENCES knowledge_bases(id) ON DELETE CASCADE,
    version INTEGER NOT NULL, stamp TEXT NOT NULL, definition TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ontology_process_space ON ontology_processes(kb_id);
CREATE TABLE IF NOT EXISTS ontology_models (
    kb_id TEXT PRIMARY KEY REFERENCES knowledge_bases(id) ON DELETE CASCADE,
    revision INTEGER NOT NULL, definition TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS ontology_versions (
    kb_id TEXT NOT NULL REFERENCES knowledge_bases(id) ON DELETE CASCADE,
    revision INTEGER NOT NULL, definition TEXT NOT NULL, origins TEXT NOT NULL,
    actor TEXT NOT NULL, created_at TEXT NOT NULL, restored_from INTEGER,
    PRIMARY KEY(kb_id,revision)
);
CREATE TABLE IF NOT EXISTS ontology_rechecks (
    kb_id TEXT PRIMARY KEY REFERENCES knowledge_bases(id) ON DELETE CASCADE,
    fingerprint TEXT NOT NULL, checked_at TEXT NOT NULL, report TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS ontology_evaluations (
    id TEXT PRIMARY KEY, kb_id TEXT NOT NULL REFERENCES knowledge_bases(id) ON DELETE CASCADE,
    suite_hash TEXT NOT NULL, revision INTEGER NOT NULL, created_at TEXT NOT NULL,
    summary TEXT NOT NULL, report TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ontology_eval_history ON ontology_evaluations(kb_id,created_at);
CREATE TABLE IF NOT EXISTS ontology_passages (
    chunk_id TEXT PRIMARY KEY REFERENCES document_chunks(chunk_id) ON DELETE CASCADE,
    digest TEXT NOT NULL, extractor INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS ontology_links (
    id TEXT PRIMARY KEY, kb_id TEXT NOT NULL REFERENCES knowledge_bases(id) ON DELETE CASCADE,
    chunk_id TEXT REFERENCES ontology_passages(chunk_id) ON DELETE CASCADE,
    subject TEXT NOT NULL, subject_key TEXT NOT NULL, predicate TEXT NOT NULL,
    target TEXT NOT NULL, target_key TEXT NOT NULL, details TEXT NOT NULL,
    origin TEXT NOT NULL CHECK(origin IN ('manual','document','retention')),
    CHECK((origin='manual') = (chunk_id IS NULL))
);
CREATE INDEX IF NOT EXISTS ontology_subject ON ontology_links(kb_id,subject_key);
CREATE INDEX IF NOT EXISTS ontology_target ON ontology_links(kb_id,target_key);
CREATE INDEX IF NOT EXISTS ontology_chunk ON ontology_links(chunk_id);"""


def require_ontology_schema(connection):
    for table, required in (("ontology_models", {"kb_id", "revision", "definition"}),
                            ("ontology_processes", {"document_id", "kb_id", "version", "stamp", "definition"}),
                            ("ontology_versions", {"kb_id", "revision", "definition", "origins", "actor",
                                                   "created_at", "restored_from"}),
                            ("ontology_rechecks", {"kb_id", "fingerprint", "checked_at", "report"}),
                            ("ontology_evaluations", {"id", "kb_id", "suite_hash", "revision", "created_at",
                                                      "summary", "report"}),
                            ("ontology_drafts", {"id", "kb_id", "document_id", "version", "actor_id",
                                                 "token_version", "state", "result", "updated_at"}),
                            ("ontology_passages", {"chunk_id", "digest", "extractor"}),
                            ("ontology_links", {"id", "kb_id", "chunk_id", "subject", "subject_key", "predicate",
                                                "target", "target_key", "details", "origin"})):
        if required - {row[1] for row in connection.execute(f"PRAGMA table_info({table})")}:
            raise ValueError("ontology_migration_required: run backend/migrate_gap_workflow.py")
    fields = {row[1] for row in connection.execute("PRAGMA table_info(ontology_tasks)")}
    if {"id", "kb_id", "document_id", "version", "department", "state", "revision", "snapshot", "history", "updated_at"} - fields:
        raise ValueError("workbench_migration_required: run backend/migrate_gap_workflow.py with a migration account")


def require_workbench_schema(connection):
    forecast_fields = {row[1] for row in connection.execute("PRAGMA table_info(policy_forecasts)")}
    if {"id", "kb_id", "binding", "forecast", "created_at"} - forecast_fields:
        raise ValueError("workbench_migration_required: run backend/migrate_gap_workflow.py with a migration account")
    task_fields = {row[1] for row in connection.execute("PRAGMA table_info(publication_tasks)")}
    if {"id", "document_id", "version", "gap_id", "question_id", "department", "reason", "created_at", "reviewed_by", "reviewed_at"} - task_fields:
        raise ValueError("workbench_migration_required: run backend/migrate_gap_workflow.py with a migration account")
    for table, fields in WORKBENCH_COLUMNS.items():
        columns = {row[1] for row in connection.execute(f"PRAGMA table_info({table})")}
        if fields.keys() - columns:
            raise ValueError("workbench_migration_required: run backend/migrate_gap_workflow.py with a migration account")


def require_document_digest_schema(connection):
    columns = {row[1] for row in connection.execute("PRAGMA table_info(documents)")}
    if "content_digest" not in columns:
        raise ValueError("document_digest_migration_required: run backend/migrate_document_digest.py with a migration account")


def _init_workbench(connection):
    connection.execute(FORECAST_SCHEMA)
    for ddl in ONTOLOGY_SCHEMA.strip(";").split(";"):
        connection.execute(ddl)
    connection.execute(ONTOLOGY_TASK_SCHEMA)
    connection.execute("CREATE INDEX IF NOT EXISTS ontology_queue ON ontology_tasks(kb_id,department,updated_at)")
    connection.execute(PUBLICATION_TASK_SCHEMA)
    connection.execute("CREATE INDEX IF NOT EXISTS publication_tasks_open ON publication_tasks(department,reviewed_at)")
    for table, fields in WORKBENCH_COLUMNS.items():
        columns = {row[1] for row in connection.execute(f"PRAGMA table_info({table})")}
        # Standalone upgrades of early gap-only databases precede the feedback tables.
        # Full application startup creates evaluation_samples before this migration.
        if table == "evaluation_samples" and not columns:
            continue
        for field, (sqlite_type, _) in fields.items():
            if field not in columns:
                connection.execute(f"ALTER TABLE {table} ADD COLUMN {field} {sqlite_type}")


REVIEW_WORKFLOW_COLUMNS = {
    "retest_version": ("INTEGER", "BIGINT"),
    "department_key": ("TEXT", "VARCHAR(64)"),
    "answer_message_id": ("INTEGER", "BIGINT"),
    "department": ("TEXT", "VARCHAR(128)"),
    "assignee_id": ("INTEGER", "BIGINT"),
    "handler_id": ("INTEGER", "BIGINT"),
    "accepted_at": ("TEXT", "VARCHAR(128)"),
    "result": ("TEXT", "LONGTEXT"),
    "resolved_at": ("TEXT", "VARCHAR(128)"),
    "closed_at": ("TEXT", "VARCHAR(128)"),
    "return_note": ("TEXT", "LONGTEXT"),
    "revision": ("INTEGER NOT NULL DEFAULT 0", "BIGINT NOT NULL DEFAULT 0"),
}


def require_review_workflow_schema(connection):
    columns = {row[1] for row in connection.execute("PRAGMA table_info(review_tickets)")}
    if REVIEW_WORKFLOW_COLUMNS.keys() - columns or not list(connection.execute("PRAGMA table_info(review_ticket_answers)")):
        raise ValueError("review_workflow_migration_required: run backend/migrate_review_workflow.py with a migration account")


def _init_review_workflow(connection):
    columns = {row["name"]: row for row in connection.execute("PRAGMA table_info(review_tickets)")}
    if columns["event_id"]["notnull"]:
        # Rebuild the legacy table in the init transaction. A manual handoff
        # can exist independently of a confidence event.
        connection.execute("""
            CREATE TABLE review_tickets_upgrade (
                id TEXT PRIMARY KEY,
                event_id TEXT UNIQUE REFERENCES confidence_events(id),
                conversation_id TEXT NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
                owner_id INTEGER NOT NULL REFERENCES users(id),
                question TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'pending' CHECK(status IN ('pending','in_progress','resolved')),
                created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
                updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
            )
        """)
        connection.execute("""
            INSERT INTO review_tickets_upgrade (id,event_id,conversation_id,owner_id,question,status,created_at,updated_at)
            SELECT id,event_id,conversation_id,owner_id,question,status,created_at,updated_at FROM review_tickets
        """)
        connection.execute("DROP TABLE review_tickets")
        connection.execute("ALTER TABLE review_tickets_upgrade RENAME TO review_tickets")
        columns = {}
    for field, (sqlite_type, _) in REVIEW_WORKFLOW_COLUMNS.items():
        if field not in columns:
            connection.execute(f"ALTER TABLE review_tickets ADD COLUMN {field} {sqlite_type}")
    connection.execute("CREATE INDEX IF NOT EXISTS review_tickets_conversation ON review_tickets(conversation_id)")
    connection.execute("CREATE INDEX IF NOT EXISTS review_tickets_status ON review_tickets(status,created_at)")
    connection.execute("CREATE UNIQUE INDEX IF NOT EXISTS review_tickets_answer ON review_tickets(conversation_id,answer_message_id)")
    connection.execute("CREATE INDEX IF NOT EXISTS review_tickets_department ON review_tickets(department,status,created_at)")
    connection.execute("""CREATE TABLE IF NOT EXISTS review_ticket_answers (
        answer_id INTEGER PRIMARY KEY REFERENCES messages(id) ON DELETE CASCADE,
        ticket_id TEXT NOT NULL REFERENCES review_tickets(id) ON DELETE CASCADE
    )""")
    connection.execute("CREATE INDEX IF NOT EXISTS review_tickets_repeat ON review_tickets(owner_id,department_key)")


def _init_audit_fields(connection):
    """Additive only, same init transaction; CHECK/ALTER failure rolls ALL back.

    SQLite validates added CHECK against historical rows. DDL DEFAULT legacy
    classifies old rows without UPDATE, and never falsely declares them HTTP.
    reason_code deliberately has NO DB CHECK; CLI owns its evolving whitelist.
    """
    fields = {"source": "TEXT NOT NULL DEFAULT 'legacy' CHECK(source IN ('legacy','http','cli'))",
              "reason_code": "TEXT"}
    columns = {row[1] for row in connection.execute("PRAGMA table_info(audit_events)")}
    for field, definition in fields.items():
        if field not in columns:
            connection.execute(f"ALTER TABLE audit_events ADD COLUMN {field} {definition}")
    connection.execute("""CREATE INDEX IF NOT EXISTS audit_protocol_attempts ON audit_events(target,id DESC)
        WHERE source IN ('cli','http') AND action IN ('enable_rejected','enable_succeeded')""")


def _init_freshness(connection):
    """Schema migration inside init's preflighted BEGIN IMMEDIATE; never commits."""
    additions = {
        "knowledge_bases": {
            "tenant_id": "TEXT NOT NULL DEFAULT 'local'",
            "change_seq": "INTEGER NOT NULL DEFAULT 0 CHECK(change_seq >= 0)",
        },
        "documents": {
            "change_revision": "INTEGER NOT NULL DEFAULT 0 CHECK(change_revision >= 0)",
        },
        "semantic_cache_entries": {
            "tenant_id": "TEXT NOT NULL DEFAULT 'local'",
            # Legacy namespaces are hashes: never guess kb_id or purge all tenant caches.
            # New entries will be evicted by (tenant_id, kb_id); legacy NULL entries
            # expire through namespace revision changes / TTL (see freshness.py).
            "kb_id": "TEXT",
        },
    }
    for table, definitions in additions.items():
        columns = {row["name"] for row in connection.execute(f"PRAGMA table_info({table})")}
        for column, definition in definitions.items():
            if column not in columns:
                connection.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")

    # Execute each DDL statement separately: executescript would commit the active
    # transaction and break atomic rollback of the incremental migration.
    statements = (
        """CREATE INDEX IF NOT EXISTS semantic_cache_kb
           ON semantic_cache_entries(tenant_id, kb_id)""",
        """CREATE TABLE IF NOT EXISTS knowledge_changes (
            id TEXT PRIMARY KEY,
            tenant_id TEXT NOT NULL DEFAULT 'local',
            kb_id TEXT NOT NULL,
            document_id TEXT NOT NULL,
            change_type TEXT NOT NULL CHECK(change_type IN
                ('document_added','content_updated','document_deleted','classification_changed','reindexed')),
            prev_version_hash TEXT NOT NULL CHECK(length(trim(prev_version_hash)) > 0),
            new_version_hash TEXT NOT NULL CHECK(length(trim(new_version_hash)) > 0),
            prev_version INTEGER CHECK(prev_version >= 1),
            new_version INTEGER CHECK(new_version >= 1),
            change_seq INTEGER NOT NULL CHECK(change_seq >= 1),
            status TEXT NOT NULL DEFAULT 'recorded_only' CHECK(status IN
                ('recorded_only','pending_analysis','analyzing','completed','failed')),
            attempts INTEGER NOT NULL DEFAULT 0 CHECK(attempts >= 0),
            error_code TEXT,
            created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
            updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
            UNIQUE(document_id, change_type, prev_version_hash, new_version_hash),
            UNIQUE(id, tenant_id, kb_id)
        )""",
        """CREATE INDEX IF NOT EXISTS knowledge_changes_queue
           ON knowledge_changes(status, created_at)""",
        """CREATE INDEX IF NOT EXISTS knowledge_changes_kb
           ON knowledge_changes(tenant_id, kb_id, change_seq)""",
        # No FK to documents/document_chunks: deleting a source or retaining only
        # three historical files MUST NOT delete dependency identity or locators.
        _answer_dependencies_ddl("answer_dependencies"),
        """CREATE INDEX IF NOT EXISTS answer_dependencies_source
           ON answer_dependencies(tenant_id, document_id, version)""",
        """CREATE TABLE IF NOT EXISTS answer_freshness (
            answer_message_id INTEGER PRIMARY KEY REFERENCES messages(id) ON DELETE CASCADE,
            tenant_id TEXT NOT NULL DEFAULT 'local',
            status TEXT NOT NULL DEFAULT 'unknown'
                CHECK(status IN ('fresh','pending_review','invalid','unknown')),
            reason_codes TEXT NOT NULL DEFAULT '[]',
            checked_change_seq INTEGER CHECK(checked_change_seq >= 0),
            change_id TEXT REFERENCES knowledge_changes(id),
            checked_at TEXT,
            updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
        )""",
        """CREATE INDEX IF NOT EXISTS answer_freshness_status
           ON answer_freshness(tenant_id, status, updated_at)""",
        # Aggregation key = (event_id, tenant_id, kb_id). One administrator task
        # per event/KB, with all direct dependencies paginated in the items table.
        # Task count caps must never truncate the answer items.
        """CREATE TABLE IF NOT EXISTS freshness_review_tasks (
            id TEXT PRIMARY KEY,
            event_id TEXT NOT NULL,
            tenant_id TEXT NOT NULL DEFAULT 'local',
            kb_id TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'pending'
                CHECK(status IN ('pending','in_progress','resolved')),
            resolution TEXT CHECK(resolution IN ('confirmed','superseded','invalid')),
            reviewed_change_seq INTEGER CHECK(reviewed_change_seq >= 0),
            reviewed_by INTEGER REFERENCES users(id),
            reviewed_at TEXT,
            created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
            updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
            UNIQUE(event_id, tenant_id, kb_id),
            UNIQUE(id, event_id, tenant_id, kb_id),
            FOREIGN KEY(event_id, tenant_id, kb_id) REFERENCES knowledge_changes(id, tenant_id, kb_id)
        )""",
        """CREATE INDEX IF NOT EXISTS freshness_review_tasks_queue
           ON freshness_review_tasks(status, created_at)""",
        """CREATE TABLE IF NOT EXISTS freshness_review_task_items (
            event_id TEXT NOT NULL,
            tenant_id TEXT NOT NULL DEFAULT 'local',
            kb_id TEXT NOT NULL,
            task_id TEXT NOT NULL,
            answer_message_id INTEGER NOT NULL REFERENCES messages(id) ON DELETE CASCADE,
            owner_id INTEGER NOT NULL REFERENCES users(id),
            impact_type TEXT NOT NULL CHECK(impact_type IN ('direct','potential')),
            PRIMARY KEY(event_id, tenant_id, answer_message_id),
            FOREIGN KEY(task_id, event_id, tenant_id, kb_id)
                REFERENCES freshness_review_tasks(id, event_id, tenant_id, kb_id) ON DELETE CASCADE
        )""",
        """CREATE INDEX IF NOT EXISTS freshness_review_task_items_task
           ON freshness_review_task_items(task_id, answer_message_id)""",
        # Historical original files live outside SQLite. storage_path is relative
        # to db.DATA, generated by the archive module (never a public download URL).
        # Retention defaults to THREE OLD versions, in addition to the current one.
        # A historical classification snapshot never grants current read access.
        """CREATE TABLE IF NOT EXISTS document_versions (
            id INTEGER PRIMARY KEY,
            tenant_id TEXT NOT NULL DEFAULT 'local',
            kb_id TEXT NOT NULL,
            document_id TEXT NOT NULL,
            version INTEGER NOT NULL CHECK(version >= 1),
            filename TEXT NOT NULL,
            classification TEXT NOT NULL CHECK(classification IN ('shared','restricted')),
            content_digest TEXT NOT NULL,
            content_size INTEGER NOT NULL CHECK(content_size >= 0),
            storage_path TEXT,
            storage_status TEXT NOT NULL DEFAULT 'retained'
                CHECK(storage_status IN ('retained','archived','purged')),
            created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
            CHECK(storage_status='purged' OR length(trim(coalesce(storage_path,''))) > 0),
            UNIQUE(tenant_id, document_id, version)
        )""",
        """CREATE TABLE IF NOT EXISTS document_version_chunks (
            version_id INTEGER NOT NULL REFERENCES document_versions(id) ON DELETE CASCADE,
            chunk_id TEXT NOT NULL,
            locator TEXT NOT NULL,
            excerpt TEXT NOT NULL,
            digest TEXT NOT NULL,
            PRIMARY KEY(version_id, chunk_id)
        )""",
        """CREATE TABLE IF NOT EXISTS freshness_migration_progress (
            job_name TEXT NOT NULL,
            rule_version TEXT NOT NULL,
            upper_message_id INTEGER NOT NULL CHECK(upper_message_id >= 0),
            last_message_id INTEGER NOT NULL DEFAULT 0
                CHECK(last_message_id >= 0 AND last_message_id <= upper_message_id),
            status TEXT NOT NULL DEFAULT 'pending'
                CHECK(status IN ('pending','running','paused','completed','failed')),
            scanned_count INTEGER NOT NULL DEFAULT 0 CHECK(scanned_count >= 0),
            written_count INTEGER NOT NULL DEFAULT 0 CHECK(written_count >= 0),
            error_code TEXT,
            updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
            PRIMARY KEY(job_name, rule_version)
        )""",
    )
    for statement in statements:
        connection.execute(statement)
    _migrate_answer_dependencies(connection)
    _init_cache_observation(connection)


def _init_cache_observation(connection):
    """Mode/kind schema only; dependency-table migration stays sealed."""
    connection.execute(_cache_observation_ddl("cache_fallback_daily_counts"))
    _migrate_cache_observation_mode(connection)
    connection.execute("""CREATE INDEX IF NOT EXISTS cache_fallback_daily_expiry
        ON cache_fallback_daily_counts(bucket_date)""")
    connection.execute("""CREATE INDEX IF NOT EXISTS cache_fallback_daily_kb_date
        ON cache_fallback_daily_counts(tenant_id,kb_id,bucket_date,mode)""")


def _cache_observation_ddl(table):
    if table not in {"cache_fallback_daily_counts", "cache_fallback_daily_counts_v2"}:
        raise ValueError("invalid_observation_table")
    return f"""CREATE TABLE IF NOT EXISTS "{table}" (
            tenant_id TEXT NOT NULL DEFAULT 'local',
            bucket_date TEXT NOT NULL,
            kb_id TEXT NOT NULL,
            mode TEXT NOT NULL DEFAULT 'pre_b_gate' CHECK(mode IN ('pre_b_gate','observe','enforce')),
            metric_type TEXT NOT NULL CHECK(metric_type IN ('lookup_attempt','candidate_hit','fallback')),
            decision_kind TEXT NOT NULL DEFAULT 'unknown' CHECK(decision_kind IN ('unknown','soft','hard')),
            reason_code TEXT NOT NULL,
            attempt_count INTEGER NOT NULL DEFAULT 0
                CHECK(typeof(attempt_count)='integer' AND attempt_count>=0),
            updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
            CHECK (
                (metric_type IN ('lookup_attempt','candidate_hit') AND reason_code='none' AND decision_kind='unknown')
                OR
                (metric_type='fallback' AND reason_code IN (
                    'missing_dependency_snapshot','knowledge_changed_since_snapshot',
                    'change_seq_unavailable','change_seq_regressed','source_not_fresh'
                ))
            ),
            PRIMARY KEY(tenant_id,bucket_date,kb_id,mode,metric_type,decision_kind,reason_code)
        ) WITHOUT ROWID
    """


def _migrate_cache_observation_mode(connection):
    """Preflighted under init's write lock; preserve every row/count/timestamp.

    No summation/deduplication, no executescript and no implicit commit. NULL or
    absent historical mode becomes pre_b_gate, never observe/enforce. Missing/NULL
    decision_kind becomes unknown, INCLUDING observe/enforce. On failure
    the table swap AND all field additions roll back. Recreate explicit objects.
    """
    info = connection.execute("PRAGMA table_info(cache_fallback_daily_counts)").fetchall()
    key = [row[1] for row in sorted(info, key=lambda row: row[5]) if row[5]]
    target = ["tenant_id", "bucket_date", "kb_id", "mode", "metric_type", "decision_kind", "reason_code"]
    mode_column = next((row for row in info if row[1] == "mode"), None)
    kind_column = next((row for row in info if row[1] == "decision_kind"), None)
    schema = connection.execute("SELECT sql FROM sqlite_master WHERE name='cache_fallback_daily_counts'").fetchone()[0]
    canonical = _cache_observation_ddl("cache_fallback_daily_counts").replace("CREATE TABLE IF NOT EXISTS", "CREATE TABLE", 1)
    if (key == target and mode_column[3] and mode_column[4] == "'pre_b_gate'"
            and kind_column[3] and kind_column[4] == "'unknown'" and schema == canonical):
        return
    if connection.execute("SELECT 1 FROM sqlite_master WHERE name='cache_fallback_daily_counts_v2'").fetchone():
        raise RuntimeError("observation_migration_staging_exists")
    objects = [row[0] for row in connection.execute("""
        SELECT sql FROM sqlite_master WHERE tbl_name='cache_fallback_daily_counts'
        AND type IN ('index','trigger') AND sql IS NOT NULL
        AND name NOT IN ('cache_fallback_daily_expiry','cache_fallback_daily_kb_date') ORDER BY type,name
    """)]
    expression = "coalesce(mode,'pre_b_gate')" if any(row[1] == "mode" for row in info) else "'pre_b_gate'"
    kind_expression = "coalesce(decision_kind,'unknown')" if kind_column else "'unknown'"
    connection.execute(_cache_observation_ddl("cache_fallback_daily_counts_v2"))
    connection.execute(f"""
        INSERT INTO cache_fallback_daily_counts_v2
            (tenant_id,bucket_date,kb_id,mode,metric_type,decision_kind,reason_code,attempt_count,updated_at)
        SELECT tenant_id,bucket_date,kb_id,{expression},metric_type,{kind_expression},reason_code,attempt_count,updated_at
        FROM cache_fallback_daily_counts
    """)
    connection.execute("DROP TABLE cache_fallback_daily_counts")
    connection.execute("ALTER TABLE cache_fallback_daily_counts_v2 RENAME TO cache_fallback_daily_counts")
    for statement in objects:
        connection.execute(statement)


def _init_cache_gate_fields(connection):
    """Defaults only; never bless old answers, activate a protocol or reset seq.

    Protocol fields may be written only by the future managed CLI transaction;
    startup never declares ready. Direct SQL is outside protocol guarantees.
    NULL epoch means never activated; real epochs start at 1, never 0. ready=0
    with retained version/epoch is legal after disable. Unknown future sources
    already present in a forward schema are preserved for fail-closed reading.
    """
    def positive(field):
        return f"INTEGER CHECK({field} IS NULL OR (typeof({field})='integer' AND {field}>=1))"
    definitions = {
        "answer_freshness": {
            "seq_source": "TEXT NOT NULL DEFAULT 'legacy_unverified' CHECK(seq_source IN ('legacy_unverified','generated_verified','backfilled'))",
            "seq_protocol_version": positive("seq_protocol_version"),
            "seq_epoch": positive("seq_epoch"),
        },
        "knowledge_bases": {
            "protocol_version": positive("protocol_version"),
            "epoch": positive("epoch"),
            "ready": "INTEGER NOT NULL DEFAULT 0 CHECK(typeof(ready)='integer' AND ready IN (0,1))",
        },
    }
    for table, fields in definitions.items():
        columns = {row[1] for row in connection.execute(f"PRAGMA table_info({table})")}
        for field, definition in fields.items():
            if field not in columns:
                connection.execute(f"ALTER TABLE {table} ADD COLUMN {field} {definition}")


def _answer_dependencies_ddl(table):
    # Names are internal constants, never user-provided SQL identifiers.
    if table not in {"answer_dependencies", "answer_dependencies_v2"}:
        raise ValueError("invalid_dependency_table")
    return f"""CREATE TABLE IF NOT EXISTS {table} (
        id INTEGER PRIMARY KEY,
        tenant_id TEXT NOT NULL DEFAULT 'local',
        answer_message_id INTEGER NOT NULL REFERENCES messages(id) ON DELETE CASCADE,
        document_id TEXT NOT NULL,
        chunk_id TEXT NOT NULL,
        version INTEGER NOT NULL CHECK(version >= 1),
        chunk_digest TEXT NOT NULL,
        locator TEXT NOT NULL,
        dependency_type TEXT NOT NULL DEFAULT 'citation'
            CHECK(dependency_type IN ('citation','retrieval','generated','cache_reuse','history_backfill')),
        created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
        UNIQUE(tenant_id, answer_message_id, document_id, chunk_id, version)
    )"""


def _migrate_answer_dependencies(connection):
    """Preserve every row/ID; no DELETE, DISTINCT, REPLACE or conflict suppression.

    Called only after init's read-only preflight under its BEGIN IMMEDIATE lock.
    SQLite requires rebuilding the table to change its CHECK and UNIQUE clauses.
    Any copy/DDL/index/trigger failure rolls back the entire init transaction.
    """
    schema = connection.execute("""
        SELECT sql FROM sqlite_master WHERE type='table' AND name='answer_dependencies'
    """).fetchone()[0]
    new_key = ["tenant_id", "answer_message_id", "document_id", "chunk_id", "version"]
    unique_keys = []
    for index in connection.execute("PRAGMA index_list(answer_dependencies)").fetchall():
        if index["unique"]:
            columns = connection.execute(
                "SELECT name FROM pragma_index_info(?) ORDER BY seqno", (index["name"],)
            ).fetchall()
            unique_keys.append([row["name"] for row in columns])
    if new_key in unique_keys and all(f"'{kind}'" in schema for kind in ("generated", "cache_reuse", "history_backfill")):
        return
    # Preserve explicit indexes/triggers along with data; table-owned autoindexes
    # have NULL SQL and are intentionally replaced by the new UNIQUE definition.
    objects = [row[0] for row in connection.execute("""
        SELECT sql FROM sqlite_master WHERE tbl_name='answer_dependencies'
        AND type IN ('index','trigger') AND sql IS NOT NULL ORDER BY type,name
    """)]
    if connection.execute("SELECT 1 FROM sqlite_master WHERE name='answer_dependencies_v2'").fetchone():
        raise RuntimeError("dependency_migration_staging_exists")
    connection.execute(_answer_dependencies_ddl("answer_dependencies_v2"))
    connection.execute("""
        INSERT INTO answer_dependencies_v2(id,tenant_id,answer_message_id,document_id,chunk_id,version,
                                          chunk_digest,locator,dependency_type,created_at)
        SELECT id,tenant_id,answer_message_id,document_id,chunk_id,version,
               chunk_digest,locator,dependency_type,created_at FROM answer_dependencies
    """)
    connection.execute("DROP TABLE answer_dependencies")
    connection.execute("ALTER TABLE answer_dependencies_v2 RENAME TO answer_dependencies")
    for statement in objects:
        connection.execute(statement)


def audit(connection, actor, action, target, *, source="http", reason_code=None):
    # Four-position-argument callers and None return remain compatible. The 16
    # supplied callsites are HTTP routes; FUTURE non-HTTP callers must set source.
    if source not in {"legacy", "http", "cli"}:
        raise ValueError("invalid_audit_source")
    connection.execute(
        "INSERT INTO audit_events(actor,action,target,source,reason_code) VALUES(?,?,?,?,?)",
        (actor, action, target, source, reason_code),
    )


def rows(cursor):
    return [dict(row) for row in cursor]
