import os
import unittest
from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import Mock, patch

import qdrant_connection
import rag
import vector_store as storage


class QdrantSearchTests(unittest.TestCase):
    def setUp(self):
        self.connection = Mock()
        self.client = self.enterContext(patch.object(qdrant_connection, "client", return_value=nullcontext(self.connection)))
        self.enterContext(patch.dict(os.environ, {"RAG_MAX_DISTANCE": "0.75"}))

    @staticmethod
    def point(reference, score, **extra):
        metadata = {"document_id": reference.document_id, "kb_id": reference.kb_id, "version": reference.version,
                    "physical_id": reference.physical_id, "chunk_id": reference.chunk_id,
                    "excerpt": reference.chunk_id + " excerpt", "filename": "file.txt", "classification": "shared",
                    "locator": '{"kind":"paragraph","paragraph":1}'}
        if reference.operation_id is not None:
            metadata.update(format="v2", operation_id=reference.operation_id, attempt_no=reference.attempt_no)
        return SimpleNamespace(payload={**metadata, **extra}, score=score)

    def store(self, references, merge=rag.merge_cohorts):
        return storage.QdrantVectorStore(None, references, merge)

    def test_fixed_scores_map_to_cosine_distance_and_hits(self):
        references = [rag.VectorReference(str(i), "doc", "kb", 1) for i in range(5)]
        scores = [1., .75, .25, 0., -1.]
        points = [self.point(ref, score) for ref, score in zip(references, scores)]
        self.connection.query_points.return_value.points = points
        for include_filtered in [True, False]:
            with self.subTest(include_filtered=include_filtered):
                observed = self.store(references).search([1., 0.], ["doc"], 5, include_filtered)
                self.assertEqual([hit["distance"] for hit in observed], [0., .25, .75, 1., 2.] if include_filtered else [0., .25, .75])
                self.assertTrue(all(set(hit) == {"chunk_id", "excerpt", "metadata", "distance"} for hit in observed))

    def test_request_uses_only_document_filter_and_never_physical_ids_or_score_cutoff(self):
        reference = rag.VectorReference("private-physical-id", "doc", "kb", 1)
        self.connection.query_points.return_value.points = [self.point(reference, .5)]
        result = self.store([reference]).search([1., 0.], ["doc"], 5, True)
        args = self.connection.query_points.call_args
        self.assertEqual(args.args, (storage.COLLECTION_NAME,))
        self.assertEqual(args.kwargs["query"], [1., 0.])
        self.assertEqual(args.kwargs["limit"], 10)
        query_filter = args.kwargs["query_filter"]
        self.assertEqual(query_filter.model_dump(exclude_none=True),
                         {"must": [{"key": "document_id", "match": {"any": ["doc"]}}]})
        self.assertNotIn("score_threshold", args.kwargs)
        self.assertNotIn("private-physical-id", str(args))
        self.assertEqual(result[0]["metadata"], self.connection.query_points.return_value.points[0].payload)

    def test_reference_stream_is_consumed_once_and_existing_id_map_is_passed_to_merge(self):
        reference = rag.VectorReference("chunk", "doc", "kb", 1, "op", 1)
        visits = []

        def references():
            visits.append(reference)
            yield reference

        maps = []
        def merge(hits, by_id, limit):
            maps.append(by_id)
            self.assertEqual(hits[0]["chunk_id"], reference.physical_id)
            return rag.merge_cohorts(hits, by_id, limit)

        self.connection.query_points.return_value.points = [self.point(reference, .9)]
        store = self.store(references(), merge)
        self.client.assert_not_called()
        self.assertEqual(visits, [])
        hits = store.search([1.], ["doc"], 5, True)
        self.assertEqual(visits, [reference])
        self.assertTrue(all(by_id is maps[0] for by_id in maps))
        self.assertEqual(maps[0], {reference.physical_id: [reference]})
        self.assertEqual(hits[0]["chunk_id"], "chunk")

    def test_over_1000_document_ids_query_in_batches_then_globally_rank_and_deduplicate(self):
        documents = [f"doc-{i}" for i in range(1001)]
        one = rag.VectorReference("one", documents[0], "kb", 1)
        two = rag.VectorReference("two", documents[-1], "kb", 1)
        self.connection.query_points.side_effect = [SimpleNamespace(points=[self.point(one, .6)]),
                                                     SimpleNamespace(points=[self.point(two, .9), self.point(one, .6)])]
        hits = self.store([one, two]).search([1.], documents + [documents[0]], 5, True)
        self.assertEqual([hit["chunk_id"] for hit in hits], ["two", "one"])
        calls = self.connection.query_points.call_args_list
        self.assertEqual(len(calls), 2)
        batches = [call.kwargs["query_filter"].must[0].match.any for call in calls]
        self.assertEqual([len(batch) for batch in batches], [1000, 1])
        self.assertEqual([doc for batch in batches for doc in batch], documents)
        self.assertTrue(all("score_threshold" not in call.kwargs for call in calls))

    def test_stale_points_cannot_fill_first_page_and_hide_published_cohort(self):
        reference = rag.VectorReference("chunk", "doc", "kb", 1, "published", 1)
        stale = rag.VectorReference("chunk", "doc", "kb", 1, "old", 1)
        self.connection.query_points.side_effect = [SimpleNamespace(points=[self.point(stale, 1.), self.point(stale, .99)]),
                                                     SimpleNamespace(points=[self.point(reference, .8)])]
        hits = self.store([reference]).search([1.], ["doc"], 1, True)
        self.assertEqual([hit["chunk_id"] for hit in hits], ["chunk"])
        self.assertEqual(hits[0]["metadata"]["operation_id"], "published")
        self.assertEqual([call.kwargs["offset"] for call in self.connection.query_points.call_args_list], [0, 0])
        self.assertEqual([call.kwargs["limit"] for call in self.connection.query_points.call_args_list], [2, 4])

    def test_enough_published_hits_do_not_stop_before_remaining_equal_score_candidates(self):
        refs = [rag.VectorReference(identity, 'doc', 'kb', 1, 'published', 1) for identity in ['a', 'b', 'c']]
        old = rag.VectorReference('old', 'doc', 'kb', 1, 'retired', 1)
        self.connection.query_points.side_effect = [
            SimpleNamespace(points=[self.point(refs[1], .9), self.point(old, .9),
                                    self.point(refs[2], .9), self.point(old, .9)]),
            SimpleNamespace(points=[self.point(refs[1], .9), self.point(old, .9), self.point(refs[0], .9),
                                    self.point(refs[2], .9), self.point(old, .9)])]
        hits = self.store(refs).search([1.], ['doc'], 2, False)
        self.assertEqual([hit['chunk_id'] for hit in hits], ['a', 'b'])
        self.assertEqual([call.kwargs['offset'] for call in self.connection.query_points.call_args_list], [0, 0])
        self.assertEqual([call.kwargs['limit'] for call in self.connection.query_points.call_args_list], [4, 8])
        self.assertTrue(all('score_threshold' not in call.kwargs
                            for call in self.connection.query_points.call_args_list))

    def test_full_page_below_selected_cutoff_stops_without_extra_query(self):
        refs = [rag.VectorReference(identity, 'doc', 'kb', 1, 'published', 1) for identity in ['a', 'b', 'c', 'd']]
        self.connection.query_points.return_value.points = [self.point(ref, score) for ref, score in zip(refs, [.99, .9, .8, .7])]
        hits = self.store(refs).search([1.], ['doc'], 2, True)
        self.assertEqual([hit['chunk_id'] for hit in hits], ['a', 'b'])
        self.connection.query_points.assert_called_once()

    def test_wrong_document_version_or_attempt_and_malformed_payloads_do_not_escape_validation(self):
        reference = rag.VectorReference("chunk", "doc", "kb", 1, "published", 1)
        self.connection.query_points.return_value.points = [self.point(reference, 1., document_id="forbidden"),
            self.point(reference, .95, version=2), self.point(reference, .9, attempt_no=2),
            SimpleNamespace(payload=None, score=1.), SimpleNamespace(payload={}, score=1.), self.point(reference, .7)]
        hits = self.store([reference]).search([1.], ["doc"], 5, True)
        self.assertEqual(len(hits), 1)
        self.assertAlmostEqual(hits[0]["distance"], .3)

    def test_tie_prefix_growth_stops_at_twenty_times_limit_and_logs_truncation(self):
        for limit in [1, 12]:
            with self.subTest(limit=limit):
                self.connection.reset_mock()
                refs = [rag.VectorReference(f'chunk-{index:04}', 'doc', 'kb', 1) for index in range(20 * limit + 1)]
                self.connection.query_points.side_effect = lambda *args, **kwargs: SimpleNamespace(
                    points=[self.point(ref, .9) for ref in refs[:kwargs['limit']]])
                with self.assertLogs(rag.log, 'WARNING') as events:
                    hits = self.store(refs).search([1.], ['doc'], limit, False)
                windows = [call.kwargs['limit'] for call in self.connection.query_points.call_args_list]
                self.assertEqual(windows, [2 * limit, 4 * limit, 8 * limit, 16 * limit, 20 * limit])
                self.assertTrue(all(call.kwargs['offset'] == 0 for call in self.connection.query_points.call_args_list))
                self.assertEqual([hit['chunk_id'] for hit in hits], [ref.chunk_id for ref in refs[:limit]])
                self.assertIn('reason=tie_window_exceeded', events.output[0])
                self.assertIn(f'max_window={20 * limit}', events.output[0])

    def test_cap_returns_latest_prefix_without_accumulating_displaced_earlier_hits(self):
        first, final = [rag.VectorReference(name, 'doc', 'kb', 1) for name in ['a', 'b']]
        retired = [rag.VectorReference(str(index), 'doc', 'kb', 1, 'retired', 1) for index in range(20)]
        def query(*args, **kwargs):
            width = kwargs['limit']
            visible = final if width == 20 else first
            return SimpleNamespace(points=[self.point(visible, .9)] + [self.point(ref, .9) for ref in retired[:width - 1]])
        self.connection.query_points.side_effect = query
        with self.assertLogs(rag.log, 'WARNING'):
            hits = self.store([first, final]).search([1.], ['doc'], 1, True)
        self.assertEqual([hit['chunk_id'] for hit in hits], ['b'])

    def test_managed_cohort_override_precedes_threshold_filtering(self):
        legacy = rag.VectorReference("chunk", "doc", "kb", 1)
        managed = rag.VectorReference("chunk", "doc", "kb", 1, "op", 1)
        self.connection.query_points.return_value.points = [self.point(legacy, .9), self.point(managed, .1)]
        self.assertEqual(self.store([legacy, managed]).search([1.], ["doc"], 5, False), [])
        hits = self.store([legacy, managed]).search([1.], ["doc"], 5, True)
        self.assertEqual(hits[0]["metadata"]["format"], "v2")
        self.assertEqual(hits[0]["distance"], .9)

    def test_reference_cap_queries_only_sql_ids_even_with_forged_payloads(self):
        refs = [rag.VectorReference(str(i), 'doc', 'kb', 1) for i in range(3)]
        points = [self.point(ref, .6 + i / 10) for i, ref in enumerate(refs)]
        for point, reference in zip(points, refs, strict=True):
            point.id = storage.point_id(reference.physical_id)
        forged = self.point(refs[0], .99)
        forged.id = storage.point_id('not-sql-authorized')
        self.connection.query_points.side_effect = [SimpleNamespace(points=[forged,*points[:2]]),
                                                     SimpleNamespace(points=[points[2]])]
        with patch.object(storage, 'MAX_QUERY_IDS', 2), self.assertLogs(rag.log, 'INFO') as events:
            hits = self.store(iter(refs)).search([1.], ['doc'], 5, True)
        self.assertEqual([hit['chunk_id'] for hit in hits], ['2','1','0'])
        self.assertEqual(self.connection.query_points.call_count,2)
        self.assertIn('qdrant_shards=2',events.output[0])

    def test_empty_document_or_reference_scope_performs_no_storage_io(self):
        def forbidden():
            self.fail("Empty document scope consumed references")
            yield

        self.assertEqual(self.store(forbidden()).search([1.], [], 5, False), [])
        self.assertEqual(self.store([]).search([1.], ["doc"], 5, False), [])
        self.client.assert_not_called()


if __name__ == "__main__":
    unittest.main()
