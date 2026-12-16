from contextlib import nullcontext
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import rag
import request_timing
import vector_store


class FakeVectorQuery:
    """Deterministic authorized points in both adapter query shapes."""
    def __init__(self, count):
        self.requests = []
        self.points = []
        for index in reversed(range(count)):
            chunk = f'c{index:06}'
            document = f'd{index//100:04}'
            self.points.append(SimpleNamespace(id=vector_store.point_id(chunk),score=.8+index/(count*10),
                payload=dict(physical_id=chunk,document_id=document,kb_id='kb',version=1,excerpt=chunk)))

    def query_points(self, *args, query_filter, limit, **kwargs):
        condition = query_filter.must[0]
        identifiers = getattr(condition,'has_id',None)
        allowed = set(identifiers if identifiers is not None else condition.match.any)
        self.requests.append((len(allowed),limit,identifiers is not None))
        selected = []
        for point in self.points:
            identity = str(point.id) if identifiers is not None else point.payload['document_id']
            if identity in allowed:
                selected.append(point)
                if len(selected) == limit:
                    break
        return SimpleNamespace(points=selected)


def lookup(count, client=None, limit=12):
    client = client if client is not None else FakeVectorQuery(count)
    documents = [f'd{i:04}' for i in range((count+99)//100)]
    refs = (rag.VectorReference(f'c{i:06}',documents[i//100],'kb',1) for i in range(count))
    store = vector_store.QdrantVectorStore(None,refs,rag.merge_cohorts)
    with patch.object(vector_store.qdrant_connection,'client',return_value=nullcontext(client)):
        return store.search([1.0],documents,limit,False),client


class ShardTests(unittest.TestCase):
    def test_real_id_cap_boundaries_preserve_top_k(self):
        for count in (49999,50000,50001):
            with self.subTest(count=count):
                metrics = {}
                token = request_timing.current.set(metrics)
                try:
                    result,client = lookup(count)
                finally:
                    request_timing.current.reset(token)
                self.assertEqual([r['chunk_id'] for r in result],[f'c{i:06}' for i in range(count-1,count-13,-1)])
                self.assertEqual([h['distance'] for h in result],sorted(h['distance'] for h in result))
                self.assertEqual(len({h['chunk_id'] for h in result}),12)
                self.assertTrue(all(n<=50000 and limit<=24 for n,limit,_ in client.requests))
                self.assertEqual(metrics.get('qdrant_batched_requests',0),int(count>50000))
                if count>50000:
                    self.assertEqual(metrics['qdrant_shards'],2)
                    self.assertGreater(metrics['qdrant_slowest_shard_ms'],0)
                    self.assertTrue(all(item[2] for item in client.requests))

    def test_candidate_budget_keeps_partial_prefix_and_warns(self):
        with patch.object(vector_store,'MAX_QUERY_IDS',100), patch.object(vector_store,'MAX_SHARD_CANDIDATES',8):
            with self.assertLogs('rag',level='WARNING') as logs:
                result,client = lookup(220,limit=5)
        self.assertTrue(result.partial)
        self.assertEqual([r['chunk_id'] for r in result],[f'c{i:06}' for i in range(99,94,-1)])
        self.assertEqual(len(client.requests),1)
        self.assertIn('reason=index_query_candidate_budget partial=true',logs.output[0])
