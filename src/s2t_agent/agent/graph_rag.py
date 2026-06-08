"""GraphRAG agent: Kuzu lineage + Qdrant semantic search + Sonnet synthesis."""

from __future__ import annotations

import json
import re

import anthropic

from s2t_agent.config import settings
from s2t_agent.graph.kuzu_builder import KuzuLineageGraph
from s2t_agent.models import S2TMappingRow
from s2t_agent.vector.qdrant_indexer import QdrantIndexer


SYSTEM_PROMPT = """You are a senior data engineer documenting source-to-target lineage for MaintelSynapseDB.

The warehouse follows a medallion architecture:
Landing → Staging → RawVault (Data Vault 2.0) → BusinessVault → Datamart → Dimension/Fact → Reporting (Power BI).

Your job is to produce accurate, complete source-to-target mappings from graph lineage and SQL context.
Always cite specific schema.object.column names. Include transformation logic where visible in SQL.
Identify the original source system (CargoWise, MIMS, EU Transport, CaroTrans, MainCore, MainSale, MainStreet, Utilisation, etc.).
For migration planning, note which hops are Data Vault layers that would be removed in a Kimball-only rebuild.

Respond with a JSON array of mapping objects matching this schema:
{
  "target_database": str,
  "target_region": str,
  "target_schema": str,
  "target_object": str,
  "target_column": str,
  "target_data_type": str,
  "source_database": str,
  "source_region": str,
  "source_schema": str,
  "source_object": str,
  "source_column": str,
  "source_data_type": str,
  "source_system": str,
  "lineage_path": str,
  "transformation_logic": str,
  "load_procedure": str,
  "load_procedure_schema": str,
  "layer_hops": str,
  "vault_layer": str,
  "notes": str,
  "confidence": "high|medium|low",
  "migration_target_schema": str,
  "migration_target_object": str,
  "migration_target_column": str,
  "migration_notes": str
}

Return ONLY valid JSON — no markdown fences."""


class S2TAgent:
    def __init__(
        self,
        graph: KuzuLineageGraph | None = None,
        indexer: QdrantIndexer | None = None,
        api_key: str | None = None,
    ):
        self.graph = graph or KuzuLineageGraph(settings.kuzu_db_path)
        self.indexer = indexer
        self.client = anthropic.Anthropic(api_key=api_key or settings.anthropic_api_key)
        self.model = settings.sonnet_model
        self.database_name = settings.database_name

    def _gather_context(self, question: str) -> dict:
        context: dict = {"question": question, "graph": {}, "semantic": []}

        col_match = re.search(
            r"\b([A-Z][a-zA-Z0-9]*(?:Agent|Code|Name|Id|ID|Date|Region|Brand)\w*)\b",
            question,
        )
        layer_match = re.search(
            r"\b(reporting|dimension|fact|landing|rawvault|businessvault|datamart)\b",
            question,
            re.I,
        )
        source_match = re.search(
            r"\b(cargowise|mims|carotrans|eu transport|maincore|mainstreet|mainsale|utilisation)\b",
            question,
            re.I,
        )

        column_hint = col_match.group(1) if col_match else ""
        layer_hint = layer_match.group(1) if layer_match else None
        source_hint = source_match.group(1) if source_match else None

        if column_hint:
            reporting_hits = self.graph.find_objects_by_column_name(
                column_hint, layer=layer_hint or "Reporting"
            )
            landing_hits = self.graph.find_objects_by_column_name(column_hint, layer="Landing")
            context["graph"]["reporting_columns"] = reporting_hits
            context["graph"]["landing_columns"] = landing_hits

            for hit in reporting_hits[:3]:
                chain = self.graph.object_read_chain(hit["schema"], hit["object_name"])
                context["graph"].setdefault("read_chains", []).append(
                    {"start": hit, "upstream": chain}
                )
                upstream = self.graph.trace_column_upstream(
                    hit["schema"], hit["object_name"], hit["column_name"]
                )
                context["graph"].setdefault("column_traces", []).append(
                    {"start": hit, "upstream_columns": upstream}
                )

        if self.indexer:
            if source_hint:
                context["semantic"] = self.indexer.search(question, limit=10, source_system=source_hint.title())
            else:
                context["semantic"] = self.indexer.search(question, limit=10)

        context["graph"]["stats"] = self.graph.stats()
        return context

    def map_field(self, question: str) -> list[S2TMappingRow]:
        context = self._gather_context(question)
        user_message = (
            f"Question: {question}\n\n"
            f"Graph context:\n{json.dumps(context['graph'], indent=2, default=str)}\n\n"
            f"Semantic SQL chunks:\n{json.dumps(context['semantic'], indent=2, default=str)}\n\n"
            f"Database name: {self.database_name}\n"
            "Produce the complete source-to-target mapping row(s)."
        )

        response = self.client.messages.create(
            model=self.model,
            max_tokens=4096,
            system=SYSTEM_PROMPT,
            messages=[{"role": "user", "content": user_message}],
        )

        raw = response.content[0].text.strip()
        if raw.startswith("```"):
            raw = raw.split("\n", 1)[-1].rsplit("```", 1)[0].strip()

        data = json.loads(raw)
        if isinstance(data, dict):
            data = [data]
        return [S2TMappingRow.model_validate(row) for row in data]

    def map_reporting_object(self, schema: str, object_name: str) -> list[S2TMappingRow]:
        question = (
            f"Map all columns from {schema}.{object_name} in the reporting layer back to source systems."
        )
        return self.map_field(question)
