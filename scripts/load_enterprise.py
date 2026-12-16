"""Provision the bundled demonstration corpus into a local SQLite space, offline."""
import argparse
from contextlib import closing
from datetime import datetime
import json
from pathlib import Path
import re
import sqlite3
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))
import access
import db
from decision_engine import Domain, Rule, Property, Source
import ontology_domains as domains
import ontology_processes as processes
import ontology_store as store
import sources

ACTOR = dict(username="cli:enterprise-demo")
ROLES = ("普通员工", "部门管理员", "部门负责人")
# If the trigger is absent the follow-up is irrelevant. If it is present the answer is mandatory.
FOLLOW_UPS = {
    ("员工考勤异常月度核对",3): ("影响已结算工资", "已交薪酬专员复核", "需薪酬专员复核"),
    ("绩效周期校准与申诉记录",2): ("员工提出申诉", "指定复核人已核对原评价及新增材料", "申诉依据待复核"),
    ("银行存款对账与未达账项处理",2): ("存在异常支付", "已交财务负责人确认", "异常支付待确认"),
    ("客户预收款认领与冲销",3): ("分批付款或付款主体不一致", "已保留业务证明", "需补充认领证明"),
    ("物业服务报修与验收",2): ("涉及公共区域停用", "已发布影响范围和替代设施信息", "停用信息待发布"),
    ("办公门禁卡发放与遗失受理",2): ("收到遗失报告", "已停用原卡并登记补发申请", "挂失处理未完成"),
    ("技术方案评审与决议记录",3): ("实现中存在重大边界变化", "已发起复审", "需触发方案复审"),
    ("第三方组件许可与交付清单",2): ("条款不明或来源变更", "已交授权审批", "待授权审批"),
    ("作业调度异常与补跑验收",2): ("计划补跑", "已确认时间范围及重复执行影响", "需先核实补跑影响"),
    ("故障复盘与整改验收",3): ("已更新工单及运行手册", "复验已通过", "需核对复验与更新顺序"),
    ("客户线索登记与重复分配处理",2): ("属于重复线索", "已关联原记录", "重复线索待关联"),
    ("商机评审与失单复盘",3): ("已失单", "已分开记录证实事实与待验证判断", "需区分失单事实和判断"),
    ("采购需求受理与规格澄清",2): ("涉及验收指标变更", "已同步相关验收人", "需同步验收人"),
    ("送样验证与采购放行",3): ("供应商或规格发生变化", "已记录是否重新验证的决定", "重验决定待登记"),
    ("产品使用咨询与指引复用",2): ("发现指引过期", "已登记原文位置和问题实例", "需登记过期指引"),
    ("客户现场问题与远程协查记录",2): ("已收集日志或截图", "事先已获客户同意且收集未超范围", "需核对客户授权范围"),
}
# Numeric tests are scoped to the named scenario. Do not impute time units or exceptions.
METRICS = {
    ("差旅与费用报销制度", 1): [("出差结束至提交", "工作日", "gt", "10", "超过常规报销期限需核对延期记录")],
    ("IT 服务台支持指南", 1): [("主管同意后处理用时", "工作日", "gt", "1", "开通处理超时")],
    ("IT 服务台支持指南", 3): [("发现至报告", "分钟", "gt", "30", "遗失报告超时")],
    ("新员工入职与办公指南", 1): [("完成培训所在工作日", "工作日", "gt", "3", "超过培训期限"),
                           ("测验成绩", "分", "lt", "80", "未达通过分数")],
    ("信息安全事件响应手册", 3): [("一级事件通知用时", "分钟", "gt", "15", "一级事件通知超时")],
    ("信息安全事件响应手册", 10): [("一级事件更新间隔", "分钟", "gt", "30", "更新间隔过长")],
    ("信息安全事件响应手册", 11): [("一二级事件结束至复盘", "工作日", "gt", "3", "复盘超时")],
    ("软件发布与回滚流程", 11): [("全量上线观察时长", "分钟", "lt", "30", "观察不足")],
    ("固定资产借用与盘点指南", 3): [("通用测试设备单次借用", "自然日", "gt", "14", "借用超期")],
    ("固定资产借用与盘点指南", 11): [("差异核查用时", "工作日", "gt", "3", "核查超时")],
    ("知识库内容维护规范", 7): [("正式制度距上次复核", "天", "gte", "90", "已到复核时间")],
    ("知识库内容维护规范", 9): [("常见问法测试数", "个", "lt", "3", "验收问法不足")],
    ("客户支持工单处理手册", 8): [("故障处置期P1更新间隔", "分钟", "gt", "60", "工单进展更新超时")],
    ("会议室与访客接待手册", 2): [("普通会议室单次预订", "小时", "gt", "4", "超过普通预订上限需确认场地")],
    ("会议室与访客接待手册", 3): [("开始至签到", "分钟", "gt", "10", "超过签到时限")],
    ("会议室与访客接待手册", 5): [("远程会议提前检查", "分钟", "lt", "15", "准备时间不足")],
    ("会议室与访客接待手册", 7): [("常规访客预约提前时间", "工作日", "lt", "1", "确认临时到访安排")],
    ("会议室与访客接待手册", 12): [("活动人数", "人", "gt", "20", "需核实行政与主办人确认")],
    ("数据备份与恢复演练手册", 6): [("核心数据库丢失窗口", "分钟", "gt", "15", "未达恢复点目标"),
                          ("核心数据库恢复用时", "小时", "gt", "2", "未达恢复时间目标")],
}


