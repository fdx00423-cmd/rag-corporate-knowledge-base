"""Vector storage protocol and Qdrant adapter."""

import logging
import os
from collections.abc import Callable, Iterable
from contextlib import ExitStack
from itertools import chain, groupby, islice
from time import perf_counter
from typing import Protocol
import uuid

import qdrant_connection
import request_timing


log = logging.getLogger("rag")
MAX_QUERY_IDS = 50_000
MAX_SHARD_CANDIDATES = 4096
# Evaluation can bind a fresh collection at process startup; production keeps
# its original name. This does not change IDs, distances, scopes or ranking.
COLLECTION_NAME = os.getenv("QDRANT_COLLECTION_NAME", "enterprise_documents_v2")


def point_id(physical_id) -> str:
    return str(uuid.uuid5(uuid.NAMESPACE_URL, physical_id))


def qdrant_payload(physical_id, excerpt, metadata) -> dict:
    """Single payload construction path for live indexing and offline backfill."""
    payload = {**metadata, "physical_id": physical_id,
               "chunk_id": metadata.get("chunk_id", physical_id), "excerpt": excerpt}
    required = {"physical_id", "chunk_id", "document_id", "kb_id", "version", "filename",
                "classification", "locator"}
    if (not required <= payload.keys() or not isinstance(payload.get("locator"), str)
            or any(type(value) not in (str, int, float, bool) for value in payload.values())):
        raise ValueError("invalid_qdrant_scalar_payload")
    return payload


class SearchHits(list):
    def __init__(self, hits=(), *, partial=False):
        super().__init__(hits)
        self.partial = partial


def _reference_shards(references):
    """Pack consecutive SQL documents, splitting exceptionally large documents by ID."""
    shard = {}
    for _, group in groupby(references, key=lambda reference: reference.document_id):
        while document := tuple(islice(group, MAX_QUERY_IDS)):
            if len(shard) + len(document) > MAX_QUERY_IDS:
                yield shard
                shard = {}
            for reference in document:
                shard.setdefault(reference.physical_id, []).append(reference)
    if shard:
        yield shard


class VectorStore(Protocol):
    """Implementations must perform no storage I/O during construction and bind connections lazily."""

    def ensure_ready(self):
        """Idempotent storage preparation. Callers must invoke exactly once during startup only."""
        ...

    def upsert(self, ids, vectors, documents, payloads): ...

    def search(self, vector, document_ids, limit, include_filtered) -> list[dict]: ...

    def get_by_ids(self, ids) -> dict:
        """Exact read-back as ids/documents/metadatas in the caller's physical ID namespace."""
        ...

    def delete_by_document(self, document_id, kb_id=None): ...

    def get_chunks(self, physical_ids) -> dict[str, tuple[str, dict | None]]:
        """Missing key means no vector (managed index_vector_missing / legacy chunk_missing).

        Returned entries carry an excerpt and its validated payload.
        """
        ...

    def delete_by_kb(self, kb_id) -> int: ...

    def retirement_targets(self) -> dict[str, 'RetirementStore']: ...


class RetirementStore(Protocol):
    """Physical-store maintenance only; Composite exposes each target separately.

    These operations are coordinated by the transactional retirement outbox,
    never by Composite's best-effort secondary-write path.
    """

    def get_chunks(self, physical_ids) -> dict[str, tuple[str, dict | None]]: ...

    def list_points(self, document_id=None, kb_id=None) -> list[dict]: ...

    def delete_points(self, physical_ids): ...

    def verify_points(self, physical_ids):
        """Require every ID to be returned by an own-vector single-ID query."""
        ...

    def refresh_points(self, physical_ids):
        """Re-index existing records with their stored vectors; never re-embed or invent missing points."""
        ...


def validate_backend():
    backend = os.getenv("VECTOR_BACKEND", "qdrant")
    if backend != "qdrant":
        raise ValueError("unsupported_vector_backend: " + backend)
    mode = os.getenv("VECTOR_WRITE_MODE", "backend")
    if mode != "backend":
        raise ValueError("unsupported_vector_write_mode: " + mode)
    return backend


