"""CLI for S2T lineage agent."""

from __future__ import annotations

import json
from pathlib import Path

import typer
from rich.console import Console
from rich.table import Table

from s2t_agent.agent.graph_rag import S2TAgent
from s2t_agent.config import settings
from s2t_agent.graph.kuzu_builder import KuzuLineageGraph
from s2t_agent.cargowise_ingest import ingest_cargowise_to_graph
from s2t_agent.ingest import ingest_all, ingest_sql_to_graph, ingest_sql_to_qdrant
from s2t_agent.output.excel_writer import append_rows, create_template, write_rows
from s2t_agent.vector.qdrant_indexer import QdrantIndexer

app = typer.Typer(no_args_is_help=True, help="MaintelSynapseDB source-to-target lineage agent")
console = Console()


@app.command()
def ingest(
    graph_only: bool = typer.Option(False, help="Only build Kuzu graph, skip Qdrant"),
    vectors_only: bool = typer.Option(False, help="Only index Qdrant, skip Kuzu"),
    no_clear: bool = typer.Option(False, help="Do not clear existing graph data"),
    recreate_qdrant: bool = typer.Option(False, help="Drop and recreate Qdrant collection"),
    with_columns: bool = typer.Option(
        False,
        help="Extract column-level DERIVES_FROM edges (slower; run as second pass if needed)",
    ),
) -> None:
    """Parse all .sql files and build lineage graph + vector index."""
    sql_root = settings.sql_root.resolve()
    if not sql_root.exists():
        console.print(f"[red]SQL root not found:[/red] {sql_root}")
        raise typer.Exit(1)

    if vectors_only:
        stats = ingest_sql_to_qdrant(
            sql_root,
            settings.qdrant_url,
            settings.qdrant_collection,
            settings.embedding_model,
            api_key=settings.qdrant_api_key,
            recreate=recreate_qdrant,
        )
    elif graph_only:
        stats = ingest_sql_to_graph(
            sql_root, settings.kuzu_db_path.resolve(), clear=not no_clear, with_column_mappings=with_columns
        )
    else:
        stats = ingest_all(
            clear_graph=not no_clear,
            recreate_qdrant=recreate_qdrant,
            with_column_mappings=with_columns,
        )

    console.print_json(json.dumps(stats, indent=2))


@app.command("ingest-cargowise")
def ingest_cargowise(
    cargowise_root: Path = typer.Option(None, help="CargoWise source SQL directory"),
    excel: Path = typer.Option(None, help="CargoWise S2T Excel workbook"),
) -> None:
    """Parse CargoWise source SQL + S2T Excel and merge into the Kuzu graph."""
    cw_root = (cargowise_root or settings.cargowise_root).resolve()
    excel_path = (excel or settings.cargowise_excel_path).resolve()
    if not cw_root.exists():
        console.print(f"[red]CargoWise root not found:[/red] {cw_root}")
        raise typer.Exit(1)
    if not excel_path.exists():
        console.print(f"[red]Excel workbook not found:[/red] {excel_path}")
        raise typer.Exit(1)

    stats = ingest_cargowise_to_graph(
        cw_root,
        excel_path,
        settings.kuzu_db_path.resolve(),
        sql_root=settings.sql_root.resolve(),
    )
    console.print_json(json.dumps(stats, indent=2))


@app.command()
def stats() -> None:
    """Show lineage graph statistics."""
    graph = KuzuLineageGraph(settings.kuzu_db_path)
    console.print_json(json.dumps(graph.stats(), indent=2))


@app.command()
def trace(
    schema: str = typer.Argument(..., help="Target schema e.g. Reporting"),
    object_name: str = typer.Argument(..., help="Target object e.g. SendingAgent"),
    column: str = typer.Option("", help="Column to trace upstream"),
) -> None:
    """Trace lineage upstream from a reporting object or column."""
    graph = KuzuLineageGraph(settings.kuzu_db_path)
    if column:
        rows = graph.trace_column_upstream(schema, object_name, column)
        console.print(f"[bold]Column trace:[/bold] {schema}.{object_name}.{column}")
    else:
        rows = graph.object_read_chain(schema, object_name)
        console.print(f"[bold]Object read chain:[/bold] {schema}.{object_name}")

    table = Table(show_header=True)
    for key in (rows[0].keys() if rows else []):
        table.add_column(key)
    for row in rows[:30]:
        table.add_row(*[str(v) for v in row.values()])
    console.print(table)


@app.command()
def ask(
    question: str = typer.Argument(..., help="Natural language mapping question"),
    output: Path = typer.Option(None, help="Excel output path (appends rows)"),
    no_vectors: bool = typer.Option(False, help="Skip Qdrant (graph-only mode)"),
) -> None:
    """Ask the Sonnet agent to produce a source-to-target mapping."""
    indexer = None
    if not no_vectors:
        try:
            indexer = QdrantIndexer(
                url=settings.qdrant_url,
                collection=settings.qdrant_collection,
                embedding_model=settings.embedding_model,
                api_key=settings.qdrant_api_key,
            )
        except Exception as exc:
            console.print(f"[yellow]Qdrant unavailable ({exc}), using graph-only mode[/yellow]")

    agent = S2TAgent(indexer=indexer)
    rows = agent.map_field(question)

    table = Table(title="S2T Mapping", show_header=True)
    table.add_column("Target")
    table.add_column("Source")
    table.add_column("Source System")
    table.add_column("Lineage Path")
    for row in rows:
        table.add_row(
            f"{row.target_schema}.{row.target_object}.{row.target_column}",
            f"{row.source_schema}.{row.source_object}.{row.source_column}",
            row.source_system,
            row.lineage_path[:80] + "..." if len(row.lineage_path) > 80 else row.lineage_path,
        )
    console.print(table)

    excel_path = output or settings.excel_output_path
    append_rows(excel_path, rows)
    console.print(f"[green]Appended {len(rows)} row(s) to[/green] {excel_path}")


@app.command()
def template(
    output: Path = typer.Option(None, help="Excel template output path"),
) -> None:
    """Create an empty S2T Excel template."""
    path = output or settings.excel_output_path
    create_template(path)
    console.print(f"[green]Template created:[/green] {path}")


if __name__ == "__main__":
    app()
