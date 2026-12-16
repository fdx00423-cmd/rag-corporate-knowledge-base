"""Exercise the real API against a disposable SQLite snapshot, never the source database."""
import argparse
from collections import Counter
from contextlib import closing
import os
from pathlib import Path
import sqlite3
import tempfile
from uuid import uuid4

os.environ.update(PYTHON_DOTENV_DISABLED="1", KB_SQL_BACKEND="sqlite")
from load_enterprise import ROOT, FOLLOW_UPS, access, connect, db, install, processes
from fastapi.testclient import TestClient
from rdflib import Graph, RDF
import main
import ontology
import gaps
import org_approvals


def check(ok, reason):
    if not ok:
        raise AssertionError(reason)


def business_status(conn):
    """Inspect the snapshot before installing any demo data or filing test requests."""
    conn.execute("BEGIN")
    rows, stale = [], []
    for kb, in conn.execute("SELECT id FROM knowledge_bases WHERE deleting=0"):
        valid, invalid, _ = processes.load(conn, kb, access.Scope("admin"))
        rows.extend(valid)
        stale.extend(invalid)
    steps = [step for _, model, _ in rows for step in model.steps]
    print(f"本机快照 · 有效业务 {len(rows)}，依据失效 {len(stale)}，环节 {len(steps)}，"
          f"规则 {sum(len(s.rules) for s in steps)}，条件追问 {sum(len(processes.follow_ups(s)) for s in steps)}")
    eligible = [dept for dept in access.departments(conn) if org_approvals.sole_operator(conn, dept)]
    print("可自动分派的部门", len(eligible), "、".join(eligible) or "无")
    for kind, query, params in [
        ("未结申请", "SELECT stage FROM org_requests WHERE due IS NOT NULL", ()),
        ("未结人工工单", "SELECT status FROM review_tickets WHERE closed_at IS NULL", ()),
        ("未结本体任务", "SELECT state FROM ontology_tasks WHERE state IN ('assigned','returned','submitted')", ()),
        ("待处理知识缺口", """SELECT COALESCE(open_stage,status) FROM knowledge_gaps g
            WHERE status='pending' AND rule_version<>? AND EXISTS (
                SELECT 1 FROM gap_occurrences o JOIN conversations c ON o.conversation_id=c.id
                JOIN knowledge_bases k ON k.id=c.kb_id WHERE o.gap_id=g.id AND k.deleting=0)""", (gaps.ARCHIVED_RULE,)),
    ]:
        counts = Counter(row[0] for row in conn.execute(query, params))
        labels = gaps.STATUS_NAMES if kind == "待处理知识缺口" else org_approvals.STAGES
        print(kind, sum(counts.values()), "、".join(f"{labels.get(stage, stage)} {count}" for stage,count in counts.items()))
    print("以上统计来自演练前的快照。", flush=True)


