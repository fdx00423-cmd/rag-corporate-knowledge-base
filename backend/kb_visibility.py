"""Knowledge-base visibility schema shared by bootstrap and incremental upgrades."""

VISIBILITY_CHECK = "visibility IN ('public','department','admin')"
DEPARTMENT_CHECK = """((visibility='department' AND department IS NOT NULL
    AND length(trim(department)) BETWEEN 1 AND 80 AND department=trim(department))
    OR (visibility IN ('public','admin') AND department IS NULL))"""


def init_sqlite(connection):
    columns = {row[1] for row in connection.execute('PRAGMA table_info(knowledge_bases)')}
    if 'visibility' not in columns:
        connection.execute(f"ALTER TABLE knowledge_bases ADD COLUMN visibility TEXT NOT NULL DEFAULT 'admin' CHECK ({VISIBILITY_CHECK})")
        # Existing libraries retain their previous accessibility. New rows default private.
        connection.execute("UPDATE knowledge_bases SET visibility='public'")
    if 'department' not in columns:
        connection.execute(f'ALTER TABLE knowledge_bases ADD COLUMN department TEXT CHECK ({DEPARTMENT_CHECK})')
    schema = connection.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='knowledge_bases'").fetchone()[0]
    normalized = ''.join(schema.lower().split())
    for condition in (VISIBILITY_CHECK, DEPARTMENT_CHECK):
        if ''.join(condition.lower().split()) not in normalized:
            raise ValueError('kb_visibility_constraint_migration_required')
    connection.execute('CREATE INDEX IF NOT EXISTS knowledge_bases_visibility ON knowledge_bases(visibility,department,deleting)')


def require_schema(connection):
    columns = {row[1] for row in connection.execute('PRAGMA table_info(knowledge_bases)')}
    if not {'visibility', 'department'} <= columns:
        raise ValueError('kb_visibility_migration_required: run backend/migrate_kb_visibility_mysql.py')
    checks = {row[0] for row in connection.execute("""SELECT CONSTRAINT_NAME
        FROM information_schema.TABLE_CONSTRAINTS WHERE TABLE_SCHEMA=DATABASE()
        AND TABLE_NAME='knowledge_bases' AND CONSTRAINT_TYPE='CHECK' AND ENFORCED='YES'""")}
    if not {'kb_visibility_enum', 'kb_visibility_department'} <= checks:
        raise ValueError('kb_visibility_checks_required: run backend/migrate_kb_visibility_mysql.py')
