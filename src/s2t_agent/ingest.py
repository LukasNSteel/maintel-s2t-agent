"""Ingest MaintelSynapseDB SQL into Kuzu graph and Qdrant vectors."""

from __future__ import annotations

from pathlib import Path

from tqdm import tqdm

from s2t_agent.config import settings
from s2t_agent.graph.kuzu_builder import KuzuLineageGraph
from s2t_agent.parser.sql_parser import discover_sql_files, parse_sql_file
from s2t_agent.vector.qdrant_indexer import QdrantIndexer


def ingest_sql_to_graph(
    sql_root: Path,
    db_path: Path,
    clear: bool = True,
    with_column_mappings: bool = False,
) -> dict:
    graph = KuzuLineageGraph(db_path)
    if clear:
        graph.clear()

    files = discover_sql_files(sql_root)
    parsed = 0
    skipped = 0
    mappings_added = 0
    for fp in tqdm(files, desc="Parsing SQL → Kuzu"):
        obj, mappings, deps = parse_sql_file(fp)
        if obj is None:
            skipped += 1
            continue
        graph.upsert_object(obj)
        for dep in deps:
            graph.add_dependency(dep)
        if with_column_mappings:
            for mapping in mappings:
                graph.add_column_mapping(mapping)
                mappings_added += 1
        parsed += 1

    return {
        "files_total": len(files),
        "parsed": parsed,
        "skipped": skipped,
        "column_mappings": mappings_added,
        **graph.stats(),
    }


def ingest_sql_to_qdrant(
    sql_root: Path,
    url: str,
    collection: str,
    embedding_model: str,
    api_key: str = "",
    recreate: bool = False,
) -> dict:
    indexer = QdrantIndexer(
        url=url, collection=collection, embedding_model=embedding_model, api_key=api_key
    )
    indexer.ensure_collection(recreate=recreate)
    count = indexer.index_files(
        sql_root,
        chunk_size=settings.chunk_size,
        chunk_overlap=settings.chunk_overlap,
    )
    return {"chunks_indexed": count, "collection": collection}


def ingest_all(clear_graph: bool = True, recreate_qdrant: bool = False, with_column_mappings: bool = False) -> dict:
    sql_root = settings.sql_root.resolve()
    graph_stats = ingest_sql_to_graph(
        sql_root,
        settings.kuzu_db_path.resolve(),
        clear=clear_graph,
        with_column_mappings=with_column_mappings,
    )
    qdrant_stats = ingest_sql_to_qdrant(
        sql_root,
        settings.qdrant_url,
        settings.qdrant_collection,
        settings.embedding_model,
        api_key=settings.qdrant_api_key,
        recreate=recreate_qdrant,
    )
    return {"graph": graph_stats, "qdrant": qdrant_stats}
