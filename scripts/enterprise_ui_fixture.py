"""Feed only the local demo process endpoints to a headless test on a temporary copy."""
from contextlib import closing
import json
import re
import sqlite3
import sys
import tempfile
from pathlib import Path

from check_enterprise import ROOT, TestClient, access, connect, db, install, main

with tempfile.TemporaryDirectory() as tmp:
    db.DATA = Path(tmp)
    with closing(connect(ROOT/"backend/data/app.sqlite3",True)) as src,closing(sqlite3.connect(db.DATA/"app.sqlite3")) as dst:
        src.backup(dst)
    with db.connect() as c:
        c.execute("BEGIN IMMEDIATE")
        install(c)
        kb=c.execute("SELECT id FROM knowledge_bases").fetchone()[0]
        users=[dict(r) for r in c.execute(f"""SELECT id,username,department,token_version,{access.ACCOUNT_ROLE_SQL} AS role
            FROM users WHERE active=1 AND (role='admin' OR (role='user' AND department='采购部' AND department_admin IN (0,2)))""")]
    print(json.dumps(dict(kb=kb)),flush=True)
    with closing(TestClient(main.app)) as client:
        for line in sys.stdin:
            req=json.loads(line)
            read_gap = req["method"] == "GET" and req["path"].startswith("/api/admin/knowledge-gaps")
            simulated_approval = (req["method"] == "PATCH" and req["role"] == "department_manager"
                                  and re.fullmatch("/api/organization/requests/[a-f0-9]{32}", req["path"]))
            if not (req["path"].startswith("/api/ontology/") or read_gap or simulated_approval):
                raise ValueError("Unrecognized test endpoint")
            user=next(u for u in users if u["role"]==req["role"])
            main.app.dependency_overrides[main.current_user]=lambda:user
            res=client.request(req["method"],req["path"],json=req["data"])
            print(json.dumps(dict(status=res.status_code,json=res.json())),flush=True)
