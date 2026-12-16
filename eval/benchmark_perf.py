"""Preregistered, model-free SQL, PDF and vector benchmarks."""

from argparse import ArgumentParser
from contextlib import closing
import ctypes
from ctypes import wintypes
import gc
import importlib.util
import io
import json
from pathlib import Path
from statistics import median
import sys
from tempfile import TemporaryDirectory
from time import perf_counter_ns
from unittest.mock import patch

REPO=Path(__file__).resolve().parents[1]
sys.path[:0]=[str(REPO/'backend'),str(REPO/'backend/tests'),str(REPO/'eval')]
from analyze_temporal_applicability import table
import citations
import db
import freshness
import semantic_cache
import source_cache
import sources
from run_temporal_applicability import dump
from test_perf_vector_shards import FakeVectorQuery, lookup


def load(name, file):
    spec=importlib.util.spec_from_file_location(name,file)
    module=importlib.util.module_from_spec(spec)
    sys.modules[name]=module
    spec.loader.exec_module(module)
    return module


def measure(callback, samples):
    values=[]
    for _ in range(samples):
        start=perf_counter_ns()
        result=callback()
        values.append((perf_counter_ns()-start)/1_000_000)
    return result,values


def rss():
    if sys.platform=='win32':
        class ProcessMemoryCounters(ctypes.Structure):
            _fields_=[('cb',wintypes.DWORD),('PageFaultCount',wintypes.DWORD), *[
                (name,ctypes.c_size_t) for name in ('PeakWorkingSetSize','WorkingSetSize','QuotaPeakPagedPoolUsage',
                 'QuotaPagedPoolUsage','QuotaPeakNonPagedPoolUsage','QuotaNonPagedPoolUsage','PagefileUsage','PeakPagefileUsage')]]
        count=ProcessMemoryCounters()
        count.cb=ctypes.sizeof(count)
        get_process=ctypes.windll.kernel32.GetCurrentProcess
        get_process.restype=wintypes.HANDLE
        get_memory=ctypes.windll.psapi.GetProcessMemoryInfo
        get_memory.argtypes=(wintypes.HANDLE,ctypes.POINTER(ProcessMemoryCounters),wintypes.DWORD)
        assert get_memory(get_process(),ctypes.byref(count),count.cb)
        return count.WorkingSetSize
    with open('/proc/self/status',encoding='utf-8') as status:
        return int(next(line for line in status if line.startswith('VmRSS:')).split()[1])*1024


def make_pdf():
    from pypdf import PdfWriter
    from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject
    writer=PdfWriter()
    def dictionary(**values):
        return DictionaryObject({NameObject('/'+key):value for key,value in values.items()})
    font=dictionary(Type=NameObject('/Font'),Subtype=NameObject('/Type1'),BaseFont=NameObject('/Helvetica'))
    for page_number in range(1,11):
        page=writer.add_blank_page(width=612,height=792)
        page[NameObject('/Resources')]=dictionary(Font=dictionary(F1=font))
        payload=DecodedStreamObject()
        text=' '.join(f'0 -12 Td (Synthetic passage {page_number}-{line} reference.) Tj' for line in range(50))
        payload.set_data(f'BT /F1 10 Tf 36 756 Td {text} ET'.encode())
        page[NameObject('/Contents')]=writer._add_object(payload)
    output=io.BytesIO()
    writer.write(output)
    return output.getvalue()


def seed(sql, kb, count):
    sql.execute('INSERT INTO knowledge_bases(id,name,description) VALUES(?,?,?)',(kb,kb,''))
    sql.executemany('INSERT INTO documents(id,kb_id,filename,content,status,source_indexed) VALUES(?,?,?,?,?,?)',
                    ((f'{kb}-{i}',kb,'fixture.txt',f'Synthetic {i}.\n\n'.encode()+b'X'*32760,'ready',1) for i in range(count)))
    sql.executemany('''INSERT INTO document_chunks(chunk_id,document_id,version,locator,excerpt,digest,indexed_at)
        VALUES(?,?,1,'{}','fixture','digest','2026-12-02')''',
        ((f'{kb}-{i}-{chunk}',f'{kb}-{i}') for i in range(count) for chunk in range(12)))


