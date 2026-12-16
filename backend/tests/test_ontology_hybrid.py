import json
import os
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import access
import business_facts as bf
import citations
import confidence
import db
import graph_pipeline
import main
import ontology_retrieval as retrieval
import ontology_store
import rag
import test_business_decisions as business
import test_ontology


QUERY = "设备采购单所在流程由谁审批？"
FIRST = "设备采购单 | 所属流程 | 采购流程"
SECOND = "采购流程由采购部审批。"
MATERIAL = "采购流程需要报价清单。"


class HybridTests(unittest.TestCase):
    auth = test_ontology.OntologyTests.auth
    scope = access.Scope("user", "运维部")

    def setUp(self):
        self.enterContext(patch.dict(os.environ, {"KB_ONTOLOGY_RECALL":"true", "KB_ONTOLOGY_SPLIT":"true",
                                                  "KB_SEMANTIC_RERANK_ENABLED":"false"}))
        business.BusinessTests.setUp(self)
        self.insert("流程清单", FIRST)
        self.insert("流程制度", SECOND + MATERIAL)

    def insert(self, name, text):
        with db.connect() as c:
            business.insert_doc(c, name, text)
        ontology_store.backfill()

    def resolve(self, text=QUERY, who=2):
        reply = self.client.post("/api/ontology/resolve", headers=self.auth(who), json=dict(kb_id="kb",text=text))
        self.assertEqual(reply.status_code, 200, reply.text)
        return reply.json()

    def test_split_exact_original_offsets_and_vector_links(self):
        doc = dict(id="x",filename="x.md",version=1,content=(" " + SECOND + " " + MATERIAL).encode())
        parts = rag.document_parts(doc)
        self.assertEqual([p[2] for p in parts], [SECOND,MATERIAL])
        for key, encoded, text, digest, loc in parts:
            self.assertEqual(doc["content"].decode()[loc["start"]:loc["end"]], text)
            self.assertIn("BusinessEntity:kb:", rag.entity_metadata("kb",text)["ontology_entities"])
        with patch.dict(os.environ, {"KB_ONTOLOGY_SPLIT":"false"}):
            self.assertEqual(len(rag.document_parts(doc)),1)
        for extra in ("特殊情况除外。", "差旅住宿费上限为500元，由财务部复核。", "材料保留2天，由业务部归档。"):
            self.assertFalse(bf.clause_spans(SECOND+extra))

    def test_two_questions_and_per_hop_sources(self):
        for question, answer in [(QUERY,"采购部"),("设备采购单所属流程需要哪些材料？","报价清单")]:
            link, = self.resolve(question)["links"]
            self.assertEqual(link["target"],answer)
            self.assertEqual([r["citation"]["document_id"] for r in link["proof"]],["流程清单","流程制度"])
            for step in link["proof"]:
                r = self.client.get(step["citation"]["preview_url"],headers=self.auth(2))
                self.assertEqual(r.json()["match"],step["citation"]["excerpt"])
        with db.connect() as c:
            c.execute("UPDATE documents SET classification='restricted' WHERE id='流程制度'")
        self.assertFalse(self.resolve()["links"])
        self.assertTrue(self.resolve(who=1)["links"])

    def test_open_vocabulary_paths_keep_all_witnesses_and_reject_ambiguous_hops(self):
        self.insert("部件清单", "导轨组件 | 配套机型 | 云岭甲")
        self.insert("机型目录", "云岭甲 | 服务商 | 海星公司")
        self.insert("网点目录", "海星公司 | 服务点 | 南区站")
        text = "导轨组件 → 配套机型 → 服务商 → 服务点"
        edge, = self.resolve(text)["links"]
        self.assertEqual(edge["target"], "南区站")
        self.assertEqual([s["citation"]["document_id"] for s in edge["proof"]],
                         ["部件清单", "机型目录", "网点目录"])
        self.assertEqual(self.resolve("导轨组件->配套机型")["links"][0]["target"], "云岭甲")
        with db.connect() as conn:
            resolved = retrieval.for_query(conn, "kb", self.scope, text)
            self.assertEqual(len(resolved.hits(.75)), 3)
            conn.execute("UPDATE documents SET classification='restricted' WHERE id='机型目录'")
        self.assertFalse(self.resolve(text)["links"])
        self.assertTrue(self.resolve(text, who=1)["links"])
        self.insert("备选机型", "导轨组件 | 配套机型 | 云岭乙")
        self.assertFalse(self.resolve(text, who=1)["links"])
        self.assertIsNone(bf.question("导轨组件→配套机型→服务商→服务点→城市→省份→区域"))

    def retrieve(self):
        trace = {}
        with db.connect() as c:
            def hit(text, distance):
                r = c.execute("SELECT * FROM document_chunks WHERE excerpt=?", (text,)).fetchone()
                return dict(chunk_id=r["chunk_id"],excerpt=text,distance=distance,
                            metadata=dict(document_id=r["document_id"],kb_id="kb",version=1))
            with patch.object(rag, "search", return_value=[hit(MATERIAL,0.01),hit(SECOND,0.43)]):
                candidates, _ = citations.retrieve(c,"kb",self.scope,[0.1],trace,query=QUERY)
        ranked = confidence.rerank(candidates,QUERY,.75)
        chosen = main.prepare_generation_evidence(confidence.select_evidence(ranked,question=QUERY),QUERY)
        graph_pipeline.annotate_trace(trace,ranked,chosen)
        return ranked,chosen,trace

    def test_fuse_vector_and_ontology_without_inflating_confidence(self):
        ranked, chosen, trace = self.retrieve()
        self.assertEqual([ranked[n]["excerpt"] for n in (1,2)], [FIRST,SECOND])
        self.assertEqual(ranked[2]["distance"], .43)
        self.assertEqual(ranked[1]["retrieval"], 0)
        self.assertEqual(trace["ontology"]["predicates"], ["所属流程","审批方"])
        self.assertEqual(sorted(e["ontology_step"] for e in trace["recalled"] if "ontology_step" in e), [1,2])
        prompt = json.loads(main.answer_prompt(QUERY,chosen)[1][1])
        self.assertEqual(prompt["relation_path"]["evidence"],[1,2])
        partial = [{"valid":True, "chunk_ids":[chosen[2]["chunk_id"]], "quote":SECOND}]
        score = confidence.assess(QUERY,QUERY,False,chosen,partial,"verified",confidence.Settings(v2_enabled=True))
        self.assertIn("ontology_incomplete",score["gates"])
        self.assertEqual(score["level"],"low")
        with patch.dict(os.environ, {"KB_ONTOLOGY_RECALL":"false"}):
            ranked,_,trace = self.retrieve()
            self.assertNotIn("ontology",trace)
            self.assertFalse(any("_ontology" in e for e in ranked.values()))

    def validate(self, chosen, numbers):
        raw = json.dumps({"segments":[dict(citations=[n],text=chosen[n]["excerpt"]) for n in numbers]})
        with db.connect() as c, patch.object(rag,"vector_store") as store:
            store.return_value.get_chunks.return_value = {v["chunk_id"]:(v["excerpt"],None) for v in chosen.values()}
            return citations.validate(c,"kb",self.scope,raw,chosen)

    def test_partial_proof_or_new_conflict_blocks_publication(self):
        _, chosen, _ = self.retrieve()
        self.assertEqual(self.validate(chosen,[1,2])[2],"verified")
        self.assertEqual(self.validate(chosen,[2])[2],"unverified")
        self.insert("另一版","采购流程由行政部审批。")
        self.assertEqual(self.validate(chosen,[1,2])[2],"unverified")
        with db.connect() as conn:
            self.assertEqual(retrieval.for_query(conn,"kb",self.scope,QUERY).status,"conflict")
        self.assertNotIn("行政部",str(self.resolve()))

    def test_inactive_and_missing_steps(self):
        self.insert("过期","有效期至：2020-01-01\n\n采购流程由行政部审批。")
        self.assertEqual(self.resolve()["links"][0]["target"],"采购部")
        with db.connect() as c:
            c.execute("UPDATE documents SET version=2 WHERE id='流程制度'")
        self.assertFalse(self.resolve()["links"])
        self.assertFalse(self.resolve("采购流程由谁审批？")["links"])

    def test_rule_preview_is_read_only_and_scoped(self):
        q="我出差住酒店花了650元，能报销吗？"
        item, = self.resolve(q)["links"]
        self.assertNotIn("rule_id", item)
        self.assertEqual(item["comparison"]["difference"],"150")
        self.assertEqual(item["comparison"]["department"],"财务部")
        self.assertIn("rule_id",self.resolve(q,who=1)["links"][0])
        self.assertFalse(self.resolve("差旅住宿费500元超标吗？")["links"][0]["comparison"]["breach"])
        self.assertFalse(self.resolve("差旅住宿费650万元超标吗？")["links"])
        self.assertFalse(self.resolve("采购报价数量2.5家够吗？")["links"])
        self.assertEqual(self.resolve("采购报价数量2家够吗？")["links"][0]["comparison"]["difference"],"1")
        with db.connect() as c:
            self.assertFalse(c.execute("SELECT 1 FROM ontology_tasks").fetchone())
            c.execute("UPDATE documents SET classification='restricted' WHERE id='财务部规则'")
        self.assertFalse(self.resolve(q)["links"])

    def test_qdrant_sql_scope_and_real_point_readback(self):
        from contextlib import nullcontext
        from qdrant_client import QdrantClient
        from qdrant_client.models import Distance, VectorParams
        import qdrant_connection
        import vector_store

        client = QdrantClient(":memory:")
        self.addCleanup(client.close)
        client.create_collection(vector_store.COLLECTION_NAME, vectors_config=VectorParams(size=2, distance=Distance.COSINE))
        with (patch.object(qdrant_connection, "client", side_effect=lambda **kw: nullcontext(client)),
              patch.object(rag,"embeddings") as embeddings):
            # Force the nearest point to be irrelevant, the first step to miss and the second to match.
            vectors = {FIRST:[0.,1.], SECOND:[.8,.6], MATERIAL:[1.,0.]}
            embeddings.return_value.embed_documents.side_effect = lambda texts: [vectors[t] for t in texts]
            with db.connect() as c:
                docs = [dict(r) for r in c.execute("SELECT * FROM documents WHERE id IN ('流程清单','流程制度')")]
            for doc in docs:
                rag.index_document(doc)
            points = rag.vector_store().list_points(kb_id="kb")
            self.assertEqual(len(points),3)
            self.assertTrue(all(json.loads(p["metadata"]["ontology_entities"]) for p in points))
            with db.connect() as c:
                def retrieve():
                    found, _ = citations.retrieve(c,"kb",self.scope,[1.,0.],{},limit=2,query=QUERY)
                    return confidence.rerank(found,QUERY,.75)
                ranked = retrieve()
                self.assertEqual(ranked[1]["retrieval_kind"], "ontology_chain")
                self.assertAlmostEqual(ranked[2]["distance"],.2,places=5)
                raw = json.dumps({"segments":[dict(citations=[n],span=1) for n in (1,2)]})
                self.assertEqual(citations.validate(c,"kb",self.scope,raw,ranked)[2],"verified")
                c.execute("UPDATE documents SET classification='restricted' WHERE id='流程制度'")
                self.assertFalse(any(v["document_id"]=="流程制度" for v in retrieve().values()))
                self.assertEqual(citations.validate(c,"kb",self.scope,raw,ranked)[2],"unverified")

    def test_stream_real_retrieval_and_two_dependencies(self):
        with db.connect() as conn:
            conn.execute("INSERT INTO conversations(id,user_id,kb_id) VALUES('hybrid',2,'kb')")
            chunks = {r[0]:(r[1],None) for r in conn.execute("SELECT chunk_id,excerpt FROM document_chunks")}

        async def embed(query):
            return [0.1]

        async def generate(*args, **kwargs):
            yield SimpleNamespace(text=json.dumps({"segments":[dict(span=1,citations=[1]),dict(span=1,citations=[2])]}))

        with (patch.dict(os.environ, {"KB_CACHE_ENABLED":"false","KB_FEEDBACK_ENABLED":"true"}),
              patch.object(rag,"embeddings") as embeddings, patch.object(rag,"chat_model") as model,
              patch.object(rag,"search",return_value=[]),patch.object(rag,"vector_store") as store):
            store.return_value.get_chunks.return_value = chunks
            embeddings.return_value.aembed_query.side_effect = embed
            model.return_value.bind.return_value.astream.side_effect = generate
            r = self.client.post("/api/conversations/hybrid/stream",headers=self.auth(2),json={"content":QUERY})
        self.assertIn("event: done",r.text,r.text)
        message = json.loads(r.text.split("event: done\ndata: ")[1].split("\n")[0])
        self.assertEqual(message["citation_status"],"verified",message)
        self.assertEqual(len(message["citations"]),2)
        with db.connect() as c:
            rows = c.execute("SELECT DISTINCT document_id FROM answer_dependencies WHERE answer_message_id=?",
                             (message["id"],))
            self.assertEqual({r[0] for r in rows},{"流程清单","流程制度"})
