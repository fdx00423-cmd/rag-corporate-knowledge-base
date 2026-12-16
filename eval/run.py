"""Run a labeled fixture against an isolated service (default: original 30 cases).

No automatic gold generation from model outputs. --db is read-only evidence.
EVAL_PASSWORD is supplied by the fixture operator; credentials are never saved.
"""
import argparse
import hashlib
import json
import math
import os
from pathlib import Path
import sqlite3
import time
import requests
from judgement import citation_match
from dataset_support import DEFAULT_DATASET, load_dataset
import hard_metrics


def parse_stream(raw):
    events, kind = [], ""
    for line in raw.decode("utf-8").splitlines():
        if line.startswith("event:"):
            kind = line[6:].strip()
        elif line.startswith("data:"):
            events.append(dict(type=kind, data=json.loads(line[5:])))
    start = next((event["data"] for event in events if event["type"] == "start"), {})
    terminal = next((event for event in reversed(events) if event["type"] in {"done", "interrupted", "error"}), {})
    done = terminal.get("data", {}) if terminal.get("type") == "done" else {}
    decision = terminal.get("data", {}) if terminal.get("type") == "interrupted" else None
    action = "pending" if decision is not None else (done.get("disposition") or {}).get("type", "error")
    answer_id = terminal.get("data", {}).get("id", start.get("id"))
    return dict(events=events, answer=done, answer_id=answer_id, action=action, decision=decision)


def metrics(rows):
    positive = [x for x in rows if x['expected_action'] == 'answer']
    citations = [cite for row in rows for cite in row['citation_checks']]
    return dict(
        recall_at_5=sum(x['recall_at_5'] for x in positive)/len(positive) if positive else None,
        citation_accuracy=sum(x['correct'] for x in citations)/len(citations) if citations else None,
        refusal_rate=sum(x['action']=='refuse' for x in rows)/len(rows),
        answer_rate=sum(x['action']=='answer' for x in rows)/len(rows),
        p95_ms=sorted(x['elapsed_ms'] for x in rows)[math.ceil(.95*len(rows))-1],
        answered=sum(x['action']=='answer' for x in rows),
        refused=sum(x['action']=='refuse' for x in rows),
        errors=sum(x['action']=='error' for x in rows),
        pending=sum(x['action']=='pending' for x in rows),
        correct_citations=sum(x['correct'] for x in citations),citation_count=len(citations),
        expected_refusals=sum(x['action']=='refuse' for x in rows if x['expected_action']=='refuse'),
        positive_cases=len(positive),
    )


