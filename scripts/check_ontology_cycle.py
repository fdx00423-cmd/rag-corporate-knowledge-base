"""Exercise the purchase lifecycle on a private throwaway SQLite or local MySQL instance."""
import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
import json
import os
from pathlib import Path
import secrets
import socket
import subprocess
import sys
from tempfile import TemporaryDirectory
from time import monotonic, sleep

from ci import ROOT, unit_environment


@contextmanager
def isolated_mysql(exe, directory, *, omit=()):
    import pymysql
    exe = Path(exe).resolve(strict=True)
    data = directory / "mysql"
    opts = [str(exe), "--no-defaults", "--basedir=" + str(exe.parents[1]), "--datadir=" + str(data),
            "--secure-file-priv=NULL", "--skip-log-bin", "--console"]
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    subprocess.run([*opts, "--initialize-insecure"], check=True, creationflags=flags, timeout=120)
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    password = secrets.token_hex(32)
    init = directory / "init.sql"
    init.write_text(f"ALTER USER 'root'@'localhost' IDENTIFIED BY '{password}';\n", encoding="ascii")
    cfg = dict(host="127.0.0.1", port=port, user="root", password=password)
    args = [*opts, "--mysqlx=OFF", "--port="+str(port), "--bind-address=127.0.0.1", "--init-file="+str(init)]
    with subprocess.Popen(args, creationflags=flags) as proc:
        connection = None
        verified = False
        try:
            until = monotonic()+45
            while monotonic() < until and proc.poll() is None:
                try:
                    connection = pymysql.connect(**cfg, charset="utf8mb4", autocommit=True, connect_timeout=1)
                    break
                except pymysql.OperationalError:
                    sleep(.25)
            if not connection:
                raise RuntimeError("isolated mysql did not start")
            with connection.cursor() as cursor:
                cursor.execute("SELECT @@datadir,VERSION()")
                actual, version = cursor.fetchone()
                if Path(actual).resolve() != data.resolve():
                    raise RuntimeError("unexpected database directory")
                verified = True
                cursor.execute("CREATE DATABASE kb_trial CHARACTER SET utf8mb4 COLLATE utf8mb4_0900_bin")
                cursor.execute("USE kb_trial")
                schema = (ROOT/"backend/mysql_schema.sql").read_text(encoding="utf-8")
                for ddl in schema.split(";"):
                    if ddl.strip() and not any(f"CREATE TABLE `{t}`" in ddl
                                               for t in ("ontology_versions", "ontology_rechecks", *omit)):
                        cursor.execute(ddl)
                cursor.execute("INSERT INTO rag_write_guard(id) VALUES(1)")
            config = directory / "isolated.json"
            config.write_text(json.dumps(dict(**cfg, database="kb_trial")), encoding="utf-8")
            os.environ.update(KB_SQL_BACKEND="mysql", KB_MYSQL_CONFIG=str(config))
            import migrate_gap_workflow
            migrate_gap_workflow.migrate(config)
            migrate_gap_workflow.migrate(config)
            yield version
        finally:
            if connection:
                if verified:
                    with connection.cursor() as cursor:
                        cursor.execute("SHUTDOWN")
                connection.close()
            if proc.poll() is None:
                if not verified:
                    proc.terminate()
                try:
                    proc.wait(timeout=20)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait()


