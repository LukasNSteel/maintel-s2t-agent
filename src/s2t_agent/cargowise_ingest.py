"""Ingest CargoWise source SQL and S2T Excel into the Kuzu lineage graph."""

from __future__ import annotations

from pathlib import Path

from tqdm import tqdm

from s2t_agent.cargowise_excel import (
    load_excel_column_mappings,
    load_excel_target_objects,
    load_reference_table_columns,
)
from s2t_agent.graph.kuzu_builder import KuzuLineageGraph
from s2t_agent.parser.cargowise_parser import (
    CARGOWISE_STAGING_SCHEMA,
    DEFAULT_SCHEMA,
    discover_cargowise_files,
    parse_cargowise_file,
)
from s2t_agent.parser.sql_parser import parse_table_columns


def _load_staging_table_columns(sql_root: Path) -> dict[tuple[str, str], list[str]]:
    """Load AU_MAO column order from MaintelSynapseDB CargoWiseStaging DDL."""
    columns: dict[tuple[str, str], list[str]] = {}
    staging_dir = sql_root / "CargoWiseStaging" / "Tables"
    if not staging_dir.exists():
        return columns

    for ddl_path in staging_dir.glob("*.sql"):
        text = ddl_path.read_text(encoding="utf-8", errors="replace")
        table_cols = parse_table_columns(text)
        if not table_cols:
            continue
        table_name = ddl_path.stem
        col_names = [c.name for c in table_cols]
        columns[(CARGOWISE_STAGING_SCHEMA, table_name)] = col_names
        columns[(DEFAULT_SCHEMA, table_name)] = col_names
    return columns


def ingest_cargowise_to_graph(
    cargowise_root: Path,
    excel_path: Path,
    db_path: Path,
    sql_root: Path | None = None,
) -> dict:
    """Add CargoWise source lineage to an existing Kuzu graph (non-destructive)."""
    graph = KuzuLineageGraph(db_path)
    graph.warm_caches()

    table_columns = _load_staging_table_columns(sql_root) if sql_root else {}
    table_columns.update(load_reference_table_columns(excel_path))

    files = discover_cargowise_files(cargowise_root)
    parsed = 0
    skipped = 0
    column_mappings = 0
    dependencies = 0
    objects_touched = 0

    for fp in tqdm(files, desc="CargoWise SQL → Kuzu"):
        _proc, mappings, deps, objects = parse_cargowise_file(fp, table_columns=table_columns)
        if not objects:
            skipped += 1
            continue

        for obj in objects:
            graph.upsert_object(obj)
            objects_touched += 1

        for dep in deps:
            graph.add_dependency(dep)
            dependencies += 1

        for mapping in mappings:
            if mapping.target_column:
                graph.add_column_mapping(mapping)
                column_mappings += 1
        parsed += 1

    excel_objects = 0
    for obj in load_excel_target_objects(excel_path):
        graph.upsert_object(obj)
        excel_objects += 1

    excel_mappings = 0
    for mapping in load_excel_column_mappings(excel_path):
        graph.add_column_mapping(mapping)
        excel_mappings += 1

    return {
        "cargowise_files_total": len(files),
        "cargowise_parsed": parsed,
        "cargowise_skipped": skipped,
        "objects_touched": objects_touched,
        "column_mappings_from_sql": column_mappings,
        "dependencies_from_sql": dependencies,
        "excel_target_objects": excel_objects,
        "excel_column_mappings": excel_mappings,
        **graph.stats(),
    }
