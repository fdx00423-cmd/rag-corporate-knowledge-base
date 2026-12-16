"""Explicit stream/graph cache differences and hit-time revocation checks."""
import unittest

import db
import test_cache
import test_graph_pipeline


class CacheEntryPointContract(unittest.TestCase):
    quote = test_cache.CacheTests.quote
    question = test_cache.CacheTests.question
    setUp = test_cache.CacheTests.setUp
    call = test_cache.CacheTests.call
    ask = test_cache.CacheTests.ask
    new_graph = test_graph_pipeline.GraphPipelineTests.new_graph
    events = test_graph_pipeline.GraphPipelineTests.events

    def test_stream_hits_but_optional_graph_executes_generation(self):
        _, first = self.ask()
        _, cached = self.ask()
        self.assertEqual(cached['cache']['match'], 'exact')
        self.assertEqual(self.model_calls, 1)
        path = self.new_graph()
        graph = self.events(path + '/stream', json={'content': self.question})['done']
        self.assertNotIn('cache', graph)
        self.assertEqual(self.model_calls, 2)
        self.assertEqual((graph['content'], graph['citations'], graph['disposition']),
                         (first['content'], first['citations'], first['disposition']))

    def test_hit_rechecks_sql_access_and_current_document_revision(self):
        self.ask()
        _, cached = self.ask()
        self.assertIn('cache', cached)
        # Change SQL directly without eager cache eviction: namespace and hit
        # verification must still fail closed, independent of write-side purge.
        with db.connect() as c:
            c.execute("UPDATE documents SET department='财务部' WHERE id='doc'")
        _, forbidden = self.ask()
        self.assertNotIn('cache', forbidden)
        self.assertEqual(forbidden['disposition']['type'], 'refuse')
        self.assertEqual(forbidden['citations'], [])
        with db.connect() as c:
            c.execute("UPDATE documents SET department=NULL,index_generation='rev-new' WHERE id='doc'")
        _, changed = self.ask()
        self.assertNotIn('cache', changed)
        self.assertEqual(changed['disposition']['type'], 'answer')
        self.assertEqual(self.model_calls, 2)