def condition(field, op, value):
    return dict(field=field, op=op, value=value)


def checks(name, index, check, quote):
    inputs = {check: Property(kind="boolean", required=True)}
    rules = [Rule(name="核对项未满足", priority=10, effect="review", when=condition(check, "eq", False))]

    def add(label, when):
        rules.append(Rule(name=label, priority=10, effect="review", when=when))

    def number(key, unit):
        inputs[key] = Property(kind="integer" if unit in ("人", "个", "份") else "number", unit=unit, required=True)

    if (name,index) in FOLLOW_UPS:
        trigger, action, reason = FOLLOW_UPS[name,index]
        inputs[trigger] = Property(kind="boolean", required=True)
        inputs[action] = Property(kind="boolean")
        add(reason, {"all":[condition(trigger,"eq",True),condition(action,"eq",False)]})
    for key, unit, op, value, reason in METRICS.get((name, index), []):
        if value not in quote:
            raise ValueError(f"{name} 数值与原文不符")
        number(key, unit)
        add(reason, condition(key, op, value))
    if (name, index) == ("采购与供应商管理手册", 4):
        number("预计采购金额", "元")
        number("有效报价", "份")
        inputs["独家来源"] = Property(kind="boolean", required=True)
        add("核实常规报价数量", {"all":[condition("独家来源","eq",False),
            condition("预计采购金额","gte","20000"),condition("有效报价","lt","3")]})
        add("核实独家原因及主管审批", condition("独家来源","eq",True))
    if (name, index) == ("软件发布与回滚流程", 7):
        number("观察期核心接口最低错误率", "%")
        number("连续观察时长", "分钟")
        add("达到暂停放量与回滚条件", {"all":[condition("观察期核心接口最低错误率","gt","2"),
                                              condition("连续观察时长","gte","5")]})
    if (name, index) == ("客户支持工单处理手册", 4):
        inputs["工单等级"] = Property(kind="text", choices=["P1","P2","P3"],required=True)
        number("首响用时", None)
        inputs["计时单位"] = Property(kind="text", choices=["分钟","服务小时","工作日"], required=True)
        for tier, unit, value in [("P1","分钟","30"),("P2","服务小时","2"),("P3","工作日","1")]:
            add(tier+"首响超时或计时单位不符", {"all":[condition("工单等级","eq",tier),
                {"any":[condition("计时单位","ne",unit), condition("首响用时","gt",value)]}]})
    return inputs, rules


def shared_model(departments):
    """Only organization-wide names and workflow roles may enter the space-wide model."""
    def ref(kind):
        return dict(kind="ref", to=kind, required=True)
    types = {"组织部门": {"受理岗位":ref("业务岗位"), "审批岗位":ref("业务岗位"), "发起岗位":ref("业务岗位")},
             "业务岗位": {"所属部门":ref("组织部门"), "职责":dict(kind="text",required=True)}}
    objects = {}
    for d in departments:
        objects[d] = dict(type="组织部门",values={"受理岗位":d+ROLES[1],"审批岗位":d+ROLES[2],"发起岗位":d+ROLES[0]})
        for role, task in zip(ROLES, ["发起申请","受理与执行","独立审批与验收"]):
            objects[d+role] = dict(type="业务岗位",values={"所属部门":d,"职责":task})
    return dict(types=types,objects=objects,paths={
        "部门受理岗位":dict(start="业务岗位",steps=["所属部门","受理岗位"]),
        "部门审批岗位":dict(start="业务岗位",steps=["所属部门","审批岗位"])})


