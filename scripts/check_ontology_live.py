"""Explicit, local Ollama acceptance. Synthetic data only. No model mocks or production database."""
import argparse
import json
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from time import perf_counter

from ci import ROOT, unit_environment

SAMPLES = {
    "培训": "星桥学堂由青藤公司运营。\n\n异地培训的住宿申请适用本条。每晚住宿费超过 600 元，或者没有发票且未登记遗失说明时，由财务部复核。已获专项批准的申请免于本次复核。",
    "公司": "青藤公司隶属于云湾集团。",
    "集团": "云湾集团的服务点为南区站。",
    "采购": "采购申请金额达到 50000 元时，由采购部复核。已获专项豁免的申请免于本次复核。",
    "仓储": "仓储时长超过 72 小时，由运维部复核。",
    "软件": "单笔软件采购金额低于 2800 元时，由采购部复核。",
    "配送": "北港门店的配送商为蓝汀公司。",
    "借用": "设备借用时长达到 36 小时，由运维部复核。已获临时授权的申请免于复核。",
    "无复核条款": "西岭办公室每周一开放。",
}


def check(test, report):
    import ontology_drafts
    import ontology_store
    import test_business_decisions as business

    keys = []
    with business.db.connect() as conn:
        for name, text in SAMPLES.items():
            business.insert_doc(conn, name, text)
    ontology_store.backfill()
    for name in SAMPLES:
        started = perf_counter()
        key = test.call("domain/drafts", body=dict(kb_id="kb", document_id=name, version=1))["id"]
        ontology_drafts.run_one()
        item = next(job for job in test.call("domain/drafts?kb_id=kb")["items"] if job["id"] == key)
        record = dict(document=name, text=SAMPLES[name], state=item["state"], seconds=round(perf_counter()-started, 2))
        report["documents"].append(record)
        if item["state"] != "ready":
            record["error"] = item["error"]
            continue
        draft = test.call("domain/drafts/"+key+"?kb_id=kb")
        record["definition"] = draft["definition"]
        keys.append(key)
    test.assertEqual(len(keys), len(SAMPLES)-1, "有可建模文档漏提，或负例意外通过")
    negative = report["documents"][-1]
    test.assertEqual(negative["state"], "failed")
    test.assertIn("未找到可独立建模", negative["error"])
    negative["expected_rejection"] = True
    batch = dict(kb_id="kb", draft_ids=keys)
    preview = test.call("domain/fusion", body=batch)
    report["alignments"] = preview["alignments"]
    test.assertEqual({v["existing"] for v in preview["alignments"]}, {"青藤公司", "云湾集团"})
    payload = dict(batch, revision=0, definition=preview["definition"])
    for validate in (True, False):
        resp = test.client.put("/api/ontology/domain", headers=test.auth(1), params=dict(validate_only=validate),
                               json=payload)
        test.assertEqual(resp.status_code, 200, resp.text)
        data = resp.json()
        test.assertEqual(data["revision"], 0 if validate else 1)
        test.assertEqual((data["objects"], data["decisions"]), (6, 5))
        test.assertFalse(data["analysis"]["conflicts"])
    path, = test.call("resolve", 2, dict(kb_id="kb", text="星桥学堂的服务点在哪里？"))["links"]
    report["proof"] = path["proof"]
    test.assertEqual([s["target"] for s in path["proof"]], ["青藤公司", "云湾集团", "南区站"])
    test.assertIn("运营", path["proof"][0]["predicate"])
    test.assertIn("属", path["proof"][1]["predicate"])
    direct, = test.call("resolve", 2, dict(kb_id="kb", text="北港门店的配送商是哪家？"))["links"]
    test.assertEqual(direct["target"], "蓝汀公司")
    tables = {r["document_id"]: r for r in test.call()["rules"] if r.get("kind") == "table"}
    for name, dept in zip(("培训", "采购", "仓储", "软件", "借用"), ("财务部", "采购部", "运维部", "采购部", "运维部")):
        test.assertEqual(tables[name]["department"], dept)
        test.assertEqual(tables[name]["quote"], SAMPLES[name].split("\n\n")[-1])

    def trial(name, expected, **values):
        table = tables[name]
        supplied = {}
        for keyword, value in values.items():
            field, = [f for f in table["fields"] if keyword in f]
            if isinstance(value, str):
                test.assertEqual(table["fields"][field]["unit"], "小时" if name in ("仓储", "借用") else "元")
            supplied[field] = value
        result = test.call("preview", body=dict(kb_id="kb", case_ref="SYNTHETIC", rule_id=table["rule_id"],
                                               inputs=supplied))
        actual = result["plan"]["status"]
        report["cases"].append(dict(document=name, inputs=supplied, expected=expected, actual=actual))
        test.assertEqual(actual, expected)
        test.assertEqual(bool(result["confirmation"]), expected == "review")

    trial("培训", "outside", 异地=False)
    trial("培训", "exempt", 异地=True, 批准=True, 住宿费="650")
    trial("培训", "unknown", 异地=True, 住宿费="650")
    trial("培训", "review", 异地=True, 批准=False, 住宿费="600.0001")
    trial("培训", "unmatched", 异地=True, 批准=False, 住宿费="600", 发票=True)
    trial("培训", "review", 异地=True, 批准=False, 住宿费="500", 发票=False, 遗失=False)
    trial("培训", "unmatched", 异地=True, 批准=False, 住宿费="500", 发票=False, 遗失=True)
    trial("采购", "review", 金额="50000", 豁免=False)
    trial("采购", "unmatched", 金额="49999.9999", 豁免=False)
    trial("采购", "exempt", 金额="50000", 豁免=True)
    trial("仓储", "unmatched", 时长="72")
    trial("仓储", "review", 时长="73")
    trial("软件", "review", 金额="2799.9999")
    trial("软件", "unmatched", 金额="2800")
    trial("借用", "unmatched", 时长="35.9999", 授权=False)
    trial("借用", "review", 时长="36", 授权=False)
    trial("借用", "exempt", 时长="36", 授权=True)
    trial("借用", "unknown", 时长="37")
    # Replay the independently specified expectations through the read-only application endpoints.
    question = "星桥学堂的服务点在哪里？"
    reason = test.call("agent", 2, dict(kb_id="kb", text=question))
    test.assertEqual(reason["answers"], ["南区站"])
    test.assertEqual(len(reason["proof"]), 3)
    cases = [dict(id="关系", text=question, expected=dict(status="answered", answers=["南区站"]))]
    for index, item in enumerate(report["cases"], 1):
        table = tables[item["document"]]
        cases.append(dict(id=f"T{index:02}", text=table["subject"], inputs=item["inputs"],
                          expected=dict(status=item["expected"], documents=[item["document"] + ".md"])))
    suite = dict(kb_id="kb", name="本机模型虚构资料回归", cases=cases)
    first = test.call("evaluations", body=suite)
    test.assertEqual(first["summary"]["passed"], len(cases), first["results"])
    second = test.call("evaluations", body=suite)
    test.assertEqual(second["previous"], first["id"])
    test.assertEqual(second["summary"]["changed"], 0)
    report["evaluation"] = second["summary"]
    scan = test.call("governance?kb_id=kb")
    test.assertEqual(scan["tables"], 5)
    test.assertGreater(scan["links"], 0)
    test.assertFalse([issue for issue in scan["issues"] if issue["level"] == "error"])
    report["governance"] = scan
    test.assertFalse(test.call()["items"])
    report["passed"] = True


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--model", default="qwen3.5:4b")
    parser.add_argument("--report", type=Path)
    args = parser.parse_args()
    sys.path[:0] = [str(ROOT / "backend"), str(ROOT / "backend/tests")]
    with TemporaryDirectory(prefix="kb-live-model-") as directory:
        env = unit_environment(directory)
        os.environ.clear()
        os.environ.update(env, KB_SQL_BACKEND="sqlite", CHAT_MODEL=args.model, CHAT_REASONING_EFFORT="none",
                          CHAT_BASE_URL="http://127.0.0.1:11434/v1", CHAT_API_KEY="local", NO_PROXY="127.0.0.1")
        import test_business_decisions
        test = test_business_decisions.BusinessTests()
        report = dict(model=args.model, passed=False, documents=[], cases=[])
        try:
            test.setUp()
            check(test, report)
        finally:
            test.doCleanups()
            if args.report:
                args.report.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
            print(json.dumps({**report, "documents": [{k: v for k,v in doc.items() if k != "definition"}
                                                       for doc in report["documents"]]}, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
