"""Chunk SQL files and index into Qdrant for semantic RAG."""

from __future__ import annotations

import hashlib
import uuid
from pathlib import Path

from qdrant_client import QdrantClient
from qdrant_client.models import Distance, PointStruct, VectorParams
from sentence_transformers import SentenceTransformer
from tqdm import tqdm

from s2t_agent.models import SqlChunk
from s2t_agent.parser.sql_parser import discover_sql_files, parse_create_header
from s2t_agent.source_system import detect_layer, detect_region, detect_source_system


def _chunk_text(text: str, chunk_size: int, overlap: int) -> list[tuple[str, int]]:
    if len(text) <= chunk_size:
        return [(text, 0)]
    chunks: list[tuple[str, int]] = []
    start = 0
    while start < len(text):
        end = min(len(text), start + chunk_size)
        chunks.append((text[start:end], start))
        if end >= len(text):
            break
        start = max(0, end - overlap)
    return chunks


def build_chunks(file_path: Path, chunk_size: int, overlap: int) -> list[SqlChunk]:
    text = file_path.read_text(encoding="utf-8", errors="replace")
    kind, schema, name = parse_create_header(text)
    if kind is None:
        return []

    rel = str(file_path)
    layer = detect_layer(schema, rel)
    source_system = detect_source_system(schema, name, rel)
    region = detect_region(schema, name, rel)

    chunks: list[SqlChunk] = []
    for idx, (content, offset) in enumerate(_chunk_text(text, chunk_size, overlap)):
        line_no = text[:offset].count("\n") + 1
        chunk_id = hashlib.sha256(f"{rel}:{idx}".encode()).hexdigest()[:24]
        header = (
            f"-- Object: [{schema}].[{name}] ({kind.value})\n"
            f"-- Layer: {layer} | Source: {source_system or 'N/A'} | Region: {region or 'N/A'}\n"
            f"-- File: {rel}\n\n"
        )
        chunks.append(
            SqlChunk(
                id=chunk_id,
                file_path=rel,
                object_schema=schema,
                object_name=name,
                object_kind=kind.value,
                layer=layer,
                source_system=source_system,
                region=region,
                content=header + content,
                start_line=line_no,
            )
        )
    return chunks


class QdrantIndexer:
    def __init__(
        self,
        url: str,
        collection: str,
        embedding_model: str,
        api_key: str = "",
    ):
        client_kwargs: dict = {"url": url}
        if api_key:
            client_kwargs["api_key"] = api_key
        self.client = QdrantClient(**client_kwargs)
        self.collection = collection
        self.model = SentenceTransformer(embedding_model)
        self.vector_size = self.model.get_sentence_embedding_dimension()

    def ensure_collection(self, recreate: bool = False) -> None:
        exists = self.client.collection_exists(self.collection)
        if recreate and exists:
            self.client.delete_collection(self.collection)
            exists = False
        if not exists:
            self.client.create_collection(
                collection_name=self.collection,
                vectors_config=VectorParams(size=self.vector_size, distance=Distance.COSINE),
            )

    def index_files(
        self,
        root: Path,
        chunk_size: int = 1200,
        chunk_overlap: int = 150,
        batch_size: int = 64,
    ) -> int:
        files = discover_sql_files(root)
        all_chunks: list[SqlChunk] = []
        for fp in tqdm(files, desc="Chunking SQL files"):
            all_chunks.extend(build_chunks(fp, chunk_size, chunk_overlap))

        points: list[PointStruct] = []
        for chunk in tqdm(all_chunks, desc="Embedding chunks"):
            vector = self.model.encode(chunk.content).tolist()
            points.append(
                PointStruct(
                    id=str(uuid.uuid5(uuid.NAMESPACE_URL, chunk.id)),
                    vector=vector,
                    payload=chunk.model_dump(),
                )
            )
            if len(points) >= batch_size:
                self.client.upsert(collection_name=self.collection, points=points)
                points = []
        if points:
            self.client.upsert(collection_name=self.collection, points=points)
        return len(all_chunks)

    def search(self, query: str, limit: int = 8, layer: str | None = None, source_system: str | None = None) -> list[dict]:
        vector = self.model.encode(query).tolist()
        query_filter = None
        must = []
        if layer:
            must.append({"key": "layer", "match": {"value": layer}})
        if source_system:
            must.append({"key": "source_system", "match": {"value": source_system}})
        if must:
            query_filter = {"must": must}

        hits = self.client.search(
            collection_name=self.collection,
            query_vector=vector,
            limit=limit,
            query_filter=query_filter,
        )
        return [
            {
                "score": hit.score,
                **hit.payload,
            }
            for hit in hits
        ]
