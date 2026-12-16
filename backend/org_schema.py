"""Shared additive schema. A department name remains the legacy SQL visibility key."""
TABLES = ("org_departments", "org_grants", "org_requests", "org_devices", "org_alerts", "org_evaluations")
REQUEST_INDEXES = {
    "org_pending": "stage,due",
    "org_department_due": "department,due",
    "org_peer_due": "peer,stage,due",
    "org_platform_due": "escalated,due",
    "org_due": "due",
}
SCHEMA = """
CREATE TABLE org_departments (
    id VARCHAR(32) PRIMARY KEY, name VARCHAR(128) NOT NULL UNIQUE, parent_id VARCHAR(32),
    hours INTEGER NOT NULL DEFAULT 24
);
CREATE TABLE org_grants (
    id VARCHAR(32) PRIMARY KEY, department VARCHAR(128) NOT NULL, issuer BIGINT NOT NULL,
    delegate_id BIGINT NOT NULL, duty VARCHAR(24) NOT NULL, expires DOUBLE NOT NULL,
    UNIQUE(department,delegate_id,duty)
);
CREATE TABLE org_requests (
    id VARCHAR(32) PRIMARY KEY, kind VARCHAR(24) NOT NULL, department VARCHAR(128) NOT NULL,
    author BIGINT NOT NULL, title VARCHAR(180) NOT NULL, details LONGTEXT NOT NULL,
    peer VARCHAR(128), handoff VARCHAR(500), executor BIGINT, kb_id VARCHAR(128),
    proposal LONGTEXT, attachment LONGBLOB, stage VARCHAR(24) NOT NULL,
    revision BIGINT NOT NULL, history LONGTEXT NOT NULL, updated_at DOUBLE NOT NULL,
    due DOUBLE, escalated INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE org_evaluations (
    evaluation_id VARCHAR(32) PRIMARY KEY, department VARCHAR(128) NOT NULL,
    FOREIGN KEY(evaluation_id) REFERENCES ontology_evaluations(id) ON DELETE CASCADE
);
CREATE TABLE org_devices (
    device_id VARCHAR(128) PRIMARY KEY, department VARCHAR(128) NOT NULL, backup_id BIGINT
);
CREATE TABLE org_alerts (
    kind VARCHAR(24) NOT NULL, item_id VARCHAR(128) NOT NULL, revision BIGINT NOT NULL,
    department VARCHAR(128) NOT NULL, tier INTEGER NOT NULL, created_at DOUBLE NOT NULL,
    PRIMARY KEY(kind,item_id,revision,tier)
);
"""


def initialize(conn, *, mysql=False):
    if mysql:
        for table in TABLES:
            if not list(conn.execute(f"PRAGMA table_info({table})")):
                raise ValueError("organization_migration_required: run backend/migrate_organization.py")
    else:
        for ddl in SCHEMA.split(";"):
            if ddl.strip():
                conn.execute(ddl.replace("CREATE TABLE ", "CREATE TABLE IF NOT EXISTS "))
        for name, fields in REQUEST_INDEXES.items():
            conn.execute(f"CREATE INDEX IF NOT EXISTS {name} ON org_requests({fields})")
    import access
    from uuid import uuid4
    for name in access.departments(conn):
        conn.execute("INSERT INTO org_departments(id,name) VALUES(?,?) ON CONFLICT(name) DO NOTHING",
                     (uuid4().hex, name))
