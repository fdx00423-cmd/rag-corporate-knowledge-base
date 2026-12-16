import json
import logging
import os
import re
import threading
from dataclasses import dataclass
from functools import lru_cache
from uuid import uuid4

from langchain_openai import ChatOpenAI, OpenAIEmbeddings
from langchain_text_splitters import RecursiveCharacterTextSplitter

import db
import business_facts
import rag_features
import sources
import closure_knowledge
from vector_store import VectorStore, get_vector_store

log = logging.getLogger(__name__)
PUBLISHED_VECTOR_ID = re.compile(r"([^:]+):([1-3]):(.+)")
index_lock = threading.RLock()
def section_splitter(size, overlap):
    return RecursiveCharacterTextSplitter(chunk_size=size, chunk_overlap=overlap, add_start_index=True,
        separators=["\n\n", "\n", "。", "！", "？", "；", "! ", "? ", ". ", "，", " ", ""])


# Page and prose chunks keep nearby sentences. Spreadsheet chunks prefer a
# whole cell group so short values stay with their neighboring row values.
SPLITTERS = {"page": section_splitter(700, 110), "paragraph": section_splitter(560, 90),
             "cells": section_splitter(750, 80)}
NO_EVIDENCE = "在当前知识库中没有找到足够资料来回答这个问题。"


def vector_store(references=()) -> VectorStore:
    return get_vector_store(references, merge_cohorts,
                            embedding_dimension=lambda: len(embeddings().embed_query("embedding dimension probe")))


def provider(kind):
    key = os.getenv(f"{kind}_API_KEY") or os.getenv("MODEL_API_KEY")
    if not key:
        raise RuntimeError("缺少 MODEL_API_KEY")
    base = os.getenv(f"{kind}_BASE_URL") or os.getenv("MODEL_BASE_URL")
    return {"api_key": key, **({"base_url": base} if base else {})}


@lru_cache(maxsize=1)
def embeddings():
    return OpenAIEmbeddings(
        model=os.getenv("EMBED_MODEL", "text-embedding-3-small"),
        # DashScope text-embedding-v4 accepts at most 10 inputs per request.
        chunk_size=int(os.getenv("EMBED_BATCH_SIZE", "10")),
        request_timeout=35, max_retries=1, check_embedding_ctx_length=False,
        **provider("EMBED"),
    )


@lru_cache(maxsize=2)
def chat_model(*, timeout=50, max_retries=1):
    return ChatOpenAI(
        model=os.getenv("CHAT_MODEL", "gpt-4.1-mini"),
        temperature=0,
        reasoning_effort=os.getenv("CHAT_REASONING_EFFORT") or None,
        timeout=timeout, max_retries=max_retries, **provider("CHAT"),
    )


def section_parts(section):
    kind = section.locator["kind"]
    if kind != "cells" and rag_features.boolean("KB_ONTOLOGY_SPLIT", True):
        spans = business_facts.clause_spans(section.text)
        if spans:
            for start, end in spans:
                yield start, section.text[start:end]
            return
    for part in SPLITTERS[kind].create_documents([section.text]):
        yield part.metadata["start_index"], part.page_content


def entity_metadata(kb_id, text):
    # Qdrant accepts scalar fields. SQL chunk joins remain the live entity index.
    import ontology
    import ontology_store
    keys = sorted({str(ontology.resource("BusinessEntity", kb_id, business_facts.canonical(name)))
                   for _, fact in ontology_store.extract(text) for name in (fact.subject, fact.target)})
    return {"ontology_entities": json.dumps(keys, separators=(",", ":"))} if keys else {}


def document_parts(doc):
    if closure_knowledge.GENERATED_FILENAME.fullmatch(doc["filename"]):
        if closure_knowledge.placeholder(doc["content"].decode("utf-8-sig", errors="replace")):
            raise sources.DocumentContentError(closure_knowledge.QUALITY_MESSAGE)
    parts = []
    for section in sources.sections(doc["filename"], doc["content"]):
        if len(section.text) > 700_000:
            raise sources.DocumentContentError("单页或单段文本过长")
        for start, excerpt in section_parts(section):
            end = start + len(excerpt)
            if start < 0 or section.text[start:end] != excerpt:
                raise sources.DocumentContentError("无法确定片段在原文中的位置")
            locator = sources.chunk_location(section, start, end)
            text_digest = sources.digest(excerpt)
            encoded = json.dumps(locator, ensure_ascii=False, sort_keys=True)
            identity = f'{doc["id"]}:{doc["version"]}:{encoded}:{text_digest}'
            parts.append((sources.digest(identity), encoded, excerpt, text_digest, locator))
        if len(parts) > 1200:
            raise sources.DocumentContentError("文档超过 1200 个片段")
    if not parts:
        raise sources.DocumentContentError("未提取到文字，请检查文件内容后重新上传")
    return parts