def prepare():
    manifest = json.loads(Path(__file__).with_name("enterprise_sources.json").read_text(encoding="utf8"))
    raw = Path(__file__).with_name("enterprise_checks.txt").read_text(encoding="utf8")
    specs = {}
    for group in raw.strip().split("\n\n"):
        label, *lines = group.splitlines()
        specs[label] = [line.split(" ",1) for line in lines]
    if len(specs) != 67 or set(specs) != {r["name"] for r in manifest}:
        raise ValueError("清单未覆盖全部资料")
    return {r["digest"]:(r,specs[r["name"]]) for r in manifest}


def build(conn, d, specs):
    name = Path(d["filename"]).stem
    spec, labels = specs[d["content_digest"]]
    if (name,d["department"],d["version"],d["classification"]) != (spec["name"],spec["department"],spec["version"],"shared"):
        raise ValueError("标题、权限、部门或版本已变化，请重新审核")
    rows = list(conn.execute("""SELECT chunk_id,excerpt,digest,locator FROM document_chunks
                            WHERE document_id=? AND version=?""",(d["id"], d["version"])))
    rows.sort(key=lambda row: json.loads(row["locator"])["paragraph_no"])
    if (not any("演示" in row["excerpt"] for row in rows) or
            [json.loads(r["locator"])["paragraph_no"] for r in rows] != list(range(1,len(rows)+1))):
        raise ValueError("样本性质或原文顺序有变")
    rev = domains.evidence(conn,d["kb_id"],"admin", document_id=d["id"])
    if rev["more"] or {r["chunk_id"] for r in rev["items"]} != {r["chunk_id"] for r in rows}:
        raise ValueError("原文无法逐段核验")
    if d["department"] and not rows[2]["excerpt"].startswith("适用范围："+d["department"]):
        raise ValueError("适用范围有变")
    body = rows[3 if d["department"] else 1:]
    if len(body) != len(labels):
        raise ValueError(name+" 环节数量不匹配")
    steps = []
    for i, (r, (topic, check)) in enumerate(zip(body,labels),1):
        title = re.split(r"[\r\n：]",r["excerpt"].lstrip("# "))[0]
        if name == "新员工入职与办公指南":
            title = ["信息安全培训","办公设备领取","业务系统权限"][i-1]
        fields, rules = checks(name,i,check,r["excerpt"])
        source = Source(document_id=d["id"],version=d["version"],chunk_id=r["chunk_id"],digest=r["digest"])
        step = processes.Step(name=title, topic=topic, check=check, inputs=fields, rules=rules, source=source)
        for field, prop in fields.items():
            Domain().check_property(field, prop)
        if processes.evaluate(step,{})["status"] != "unknown":
            raise ValueError("空输入不得通过")
        steps.append(step)
    model = processes.Process(name=name,filename=d["filename"],department=d["department"],
              digest=d["content_digest"],passages={r["chunk_id"]:r["digest"] for r in rows},steps=steps)
    return model, rows