def run(baseline, output):
    old_cache=load('baseline_semantic_cache',baseline/'semantic_cache.py')
    old_freshness=load('baseline_freshness',baseline/'freshness.py')
    old_citations=load('baseline_citations',baseline/'citations.py')
    old_vectors=load('baseline_vector_store',baseline/'vector_store.py')
    rows=[]
    raw={}
    output.mkdir(exist_ok=True)
    with TemporaryDirectory() as tmp, patch.object(db,'DATA',Path(tmp)):
        db.init()
        with db.connect() as sql:
            for count in (100,500,1000):
                seed(sql,f'kb{count}',count)
            pdf=make_pdf()
            sql.execute("INSERT INTO documents(id,kb_id,filename,content) VALUES('pdf','kb100','example.pdf',?)",(pdf,))
        for count in (100,500,1000):
            kb=f'kb{count}'
            with db.connect() as sql:
                sql.execute('BEGIN')
                original,old_samples=measure(lambda:old_cache.knowledge_revision(sql,kb),31)
                first,cold=measure(lambda:semantic_cache.knowledge_revision(sql,kb),1)
                optimized,warm=measure(lambda:semantic_cache.knowledge_revision(sql,kb),101)
                before,before_fresh=measure(lambda:old_freshness.capture_knowledge(sql,kb,'user'),7)
                initial,initial_fresh=measure(lambda:freshness.capture_knowledge(sql,kb,'user'),1)
                after,after_fresh=measure(lambda:freshness.capture_knowledge(sql,kb,'user'),31)
            assert original==first==optimized and before==initial==after
            with db.connect() as sql:
                sql.execute('BEGIN IMMEDIATE')
                sql.execute('UPDATE documents SET content=?,version=version+1 WHERE id=?',(b'changed',kb+'-1'))
                freshness.next_change_seq(sql,kb)
                changed,change=measure(lambda:freshness.capture_knowledge(sql,kb,'user'),1)
                assert changed==old_freshness.capture_knowledge(sql,kb,'user') and changed['fingerprint']!=after['fingerprint']
                sql.rollback()
            raw[f'knowledge_{count}']=dict(baseline=old_samples,cold=cold,warm=warm,old_freshness=before_fresh,
                cold_freshness=initial_fresh,warm_freshness=after_fresh,post_edit_freshness=change)
            rows.append(dict(scenario=f'knowledge_revision_{count}',baseline_ms=median(old_samples),candidate_ms=median(warm),
                cold_ms=cold[0],passed=median(warm)<=.30*median(old_samples),identical=True))
            rows.append(dict(scenario=f'freshness_{count}',baseline_ms=median(before_fresh),candidate_ms=median(after_fresh),
                cold_ms=initial_fresh[0],post_edit_ms=change[0],identical=True))
        locator=dict(kind='page',page_no=5,start=0,end=len('Synthetic passage 5-0 reference.'))
        quote='Synthetic passage 5-0 reference.'
        doc=dict(document_id='pdf',filename='example.pdf',chunk_id='pdf-chunk')
        from snapshot_cache import BoundedCache
        with db.connect() as sql:
            sql.execute('BEGIN')
            before,single=measure(lambda:old_citations.context(sql,doc,locator,quote),13)
            assert before and before['match']==quote
            _,twelve=measure(lambda:[old_citations.context(sql,doc,locator,quote) for _ in range(12)],9)
            after,optimized=parse_repeated(sql,doc,locator,quote,BoundedCache)
        assert after==[before]*12
        raw['pdf']=dict(single=single,baseline_12=twelve,candidate_12=optimized)
        rows.extend([dict(scenario='pdf_10_pages_single_baseline',baseline_ms=median(single)),
                     dict(scenario='pdf_10_pages_12_reads',baseline_ms=median(twelve),candidate_ms=median(optimized),
                          parse_calls=1,passed=median(optimized)<=.40*median(twelve),identical=True)])

        warm50=None
        for count in (50000,100000):
            client=FakeVectorQuery(count)
            def query(module):
                client.requests.clear()
                from test_perf_vector_shards import vector_store
                with patch.object(vector_store,'QdrantVectorStore',module.QdrantVectorStore):
                    return lookup(count,client)[0]
            # Save the unpatched class by using the baseline module first, and the actual adapter separately.
            before,before_samples=measure(lambda:query(old_vectors),7)
            after,after_samples=measure(lambda:lookup(count,client)[0],7)
            # Fake client retains calls for all candidate samples until the next case.
            query_count=len(client.requests)//7
            assert [hit['chunk_id'] for hit in after]==[f'c{i:06}' for i in range(count-1,count-13,-1)]
            raw[f'vector_{count}']=dict(baseline=before_samples,candidate=after_samples)
            current=median(after_samples)
            if count==50000:
                warm50=current
                passed=before==after and current<=1.25*median(before_samples)
            else:
                passed=not before and query_count<=2 and current<=max(3*warm50,1500)
            rows.append(dict(scenario=f'vector_{count}',baseline_ms=median(before_samples),candidate_ms=current,
                baseline_hits=len(before),candidate_hits=len(after),candidate_queries=query_count,passed=passed))

        memory=[]
        for window in range(6):
            with db.connect() as sql:
                sql.execute('BEGIN IMMEDIATE')
                for index in range(1000):
                    identity=f'kb1000-{index}'
                    if index%100==0:
                        sql.execute('UPDATE documents SET version=version+1,content=? WHERE id=?',
                                    (f'Changed {window}.\n\n'.encode()+b'X'*32760,identity))
                        freshness.next_change_seq(sql,'kb1000')
                        semantic_cache.knowledge_revision(sql,'kb1000')
                        freshness.capture_knowledge(sql,'kb1000','user')
                    source_cache.document_sections(sql,identity)
            gc.collect()
            memory.append(dict(window=window,rss_bytes=rss(),parsed_entries=source_cache._parsed.usage()[0],
                parsed_estimated_bytes=source_cache._parsed.usage()[1],document_hash_entries=freshness._content_hashes.usage()[0],
                knowledge_revisions=semantic_cache._knowledge_revisions.usage()[0],knowledge_fingerprints=freshness._knowledge_fingerprints.usage()[0]))
        memory_pass=(memory[-1]['rss_bytes']-memory[-3]['rss_bytes']<=8*1024*1024 and
                     memory[-1]['rss_bytes']-memory[0]['rss_bytes']<=16*1024*1024)
    table(output/'microbench.csv',rows)
    dump(output/'microbench-raw.json',raw)
    dump(output/'rss.json',dict(passed=memory_pass,windows=memory))
    verdict=all(r.get('passed',True) for r in rows) and memory_pass
    dump(output/'microbench-decision.json',dict(passed=verdict,rows=rows,memory_passed=memory_pass))
    print(json.dumps(dict(passed=verdict,rows=rows,memory=memory),ensure_ascii=False,indent=2))
    return verdict


def parse_repeated(sql,doc,locator,quote,cache_type):
    samples=[]
    for _ in range(9):
        with patch.object(source_cache,'_parsed',cache_type(128,16*1024*1024)):
            with patch.object(sources,'sections',wraps=sources.sections) as parse:
                result,elapsed=measure(lambda:[citations.context(sql,doc,locator,quote) for _ in range(12)],1)
                assert parse.call_count==1
                samples.extend(elapsed)
    return result,samples


if __name__=='__main__':
    parser=ArgumentParser(description=__doc__)
    parser.add_argument('--baseline',type=Path,required=True)
    parser.add_argument('--output',type=Path,required=True)
    args=parser.parse_args()
    raise SystemExit(0 if run(args.baseline,args.output) else 1)