def index_document(doc):
    parts = document_parts(doc)
    with index_lock:
        vector_store().delete_by_document(doc["id"])
    for offset in range(0, len(parts), 32):
        batch = parts[offset:offset + 32]
        texts = [part[2] for part in batch]
        vectors = embeddings().embed_documents(texts)
        with index_lock:
            vector_store().upsert(
                ids=[part[0] for part in batch],
                documents=texts, vectors=vectors,
                payloads=[{
                    "document_id": doc["id"], "kb_id": doc["kb_id"], "filename": doc["filename"],
                    "version": doc["version"], "classification": doc["classification"],
                    "source_url": doc["source_url"] or "",
                    "locator": part[1], "digest": part[3], **part[4], **entity_metadata(doc["kb_id"], part[2]),
                } for part in batch],
            )
    with db.connect() as connection:
        connection.execute("DELETE FROM document_chunks WHERE document_id=?", (doc["id"],))
        connection.executemany("""
            INSERT INTO document_chunks(chunk_id, document_id, version, locator, excerpt, digest, indexed_at)
            VALUES(?,?,?,?,?,?,strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
        """, [(part[0], doc["id"], doc["version"], part[1], part[2], part[3]) for part in parts])
        import ontology_store
        ontology_store.publish(connection, doc["kb_id"], doc["id"], doc["version"],
                               ((part[0], part[2], part[3]) for part in parts))
        connection.execute("UPDATE documents SET index_generation=? WHERE id=?", (uuid4().hex, doc["id"]))
        from gap_jobs import record_policy_publication
        record_policy_publication(connection, doc["id"], doc["filename"], doc["version"], (part[2] for part in parts))
    return len(parts)


@dataclass(frozen=True)
class VectorReference:
    chunk_id: str
    document_id: str
    kb_id: str
    version: int
    operation_id: str | None = None
    attempt_no: int | None = None

    @property
    def physical_id(self):
        if self.operation_id is None:
            return self.chunk_id
        return f"{self.operation_id}:{self.attempt_no}:{self.chunk_id}"

    def matches(self, physical_id, metadata):
        if physical_id != self.physical_id or not isinstance(metadata, dict):
            return False
        if (metadata.get("document_id"), metadata.get("kb_id"), metadata.get("version")) != (
                self.document_id, self.kb_id, self.version):
            return False
        if self.operation_id is None:
            return metadata.get("format") in (None, "v1") and "operation_id" not in metadata
        match = PUBLISHED_VECTOR_ID.fullmatch(physical_id)
        return (
            match is not None and match.groups() == (self.operation_id, str(self.attempt_no), self.chunk_id)
            and metadata.get("format") == "v2"
            and metadata.get("operation_id") == self.operation_id
            and type(metadata.get("attempt_no")) is int
            and metadata["attempt_no"] == self.attempt_no
            and metadata.get("chunk_id") == self.chunk_id
        )


def search(vector, document_ids, limit=5, include_filtered=False, *, references):
    """Query a bounded SQL-authorized ID union once, before vector ranking."""
    return vector_store(references).search(vector, document_ids, limit, include_filtered)


def merge_cohorts(hits, by_id, limit):
    """Validate physical references and merge legacy/managed hits without storage I/O."""
    legacy, managed = {}, {}
    for hit in hits:
        physical_id, text, metadata, distance = hit["chunk_id"], hit["excerpt"], hit["metadata"], hit["distance"]
        for reference in by_id.get(physical_id, ()):
            if reference.matches(physical_id, metadata):
                cohort = legacy if reference.operation_id is None else managed
                cohort.setdefault(reference.chunk_id, {
                    "chunk_id": reference.chunk_id, "excerpt": text,
                    "metadata": metadata, "distance": float(distance),
                })
                break
    closest = lambda hits: sorted(hits, key=lambda hit: (hit["distance"], hit["chunk_id"]))[:limit]
    merged = {hit["chunk_id"]: hit for hit in closest(legacy.values())}
    merged.update((hit["chunk_id"], hit) for hit in closest(managed.values()))
    return closest(merged.values())
