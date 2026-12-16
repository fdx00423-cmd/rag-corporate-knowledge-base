"""Check the same department workflow on a fresh SQLite or disposable local MySQL instance."""
import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import os
from pathlib import Path
import secrets
import sys
from tempfile import TemporaryDirectory
import time

from check_ontology_cycle import isolated_mysql
from ci import ROOT, unit_environment


def exercise():
    from fastapi.testclient import TestClient
    import db
    import main
    import migrate_organization
    import organization
    import test_organization

    if db.mysql_enabled():
        import mysql_storage
        import org_schema
        # Recreate the old request table with just the original index. The
        # other five tables are absent in this disposable instance.
        with mysql_storage.raw_connection() as raw, raw.cursor() as cursor:
            old = next(ddl for ddl in org_schema.SCHEMA.split(";") if "CREATE TABLE org_requests" in ddl)
            cursor.execute(old)
            cursor.execute("CREATE INDEX org_pending ON org_requests(stage,due)")
            for _ in range(2):
                migrate_organization.migrate(cursor)
            cursor.execute("SHOW INDEX FROM org_requests")
            missing = set(org_schema.REQUEST_INDEXES) - {row[2] for row in cursor.fetchall()}
            if missing:
                raise RuntimeError(f"缺少待办索引 {missing}")
            print("已有审批表补索引、其余组织表新建，重复迁移通过")
    db.init()
    db.init()
    with db.connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("""INSERT INTO users(id,username,password_hash,role,department,department_admin) VALUES
            (1,'admin','unused','admin',NULL,0),(2,'ops','unused','user','运维部',0),
            (3,'ops_admin','unused','user','运维部',1),(4,'ops_head','unused','user','运维部',2),
            (5,'fin_head','unused','user','财务部',2),(6,'fin_admin','unused','user','财务部',1),
            (7,'ops_backup','unused','user','运维部',1),(8,'free','unused','user',NULL,0)""")
        conn.execute("""INSERT INTO knowledge_bases(id,name,description,visibility,department)
                     VALUES('dept','运维规程','','department','运维部')""")
    case = test_organization.OrganizationTests()
    with closing(TestClient(main.app)) as client:
        case.client = client
        case.test_business_two_departments_execution_verification()
        case.test_reassigned_executor_cannot_verify_as_delegate()
        case.test_legacy_evaluation_history_stays_private()
        key = case.upload()
        def decide(_):
            return client.patch("/api/organization/requests/"+key, headers=case.auth(4),
                                json=dict(revision=1,action="approve",note="通过")).status_code
        with ThreadPoolExecutor(max_workers=6) as pool:
            codes = sorted(pool.map(decide,range(6)))
        case.assertEqual(codes,[200,409,409,409,409,409])
        case.req(4,"grants","POST",dict(uid=3,duty="dispatch",hours=2),201)
        case.assertTrue(case.req(3)["grants"])
        case.submit()
        organization.scan(time.time()+86401)
        with db.connect() as conn:
            case.assertEqual(conn.execute("SELECT COUNT(*) FROM documents").fetchone()[0],1)
        case.assertEqual(case.req(4)["items"][0]["escalated"],1)
        case.test_single_operator_automatic_routing_still_requires_independent_decisions()
        print("唯一管理员自动分派、独立审批和验收通过")
        print("部门会签、独立验收、临时授权、超时升级和并发发布通过", codes)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mysqld",type=Path)
    args=parser.parse_args()
    sys.path[:0]=[str(ROOT/"backend"),str(ROOT/"backend/tests")]
    with TemporaryDirectory(prefix="kb-org-") as temp:
        env=unit_environment(temp)
        os.environ.clear()
        os.environ.update(env,JWT_SECRET=secrets.token_hex(32),KB_SQL_BACKEND="sqlite")
        if args.mysqld:
            import org_schema
            with isolated_mysql(args.mysqld, Path(temp), omit=org_schema.TABLES) as version:
                print("MySQL",version)
                exercise()
        else:
            exercise()


if __name__ == "__main__":
    main()
