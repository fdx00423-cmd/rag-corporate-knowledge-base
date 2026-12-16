import os
import itertools
import unittest
from contextlib import nullcontext
from unittest.mock import Mock, patch

from fastapi.testclient import TestClient

import main
import rag
import vector_store


class VectorStoreTests(unittest.TestCase):
    def test_equal_distance_uses_chunk_id_for_every_input_permutation(self):
        metadata = {"document_id": "doc", "kb_id": "kb", "version": 1}
        hits = [{"chunk_id": identity, "excerpt": identity, "metadata": metadata, "distance": .25}
                for identity in ["c", "a", "b"]]
        by_id = {hit["chunk_id"]: [rag.VectorReference(hit["chunk_id"], "doc", "kb", 1)] for hit in hits}
        for ordered in itertools.permutations(hits):
            self.assertEqual([hit["chunk_id"] for hit in rag.merge_cohorts(ordered, by_id, 2)], ["a", "b"])

    def test_distance_precedes_chunk_id_and_near_ties_are_not_rounded(self):
        metadata = {"document_id": "doc", "kb_id": "kb", "version": 1}
        hits = [{"chunk_id": identity, "excerpt": identity, "metadata": metadata, "distance": distance}
                for identity, distance in [("a", .250000001), ("z", .25)]]
        by_id = {hit["chunk_id"]: [rag.VectorReference(hit["chunk_id"], "doc", "kb", 1)] for hit in hits}
        self.assertEqual([hit["chunk_id"] for hit in rag.merge_cohorts(hits, by_id, 2)], ["z", "a"])

    def test_managed_ties_are_canonical_and_still_override_legacy(self):
        hits, by_id = [], {}
        for identity in ["c", "a", "b"]:
            for operation in [None, "operation"]:
                reference = rag.VectorReference(identity, "doc", "kb", 1, operation, 1 if operation else None)
                metadata = {"document_id": "doc", "kb_id": "kb", "version": 1}
                if operation:
                    metadata.update(format="v2", operation_id=operation, attempt_no=1, chunk_id=identity)
                by_id[reference.physical_id] = [reference]
                hits.append(dict(chunk_id=reference.physical_id, excerpt="managed" if operation else "legacy",
                                 metadata=metadata, distance=.25 if operation else .1))
        for ordered in [hits, list(reversed(hits)), hits[2:] + hits[:2]]:
            result = rag.merge_cohorts(ordered, by_id, 2)
            self.assertEqual([hit["chunk_id"] for hit in result], ["a", "b"])
            self.assertTrue(all(hit["excerpt"] == "managed" for hit in result))









if __name__ == "__main__":
    unittest.main()