class QdrantVectorStore:
    """Lazy Qdrant storage with document-scoped search and local cohort validation."""

    def __init__(self, embedding_dimension: Callable | None, references: Iterable = (),
                 merge_cohorts: Callable | None = None):
        self._embedding_dimension = embedding_dimension
        self._references = references
        self._merge_cohorts = merge_cohorts

    def ensure_ready(self):
        from qdrant_client.models import Distance, VectorParams

        name = COLLECTION_NAME
        url = os.getenv("QDRANT_URL", "").strip() or "QDRANT_URL 未配置"
        with ExitStack() as stack:
            try:
                connection = stack.enter_context(qdrant_connection.client(timeout=30))
                exists = connection.collection_exists(name)
            except Exception as error:
                raise RuntimeError(f"连不上 Qdrant，地址 {url}（{type(error).__name__}）") from error
            model = os.getenv("EMBED_MODEL", "text-embedding-3-small")
            if not exists:
                dimension = self._dimension()
                try:
                    connection.create_collection(name, vectors_config=VectorParams(size=dimension, distance=Distance.COSINE),
                                                 metadata={"embed_model": model, "dimension": dimension})
                except Exception as error:
                    raise RuntimeError(f"Qdrant collection 创建失败，地址 {url}（{type(error).__name__}）") from error
            info = connection.get_collection(name)
            vectors = info.config.params.vectors
            if not isinstance(vectors, VectorParams) or vectors.distance != Distance.COSINE:
                raise RuntimeError(f"Qdrant collection 向量配置不匹配，地址 {url}")
            metadata = info.config.metadata
            # The previous connectivity stage created empty collections without metadata.
            # Only an empty collection with a verified model dimension may be adopted.
            if not metadata and info.points_count == 0:
                dimension = self._dimension()
                if vectors.size != dimension:
                    raise RuntimeError(f"Qdrant 维度不匹配，地址 {url}，模型={dimension}，collection={vectors.size}")
                metadata = {"embed_model": model, "dimension": dimension}
                connection.update_collection(name, metadata=metadata)
            if (not isinstance(metadata, dict) or type(metadata.get("dimension")) is not int
                    or metadata["dimension"] != vectors.size):
                raise RuntimeError(f"Qdrant metadata 维度不匹配，地址 {url}，collection={vectors.size}，metadata={metadata}")
            if metadata.get("embed_model") != model:
                raise RuntimeError(f"Qdrant metadata EMBED_MODEL 不匹配，地址 {url}，配置={model}")
            from qdrant_client.models import PayloadSchemaType
            for field, schema in [("document_id", PayloadSchemaType.KEYWORD),
                                  ("kb_id", PayloadSchemaType.KEYWORD), ("version", PayloadSchemaType.INTEGER)]:
                if field not in info.payload_schema:
                    connection.create_payload_index(name, field_name=field, field_schema=schema, wait=True)
                elif info.payload_schema[field].data_type != schema:
                    raise RuntimeError(f"Qdrant payload 索引类型不匹配，字段 {field}，地址 {url}")

    def _dimension(self):
        if self._embedding_dimension is None:
            raise ValueError("EMBED_MODEL embedding dimension resolver is required")
        dimension = self._embedding_dimension()
        if type(dimension) is not int or dimension <= 0:
            raise ValueError("EMBED_MODEL returned an invalid embedding dimension")
        return dimension

    def retirement_targets(self):
        return {'qdrant': self}

    def list_points(self, document_id=None, kb_id=None):
        from qdrant_client.models import FieldCondition, Filter, MatchValue
        conditions = [FieldCondition(key=key, match=MatchValue(value=value))
                      for key, value in [('document_id', document_id), ('kb_id', kb_id)] if value is not None]
        result, offset = [], None
        with qdrant_connection.client(timeout=30) as connection:
            while True:
                points, offset = connection.scroll(COLLECTION_NAME, offset=offset, limit=256,
                    scroll_filter=Filter(must=conditions) if conditions else None, with_payload=True, with_vectors=False)
                for point in points:
                    metadata = dict(point.payload or {})
                    identity = metadata.get('physical_id')
                    if not isinstance(identity, str) or str(point.id) != point_id(identity):
                        raise ValueError('qdrant_physical_id_mismatch')
                    result.append(dict(physical_id=identity, excerpt=metadata.get('excerpt', ''), metadata=metadata))
                if offset is None:
                    break
        return result

    def delete_points(self, physical_ids):
        from qdrant_client.models import PointIdsList
        with qdrant_connection.client(timeout=30) as connection:
            for start in range(0, len(physical_ids), 128):
                connection.delete(COLLECTION_NAME, points_selector=PointIdsList(
                    points=[point_id(identity) for identity in physical_ids[start:start + 128]]), wait=True)

    def verify_points(self, physical_ids):
        from qdrant_client.models import Filter, HasIdCondition
        with qdrant_connection.client(timeout=30) as connection:
            for start in range(0, len(physical_ids), 32):
                batch = physical_ids[start:start + 32]
                records = connection.retrieve(COLLECTION_NAME, ids=[point_id(identity) for identity in batch],
                    with_payload=True, with_vectors=True)
                found = {str(record.id): record for record in records}
                for identity in batch:
                    record = found.get(point_id(identity))
                    if record is None or not isinstance(record.vector, list) or not record.vector:
                        raise ValueError('current_vector_missing: ' + identity)
                    points = connection.query_points(COLLECTION_NAME, query=record.vector,
                        query_filter=Filter(must=[HasIdCondition(has_id=[point_id(identity)])]),
                        limit=1, with_payload=False, with_vectors=False).points
                    if len(points) != 1 or str(points[0].id) != point_id(identity):
                        raise ValueError('current_vector_unindexed: ' + identity)

    def refresh_points(self, physical_ids):
        from qdrant_client.models import PointStruct
        with qdrant_connection.client(timeout=30) as connection:
            for start in range(0,len(physical_ids),32):
                requested={point_id(identity) for identity in physical_ids[start:start+32]}
                records=connection.retrieve(COLLECTION_NAME,ids=list(requested),with_payload=True,with_vectors=True)
                if {str(record.id) for record in records}!=requested:
                    raise ValueError('current_vector_missing_during_refresh')
                connection.upsert(COLLECTION_NAME,points=[PointStruct(id=record.id,vector=record.vector,payload=record.payload) for record in records],wait=True)

    def upsert(self, ids, vectors, documents, payloads):
        from qdrant_client.models import PointStruct

        points = []
        for physical_id, vector, text, metadata in zip(ids, vectors, documents, payloads, strict=True):
            payload = qdrant_payload(physical_id, text, metadata)
            points.append(PointStruct(id=point_id(physical_id), vector=vector, payload=payload))
        if not points:
            return
        with qdrant_connection.client(timeout=30) as connection:
            for offset in range(0, len(points), 32):
                connection.upsert(COLLECTION_NAME, points=points[offset:offset + 32], wait=True)

    def search(self, vector, document_ids, limit, include_filtered) -> list[dict]:
        from qdrant_client.models import FieldCondition, Filter, MatchAny

        if not document_ids or limit <= 0:
            return []
        document_ids = list(dict.fromkeys(document_ids))
        scope = set(document_ids)
        by_id = {}
        references = (reference for reference in self._references if reference.document_id in scope)
        merge = self._merge_cohorts
        if merge is None:
            from rag import merge_cohorts
            merge = merge_cohorts
        for reference in references:
            if len(by_id) == MAX_QUERY_IDS and reference.physical_id not in by_id:
                initial = (item for group in by_id.values() for item in group)
                return self._search_shards(vector, chain(initial, (reference,), references), limit,
                                           include_filtered, merge)
            by_id.setdefault(reference.physical_id, []).append(reference)
        if not by_id:
            return []
        candidates = []
        page_size = 2 * limit
        max_window = 20 * limit
        with qdrant_connection.client(timeout=30) as connection:
            for start in range(0, len(document_ids), 1000):
                query_filter = Filter(must=[FieldCondition(
                    key="document_id", match=MatchAny(any=document_ids[start:start + 1000]))])
                fetch_limit = page_size
                while True:
                    # Retain the current prefix only; unioning earlier prefixes
                    # would bypass the hard window bound when tie order changes.
                    batch_hits, native_scores = [], {}
                    with request_timing.measure("qdrant_query_ms", calls="qdrant_calls"):
                        points = connection.query_points(
                            COLLECTION_NAME, query=vector, query_filter=query_filter, limit=fetch_limit,
                            offset=0, with_payload=True, with_vectors=False,
                        ).points
                    for point in points:
                        metadata = dict(point.payload or {})
                        physical_id = metadata.get("physical_id")
                        if not isinstance(physical_id, str) or metadata.get("document_id") not in scope:
                            continue
                        hit = {"chunk_id": physical_id, "excerpt": metadata.get("excerpt", ""),
                               "metadata": metadata, "distance": 1.0 - float(point.score)}
                        native_scores[physical_id] = float(point.score)
                        batch_hits.append(hit)
                    # Retired attempts can fill a document's first page. Continue
                    # until local cohort validation finds enough hits or exhausts it.
                    if len(points) < fetch_limit:
                        break
                    selected = merge(batch_hits, by_id, limit)
                    # Old physical cohorts share scores with published points.
                    # Fetch through a tied boundary before the shared canonical
                    # (distance, chunk_id) merge chooses the final top-k.
                    if len(selected) >= limit:
                        boundary_score = native_scores[selected[-1]['metadata']['physical_id']]
                        if float(points[-1].score) < boundary_score:
                            break
                    if fetch_limit >= max_window:
                        log.warning('reason=tie_window_exceeded limit=%d max_window=%d returned=%d',
                                    limit, max_window, len(points))
                        break
                    # Qdrant's tied top-k order need not be stable across offsets.
                    # Re-fetch a larger prefix, instead of skipping tied points.
                    fetch_limit = min(fetch_limit * 2, max_window)
                candidates.extend(batch_hits)
        # Shared cohort merging validates first, then deduplicates canonical chunks.
        hits = sorted(candidates, key=lambda hit: hit["distance"])
        merged = merge(hits, by_id, limit)
        threshold = float(os.getenv("RAG_MAX_DISTANCE", "0.75"))
        return [hit for hit in merged if include_filtered or hit["distance"] <= threshold]

    def _search_shards(self, vector, references, limit, include_filtered, merge):
        from qdrant_client.models import Filter, HasIdCondition

        request_timing.count('qdrant_batched_requests')
        best = {}
        shards = 0
        slowest_ms = 0.0
        partial = False
        per_shard = min(limit, MAX_SHARD_CANDIDATES)
        with qdrant_connection.client(timeout=30) as connection:
            for by_id in _reference_shards(references):
                if len(best) + per_shard > MAX_SHARD_CANDIDATES:
                    partial = True
                    break
                start = perf_counter()
                physical_ids = {point_id(identity): identity for identity in by_id}
                query_filter = Filter(must=[HasIdCondition(has_id=list(physical_ids))])
                available = MAX_SHARD_CANDIDATES - len(best)
                max_window = min(20 * per_shard, available)
                fetch_limit = min(2 * per_shard, max_window)
                while True:
                    with request_timing.measure('qdrant_query_ms', calls='qdrant_calls'):
                        points = connection.query_points(COLLECTION_NAME, query=vector, query_filter=query_filter,
                            limit=fetch_limit, offset=0, with_payload=True, with_vectors=False).points
                    hits = []
                    for point in points:
                        metadata = dict(point.payload or {})
                        physical_id = physical_ids.get(str(point.id))
                        if physical_id is None or metadata.get('physical_id') != physical_id:
                            continue
                        hits.append(dict(chunk_id=physical_id, excerpt=metadata.get('excerpt', ''),
                                         metadata=metadata, distance=1.0-float(point.score)))
                    selected = merge(hits, by_id, per_shard)
                    if (len(points) < fetch_limit or (len(selected) >= per_shard and
                            1.0-float(points[-1].score) > selected[-1]['distance'])):
                        break
                    if fetch_limit == max_window:
                        if max_window == available:
                            partial = True
                        else:
                            log.warning('reason=tie_window_exceeded limit=%d max_window=%d returned=%d',
                                        per_shard, max_window, len(points))
                        break
                    fetch_limit = min(2 * fetch_limit, max_window)
                for hit in selected:
                    key = hit['chunk_id']
                    previous = best.get(key)
                    if previous is None or hit['distance'] < previous['distance']:
                        best[key] = hit
                best = {hit['chunk_id']: hit for hit in sorted(best.values(),
                        key=lambda hit: (hit['distance'], hit['chunk_id']))[:limit]}
                shards += 1
                slowest_ms = max(slowest_ms, (perf_counter()-start)*1000)
                if partial:
                    break
        if limit > per_shard:
            partial = True
        timings = request_timing.current.get()
        if timings is not None:
            timings['qdrant_shards'] = timings.get('qdrant_shards', 0) + shards
            timings['qdrant_slowest_shard_ms'] = max(timings.get('qdrant_slowest_shard_ms', 0), slowest_ms)
        log.info('qdrant_batched_requests=1 qdrant_shards=%d qdrant_slowest_shard_ms=%.3f', shards, slowest_ms)
        if partial:
            request_timing.count('qdrant_partial_requests')
            log.warning('reason=index_query_candidate_budget partial=true shards=%d budget=%d', shards, MAX_SHARD_CANDIDATES)
        threshold = float(os.getenv('RAG_MAX_DISTANCE', '0.75'))
        return SearchHits((hit for hit in best.values() if include_filtered or hit['distance'] <= threshold), partial=partial)

    def get_by_ids(self, ids) -> dict:
        result = {"ids": [], "documents": [], "metadatas": []}
        if not ids:
            return result
        with qdrant_connection.client(timeout=30) as connection:
            for offset in range(0, len(ids), 128):
                records = connection.retrieve(COLLECTION_NAME, ids=[point_id(i) for i in ids[offset:offset + 128]],
                                              with_payload=True, with_vectors=False)
                for record in records:
                    payload = dict(record.payload or {})
                    physical_id = payload.pop("physical_id", None)
                    if not isinstance(physical_id, str) or str(record.id) != point_id(physical_id):
                        raise ValueError("qdrant_physical_id_mismatch")
                    result["ids"].append(physical_id)
                    result["documents"].append(payload.pop("excerpt", None))
                    result["metadatas"].append(payload)
        return result

    def delete_by_document(self, document_id, kb_id=None):
        from qdrant_client.models import FieldCondition, Filter, FilterSelector, MatchValue

        conditions = [FieldCondition(key="document_id", match=MatchValue(value=document_id))]
        if kb_id is not None:
            conditions.append(FieldCondition(key="kb_id", match=MatchValue(value=kb_id)))
        with qdrant_connection.client(timeout=30) as connection:
            connection.delete(COLLECTION_NAME, points_selector=FilterSelector(filter=Filter(must=conditions)), wait=True)

    def get_chunks(self, physical_ids) -> dict[str, tuple[str, dict | None]]:
        """Qdrant records always return dict payloads; never synthesize missing records."""
        ids = list(dict.fromkeys(physical_ids))
        chunks = {}
        if not ids:
            return chunks
        with qdrant_connection.client(timeout=30) as connection:
            for start in range(0, len(ids), 128):
                requested = {point_id(physical_id): physical_id for physical_id in ids[start:start + 128]}
                records = connection.retrieve(COLLECTION_NAME, ids=list(requested),
                                              with_payload=True, with_vectors=False)
                for record in records:
                    physical_id = requested.get(str(record.id))
                    if physical_id is not None:
                        if not isinstance(record.payload, dict):
                            raise ValueError("qdrant_payload_not_dict")
                        payload = dict(record.payload)
                        chunks[physical_id] = (payload["excerpt"], payload)
        return chunks

    def delete_by_kb(self, kb_id) -> int:
        from qdrant_client.models import FieldCondition, Filter, FilterSelector, MatchValue

        scope = Filter(must=[FieldCondition(key="kb_id", match=MatchValue(value=kb_id))])
        with qdrant_connection.client(timeout=30) as connection:
            count = connection.count(COLLECTION_NAME, count_filter=scope, exact=True).count
            connection.delete(COLLECTION_NAME, points_selector=FilterSelector(filter=scope), wait=True)
        return count


def get_vector_store(references: Iterable, merge_cohorts: Callable,
                     *, embedding_dimension: Callable | None = None) -> VectorStore:
    validate_backend()
    return QdrantVectorStore(embedding_dimension, references, merge_cohorts)