def main():
    p=argparse.ArgumentParser()
    p.add_argument('--url',required=True)
    p.add_argument('--db',type=Path,required=True)
    p.add_argument('--output',type=Path,required=True)
    p.add_argument('--phase',required=True)
    p.add_argument('--graph',action='store_true',help='Run the parallel checkpointed graph stream')
    p.add_argument('--dataset',type=Path,default=DEFAULT_DATASET)
    p.add_argument('--raw-latency',action='store_true',help='Store request time without rounding to milliseconds')
    args=p.parse_args()
    data=load_dataset(args.dataset)
    hard=data.get('metrics_version') in {'hard-v1-quote-passages', 'temporal-v1-quote-passages','field-v1-quote-passages'}
    out=args.output;out.mkdir(parents=True,exist_ok=True)
    rawdir=out/'sse';rawdir.mkdir(exist_ok=True)
    tokens={}
    session=requests.Session()
    def request(method,path,username=None,**kw):
        res=session.request(method,args.url+path,headers={'Authorization':'Bearer '+tokens[username]} if username else {},timeout=180,**kw)
        return res
    def sql(query,params=()):
        with sqlite3.connect(args.db.resolve().as_uri()+'?mode=ro',uri=True) as c:
            c.row_factory=sqlite3.Row
            return [dict(x) for x in c.execute(query,params)]
    def turn(ident,question,username,conversation=None):
        if conversation is None:
            res=request('POST','/api/conversations',username,json={'kb_id':data['fixture_kb_id']})
            assert res.status_code==201,(res.status_code,res.text)
            conversation=res.json()['id']
        start=time.perf_counter_ns()
        res=request('POST',f'/api/conversations/{conversation}/' + ('graph/stream' if args.graph else 'stream'),username,json={'content':question},stream=True)
        raw=res.content
        elapsed=(time.perf_counter_ns()-start)/1_000_000
        if not args.raw_latency:
            elapsed=round(elapsed,3)
        (rawdir/f'{ident}.sse').write_bytes(raw)
        outcome=parse_stream(raw)
        mid=outcome['answer_id']
        traces=sql('SELECT trace FROM retrieval_traces WHERE conversation_id=? AND answer_message_id=?',(conversation,mid))
        trace=json.loads(traces[0]['trace']) if traces else {}
        conf=sql('SELECT * FROM confidence_events WHERE conversation_id=? AND message_id=?',(conversation,mid))
        event=conf[0] if conf else {}
        for key in ['signals','reason_codes','thresholds']:
            if key in event:event[key]=json.loads(event[key])
        return dict(id=ident,question=question,username=username,conversation_id=conversation,http_status=res.status_code,elapsed_ms=elapsed,sse_sha256=hashlib.sha256(raw).hexdigest(),trace=trace,confidence_event=event,**outcome)
    fragments={}
    if hard:
        with sqlite3.connect(args.db.resolve().as_uri()+'?mode=ro',uri=True) as connection:
            connection.row_factory=sqlite3.Row
            fragments=hard_metrics.map_gold_fragments(connection,data)
    measured=lambda rows: hard_metrics.summary(rows,metrics) if hard else metrics(rows)
    rows=[]
    for case in data['cases']:
        username='eval_'+({'财务部':'finance','研发部':'dev','人力资源部':'hr','采购部':'purchase'}.get(case.get('expected_department'),'public'))
        if username not in tokens:
            res=request('POST','/api/auth/login',json={'username':username,'password':os.environ['EVAL_PASSWORD']})
            assert res.status_code==200,(res.status_code,res.text)
            tokens[username]=res.json()['token']
        anchor=turn(case['id']+'-anchor',case['anchor_question'],username) if case.get('anchor_question') else None
        row=turn(case['id'],case['question'],username,anchor['conversation_id'] if anchor else None)
        ranked=sorted([x for x in row['trace'].get('recalled',[]) if x.get('rerank_rank') is not None],key=lambda x:x['rerank_rank'])
        top5=list(dict.fromkeys(x['document_id'] for x in ranked[:5]))
        expected=set(case['expected_doc_ids'])
        checks=[]
        for cite in row['answer'].get('citations',[]):
            res=request('GET',f"/api/conversations/{row['conversation_id']}/messages/{row['answer']['id']}/citations/{cite['number']}",username)
            body=res.json()
            verified=res.status_code==200 and body.get('match')==cite['excerpt']
            relevant,points=citation_match(case,cite['document_id'],cite['excerpt'])
            checks.append(dict(number=cite['number'],document_id=cite['document_id'],excerpt=cite['excerpt'],locator=cite['locator'],source_status=res.status_code,source_match=body.get('match'),verified=verified,gold_match=relevant,semantic_points=points,correct=verified and relevant))
        row.update(category=case['category'],expected_action=case['expected_action'],expected_doc_ids=case['expected_doc_ids'],expected_answer_points=case['expected_answer_points'],expected_department=case.get('expected_department'),anchor=anchor,top5_doc_ids=top5,recall_at_5=len(expected & set(top5))/len(expected) if expected else None,citation_checks=checks)
        if hard:
            hard_metrics.annotate(row,case,fragments[case['id']])
        rows.append(row)
        (out/'results.json').write_text(json.dumps(dict(phase=args.phase,dataset=data['id'],dataset_sha256=hashlib.sha256(args.dataset.read_bytes()).hexdigest(),metrics=measured(rows) if len(rows)==len(data['cases']) else None,cases=rows),ensure_ascii=False,indent=2),encoding='utf-8')
        print(args.phase,case['id'],row['action'],row['elapsed_ms'],f"recall={row['recall_at_5']}",flush=True)
    print(json.dumps(measured(rows)),flush=True)


if __name__=='__main__':
    main()