def exercise(client):
    with db.connect() as c:
        kb = c.execute("SELECT id FROM knowledge_bases").fetchone()[0]
        actors = {(r["department"],r["role"]):dict(r) for r in c.execute(
            f"SELECT id,username,department,token_version,{access.ACCOUNT_ROLE_SQL} AS role FROM users WHERE active=1")}
        records, stale, _ = processes.load(c, kb, access.Scope("admin"))
        check(len(records)==67 and not stale, "source count")
        steps = 0
        for row, model, _ in records:
            for number, step in enumerate(model.steps, 1):
                follow = FOLLOW_UPS.get((model.name, number))
                check(processes.follow_ups(step) == ({follow[1]:follow[0]} if follow else {}), "conditional inputs")
                values = {k:(True if spec.kind=="boolean" else spec.choices[0] if spec.choices else "1")
                          for k,spec in step.inputs.items()}
                check(processes.evaluate(step,{})["status"]=="unknown", "missing")
                check(processes.evaluate(step,dict(values, **{step.check:False}))["status"]=="review", "negative")
                if len(values)==1:
                    check(processes.evaluate(step,values)["status"]=="unmatched", "positive")
                steps+=1
        print("verified steps",steps,"conditional questions",len(FOLLOW_UPS),flush=True)
        def boundary(label, n, values, result):
            m=next(m for _,m,_ in records if m.name==label)
            step=m.steps[n-1]
            outcome=processes.evaluate(step,{step.check:True,**values})
            check(outcome["status"]==result, label+" "+str(outcome))
        for (label,n),(trigger,action,_) in FOLLOW_UPS.items():
            boundary(label,n,{trigger:False},"unmatched")
            boundary(label,n,{trigger:True},"unknown")
            boundary(label,n,{trigger:True,action:False},"review")
            boundary(label,n,{trigger:True,action:True},"unmatched")
        for amount,quotes,single,status in [("19999","2",False,"unmatched"),("20000","2",False,"review"),
                                            ("20000","3",False,"unmatched"),("1","0",True,"review")]:
            boundary("采购与供应商管理手册",4,dict(预计采购金额=amount,有效报价=quotes,独家来源=single),status)
        for rate,duration,status in [("2","5","unmatched"),("2.01","4.99","unmatched"),("2.01","5","review")]:
            boundary("软件发布与回滚流程",7,dict(观察期核心接口最低错误率=rate,连续观察时长=duration),status)
        for unit,time,status in [("服务小时","2","unmatched"),("服务小时","2.1","review"),("分钟","2","review")]:
            boundary("客户支持工单处理手册",4,dict(工单等级="P2",计时单位=unit,首响用时=time),status)
    def call(identity,method,path,expect=200,**kwargs):
        main.app.dependency_overrides[main.current_user]=lambda:actors[identity]
        r=client.request(method,"/api/"+path,**kwargs)
        check(r.status_code==expect, f"{path} {r.status_code} {r.text[:220]}")
        return r.json() if "json" in r.headers["content-type"] else r.text
    admin=(None,"admin")
    get="ontology/processes"
    q=dict(kb_id=kb)
    items=call(admin,"GET",get,params=q)["items"]
    scan=call(admin,"GET","ontology/governance",params=q)
    check((scan["processes"],scan["steps"],scan["process_rules"])==(67,274,317),"governance")
    check(not scan["issues"],scan["issues"])
    for subject,field in [("订单","包含"),("发布单","关联"),("需要持续供电的设备","遵循"),("服务采购","需要")]:
        matches=call((None,"user"),"POST","ontology/resolve",json=dict(q,text=subject+" → "+field))
        check(len(matches["links"])==1 and matches["links"][0]["quote"].count("。")==2, subject+" full source")
    check(len(items)==67,"admin view")
    check(len(call((None,"user"),"GET",get,params=q)["items"])==11,"public view")
    for department in access.DEFAULT_DEPARTMENTS:
        employee=(department,"user")
        operator=(department,access.DEPARTMENT_ADMIN)
        head=(department,access.DEPARTMENT_MANAGER)
        for user in (employee,operator,head):
            actual=call(user,"GET",get,params=q)["items"]
            check(len(actual)==18 and all(i["department"] in (None,department) for i in actual),"unauthorized")
        item=next(i for i in items if i["department"]==department)
        binding=dict(q,document_id=item["document_id"],stamp=item["stamp"])
        detail=call(employee,"GET",get+"/detail",params=binding)
        found=call(employee,"GET","ontology/objects",params=dict(q,q=item["name"]))
        check(any(e["origin"]=="process" for e in found["links"]),"process search")
        hidden=call((None,"user"),"GET","ontology/objects",params=dict(q,q=item["name"]))
        check(not hidden["links"],"process search visibility")
        call((None,"user"),"GET",get+"/detail",409,params=binding)
        response=call(employee,"POST","ontology/resolve",json=dict(q,text=department+"有哪些业务？"))
        check(len(response["links"])==7,"lookup")
        answer=call(employee,"POST","ontology/agent",json=dict(q,text=item["name"]+"有哪些环节？"))
        check(answer["answers"]==[s["name"] for s in item["steps"]],"reason")
        args=dict(binding,step=1,inputs={detail["steps"][0]["check"]:False})
        result=call(employee,"POST",get+"/trial",json=args)
        check(result["status"]=="review" and detail["steps"][0]["check"] in result["suggested_note"],"review")
        call((None,"user"),"POST",get+"/trial",409,json=args)
        request=dict(args,confirm=True,request_id=uuid4().hex)
        call(employee,"POST",get+"/requests",422,json=dict(request,inputs={}))
        call(employee,"POST",get+"/requests",403,json=dict(request,confirm=False))
        created=call(employee,"POST",get+"/requests",201,json=request)
        check(created["stage"]=="review", "automatic dispatch")
        call(employee,"POST",get+"/requests",409,json=request)
        path="organization/requests/"+created["id"]
        entry=next(i for i in call(head,"GET","organization/desk")["items"] if i["id"]==created["id"])
        check(entry["executor"]==actors[operator]["id"] and entry["history"][-1]["action"]=="自动分派"
              and entry["details"].startswith(result["suggested_note"]), "assignment / generated note")
        for rev,(who,action,stage) in enumerate([(head,"approve","execute"),
                                               (operator,"submit","verify"),(head,"approve","done")],1):
            cmd=dict(revision=rev,action=action,note="模拟办理")
            if rev==1:
                call(employee,"PATCH",path,403,json=cmd)
                call(operator,"PATCH",path,403,json=cmd)
            result=call(who,"PATCH",path,json=cmd)
            check(result["stage"]==stage,"workflow")
        tracked=call(employee,"GET",get+"/detail",params=binding)["cases"]
        check(tracked[0]["id"]==created["id"] and tracked[0]["status"]=="已办结","case link")
        print(department,"18 visible / 7 processes / auto-route -> review -> execute -> verify -> done",flush=True)
    request["request_id"]=uuid4().hex
    created=call(employee,"POST",get+"/requests",201,json=request)
    path="organization/requests/"+created["id"]
    with db.connect() as c:
        c.execute("UPDATE documents SET classification='restricted' WHERE id=?",(item["document_id"],))
    call(employee,"POST",get+"/trial",409,json=args)
    desk=call(employee,"GET","organization/desk")
    old=next(i for i in desk["items"] if i["id"]==created["id"])
    check(not old["history"] and old["title"]=="流程依据已失效","desk after loss of access")
    call(head,"PATCH",path,409,json=dict(revision=1,action="approve",note="测试"))
    call(employee,"PATCH",path,json=dict(revision=1,action="withdraw",note="原文失效"))
    with db.connect() as c:
        c.execute("UPDATE documents SET classification='shared',version=version+1 WHERE id=?",(item["document_id"],))
    call(admin,"POST",get+"/trial",409,json=args)
    with db.connect() as c:
        c.execute("UPDATE documents SET version=version-1 WHERE id=?",(item["document_id"],))
        c.execute("SAVEPOINT broken")
        c.execute("UPDATE document_chunks SET excerpt='模拟变动' WHERE document_id=?",(item["document_id"],))
        check(not processes.load(c,kb,"admin",doc=item["document_id"])[0],"tamper")
        c.execute("ROLLBACK TO broken")
    print("cross-scope, duplicate, recusal, withdrawal, superseded version and altered text checked",flush=True)
    graph=Graph()
    for page in range(1,101):
        report=call(admin,"GET","admin/ontology",params=dict(q,page=page))
        check(report["valid"] and not report["skipped"],str(report["violations"][:4])+str(report["skipped"][:3]))
        print("SHACL page",page,len(report["nodes"]),report["inferred"],flush=True)
        graph.parse(data=call(admin,"GET","admin/ontology",params=dict(q,page=page,export="facts")),format="turtle")
        if not report["more"]:
            break
    else:
        raise AssertionError("Unexpected pagination depth")
    for kind,expected in [("BusinessProcess",67),("ProcessStep",274),("CheckRule",317),("ProcessTopic",80),("Passage",453),("BusinessFact",4)]:
        count=len(set(graph.subjects(RDF.type,ontology.KB[kind])))
        check(count==expected,(kind,count))
        print(kind,count)
    for prop,expected in [("processDepartment",56),("stepDepartment",168),("ruleReviewHead",184),("ruleDocument",317)]:
        count=len(list(graph.subject_objects(ontology.KB[prop])))
        check(count==expected,(prop,count))
        print(prop,count)
    print("PASS",len(graph),"triples in merged export")


if __name__=="__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--status-only", action="store_true", help="只读统计本机流程、分派条件和待办")
    args = parser.parse_args()
    with tempfile.TemporaryDirectory() as directory:
        db.DATA=Path(directory)
        with closing(connect(ROOT/"backend/data/app.sqlite3",True)) as src,closing(sqlite3.connect(db.DATA/"app.sqlite3")) as tmp:
            src.backup(tmp)
        with closing(connect(db.DATA/"app.sqlite3",True)) as snapshot:
            business_status(snapshot)
        if args.status_only:
            raise SystemExit(0)
        with db.connect() as c:
            c.execute("BEGIN IMMEDIATE")
            print(install(c),flush=True)
        with closing(TestClient(main.app)) as client:
            exercise(client)