def exercise():
    from fastapi.testclient import TestClient
    import db
    import main
    import ontology_store
    import test_business_decisions as business
    import test_ontology_domains as domains
    if not db.mysql_enabled():
        db.init()
    with db.connect() as conn:
        db.require_ontology_schema(conn)
        conn.execute("""INSERT INTO users(id,username,password_hash,role) VALUES
                      (1,'owner','unused','admin'),(2,'staff','unused','user')""")
        conn.execute("INSERT INTO knowledge_bases(id,name,description,visibility) VALUES('kb','trial','','public')")
        business.seed_business(conn)
        business.insert_doc(conn, "采购复核", domains.TEXT)
    ontology_store.backfill()
    test = domains.DomainTests()
    # Avoid startup of vector and hardware workers in this SQL-only trial.
    with closing(TestClient(main.app)) as client:
        test.client = client
        test.definition = json.loads(domains.EXAMPLE.read_text(encoding="utf-8"))
        test.table = test.definition["decisions"]["采购风险复核"]
        row, = test.call("domain/sources?kb_id=kb&q=专项豁免")["items"]
        test.table["source"] = {k:row[k] for k in ("document_id","version","digest","chunk_id")}
        test.publish()
        goals = [dict(text=f"请判断采购风险复核，供应商是海棠厂，完成比价是，申请金额为{v}元，专项豁免否")
                 for v in ["50000", "49999.9999"]]
        comparison = test.call("agent/compare", body=dict(kb_id="kb", goals=goals))
        test.assertEqual([r["status"] for r in comparison["results"]], ["review","unmatched"])
        plan = comparison["results"][0]
        payload = dict(kb_id="kb", case_ref="TRIAL-001", rule_id=plan["rule_id"], inputs=plan["decision"]["inputs"])
        token = test.call("preview", body=payload)["confirmation"]
        test.call("dispatch", 2, dict(payload,confirmation=token), 403)
        def dispatch(_):
            return test.call("dispatch", body=dict(payload,confirmation=token))
        with ThreadPoolExecutor(max_workers=6) as pool:
            runs = list(pool.map(dispatch, range(12)))
        test.assertEqual(len({r["id"] for r in runs}), 1)
        test.assertEqual(sum(not r["reused"] for r in runs), 1)
        task = runs[0]["id"]
        test.update(task,4,"submit",1)
        test.update(task,1,"accept",2)
        suite = json.loads((ROOT/"docs/ontology-evaluation-example.json").read_text(encoding="utf-8"))
        result = test.call("evaluations", body=dict(kb_id="kb", **suite))
        test.assertEqual(result["summary"]["passed"], 6)
        counts = []
        def replay():
            counts.append(test.call("rechecks?kb_id=kb",body={})["items"][0]["state"])
        replay()
        test.definition["objects"]["云湾集团"]["values"]["风险等级"] = "低"
        test.publish(revision=1)
        replay()
        rollback = dict(kb_id="kb", revision=2, target=1)
        test.call("domain/restore", body=rollback)
        def restore(_):
            return client.post("/api/ontology/domain/restore", headers=test.auth(1),
                               json=dict(rollback,confirm=True)).status_code
        with ThreadPoolExecutor(max_workers=6) as pool:
            codes = sorted(pool.map(restore, range(6)))
        test.assertEqual(codes, [200,409,409,409,409,409])
        replay()
        test.assertEqual(counts, ["same","changed","same"])
        test.assertEqual(len(test.call()["items"]),1)
        test.assertEqual(len(test.call("domain/versions?kb_id=kb")["items"]),3)
        return dict(dispatch_requests=12, created=1, restore_codes=codes, replays=counts, metrics=result["metrics"])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mysqld", type=Path, help="local executable, no existing database or configuration")
    parser.add_argument("--report", type=Path)
    args = parser.parse_args()
    sys.path[:0] = [str(ROOT / "backend"),str(ROOT / "backend/tests")]
    with TemporaryDirectory(prefix="kb-purchase-") as temp:
        clean = unit_environment(temp)
        os.environ.clear()
        os.environ.update(clean, JWT_SECRET=secrets.token_hex(32), KB_SQL_BACKEND="sqlite")
        if args.mysqld:
            with isolated_mysql(args.mysqld, Path(temp)) as version:
                result = dict(engine="MySQL "+version, **exercise())
        else:
            result = dict(engine="SQLite", **exercise())
        output = json.dumps(result, ensure_ascii=False, indent=2)
        print(output)
        if args.report:
            args.report.write_text(output,encoding="utf-8")


if __name__ == "__main__":
    main()