def install(conn):
    for ddl in db.ONTOLOGY_SCHEMA.strip(";").split(";"):
        conn.execute(ddl)
    specs = prepare()
    spaces = list(conn.execute("SELECT id FROM knowledge_bases WHERE visibility='public' AND deleting=0"))
    if len(spaces) != 1:
        raise ValueError("请核实目标空间")
    kb = spaces[0][0]
    docs = list(conn.execute("SELECT * FROM documents WHERE kb_id=?",(kb,)))
    if len(docs)!=67 or set(specs)!={d["content_digest"] for d in docs}:
        raise ValueError("目标空间与已核对的 67 份演示资料不一致，已停止")
    deps = sorted(r[0] for r in conn.execute("SELECT name FROM org_departments"))
    if set(deps)!=set(access.DEFAULT_DEPARTMENTS):
        raise ValueError("部门清单已变化")
    revision, model = domains.load(conn,kb)
    shared = shared_model(deps)
    if revision and model != domains.parse(shared):
        raise ValueError("已有其他业务模型，禁止覆盖")
    publication = domains.Publication(kb_id=kb,revision=revision,definition=shared)
    report = domains.publish(conn, ACTOR, "admin", publication, False, audit_source="cli")
    inserted = 0
    indexed = 0
    for d in docs:
        model, chunks = build(conn,d,specs)
        stamp = processes.version(kb,d["id"],d["version"],model)
        previous = conn.execute("SELECT stamp FROM ontology_processes WHERE document_id=?",(d["id"],)).fetchone()
        if previous and previous[0]!=stamp:
            raise ValueError("存在不同版本的业务定义，不自动替换")
        missing = [r for r in chunks if not conn.execute("""SELECT 1 FROM ontology_passages
             WHERE chunk_id=? AND extractor=? AND digest=?""",(r["chunk_id"],store.EXTRACTOR,r["digest"])).fetchone()]
        if missing:
            indexed += len(missing)
            conn.executemany("DELETE FROM ontology_passages WHERE chunk_id=?",[(r["chunk_id"],) for r in missing])
            store.publish(conn,kb,d["id"],d["version"],[(r["chunk_id"],r["excerpt"],r["digest"]) for r in missing])
        if not previous:
            conn.execute("INSERT INTO ontology_processes(document_id,kb_id,version,stamp,definition) VALUES(?,?,?,?,?)",
                 (d["id"],kb,d["version"],stamp,store.encode(model.model_dump(exclude_defaults=True))))
            inserted+=1
    if inserted:
        db.audit(conn,ACTOR["username"],"登记演示业务流程",f"{kb}@{report['revision']} +{inserted}",
                 source="cli", reason_code="ontology_processes")
    if indexed:
        db.audit(conn,ACTOR["username"],"重新核对流程原文",f"{kb} v{store.EXTRACTOR} · {indexed}",
                 source="cli",reason_code="ontology_passages")
    counts = verify(conn,kb)
    return dict(added=inserted,indexed=indexed,revision=report["revision"],**counts)


def verify(conn,kb):
    listing=processes.listing(conn,kb,access.Scope("admin"))
    items=listing["items"]
    if listing["stale"] or len(items)!=67 or sum(i["passages"] for i in items)!=453:
        raise ValueError("覆盖校验失败")
    for department in (None,*access.DEFAULT_DEPARTMENTS):
        expected={r["document_id"] for r in items if r["department"] in (None,department)}
        scope=access.Scope("user",department)
        visible=processes.listing(conn,kb,scope)
        if {r["document_id"] for r in visible["items"]}!=expected or len(expected)!=(18 if department else 11):
            raise ValueError("可见性校验失败")
    if conn.execute("PRAGMA foreign_key_check").fetchone() or conn.execute("PRAGMA integrity_check").fetchone()[0]!="ok":
        raise ValueError("数据库完整性校验失败")
    return dict(processes=len(items),steps=sum(len(i["steps"]) for i in items),rules=sum(i["rules"] for i in items),
                topics=len({s["topic"] for i in items for s in i["steps"]}),passages=sum(i["passages"] for i in items))


def connect(path,read=False):
    conn=sqlite3.connect(path.resolve().as_uri()+("?mode=ro" if read else "?mode=rw"),uri=True,timeout=15)
    conn.row_factory=sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply",action="store_true")
    parser.add_argument("--database",type=Path,default=ROOT/"backend/data/app.sqlite3")
    args=parser.parse_args()
    with tempfile.TemporaryDirectory() as directory:
        copy=Path(directory)/"test.db"
        with closing(connect(args.database,True)) as source,closing(sqlite3.connect(copy)) as dest:
            source.backup(dest)
        with closing(connect(copy)) as trial:
            trial.execute("BEGIN IMMEDIATE")
            print("rehearsal",install(trial),flush=True)
            trial.commit()
            trial.execute("BEGIN IMMEDIATE")
            if install(trial)["added"]:
                raise ValueError("重复执行不一致")
            trial.rollback()
    if args.apply:
        root=ROOT/"work"/"enterprise-backups"
        root.mkdir(exist_ok=True,parents=True)
        backup=root/("before-"+datetime.now().strftime("%Y%m%d-%H%M%S-%f")+".sqlite3")
        with closing(connect(args.database)) as dest:
            dest.execute("BEGIN IMMEDIATE")
            with closing(connect(args.database,True)) as source,closing(sqlite3.connect(backup)) as saved:
                source.backup(saved)
                if saved.execute("PRAGMA integrity_check").fetchone()[0]!="ok":
                    raise ValueError("备份校验失败")
            print("backup",backup,flush=True)
            print("applied", install(dest),flush=True)
            dest.commit()


if __name__=="__main__":
    main()
