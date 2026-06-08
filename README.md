# S2T Lineage Agent

GraphRAG source-to-target documentation agent for **MaintelSynapseDB**.

Parses ~8,300 `.sql` files, builds a **Kuzu lineage graph**, indexes SQL chunks in **Qdrant**, and uses **Claude Sonnet** to answer mapping questions and fill a structured **Excel** workbook.

## Architecture

```
MaintelSynapseDB/*.sql
        │
        ▼
  SQL Parser (sqlglot + regex)
        │
   ┌────┴────┐
   ▼         ▼
 Kuzu      Qdrant
 (graph)   (vectors)
   │         │
   └────┬────┘
        ▼
   GraphRAG Agent (Sonnet)
        │
        ▼
  Excel S2T Mapping
```

### Kuzu graph (lineage)

| Node | Purpose |
|------|---------|
| `SqlObject` | Table, view, procedure |
| `Column` | Column / field |
| `Layer` | Landing, RawVault, Dimension, Reporting, … |
| `SourceSystem` | CargoWise, MIMS, EU Transport, … |

| Relationship | Purpose |
|--------------|---------|
| `READS_FROM` | Proc/view reads upstream object |
| `WRITES_TO` | Proc writes to target object |
| `DERIVES_FROM` | Column mapped from upstream column |
| `HAS_COLUMN` | Object owns column |

### Qdrant (semantic RAG)

SQL files chunked (~1200 chars) with metadata (layer, source system, region, object name). Used when graph traversal alone is insufficient (complex transforms, comments, multi-hop procs).

### Excel output

| Target side | Source side | Lineage |
|-------------|-------------|---------|
| Database, Region, Schema, Object, Column, Data Type | Database, Region, Schema, Object, Column, Data Type, Source System | Path, transformation, load proc, layer hops, vault layer, migration notes |

## Colab GPU embedding (recommended)

The SQL warehouse stays on **Google Drive** (too large for GitHub). This repo has the embedding script only.

1. Upload `MaintelSynapseDB/` to `MyDrive/S2T/MaintelSynapseDB`
2. Open [`notebooks/colab_embed.ipynb`](notebooks/colab_embed.ipynb) in Colab (GPU runtime)
3. Add secrets: `QDRANT_URL`, `QDRANT_API_KEY`
4. Clone this repo to Drive and run — vectors go to Qdrant Cloud

Or from Colab after mounting Drive:

```bash
git clone https://github.com/LukasNSteel/maintel-s2t-agent.git /content/drive/MyDrive/S2T/maintel-s2t-agent
pip install sentence-transformers qdrant-client tqdm
SQL_ROOT=/content/drive/MyDrive/S2T/MaintelSynapseDB \
EMBEDDING_MODEL=BAAI/bge-large-en-v1.5 \
python /content/drive/MyDrive/S2T/maintel-s2t-agent/scripts/colab_embed_to_qdrant.py
```

Use **`BAAI/bge-large-en-v1.5`** (1024 dims) if your Qdrant collection is sized for 1024.

## Quick start (local)

### 1. Prerequisites

- Python 3.11+
- Docker (for Qdrant)
- Anthropic API key

### 2. Install

```bash
cd s2t-agent
python -m venv .venv
source .venv/bin/activate
pip install -e .
cp .env.example .env
# Edit .env — set ANTHROPIC_API_KEY
```

### 3. Start Qdrant

```bash
docker compose up -d
```

### 4. Ingest SQL (build graph + vectors)

```bash
# Full ingest (~8k files, first run takes several minutes)
s2t ingest

# Graph only (faster, no Docker needed)
s2t ingest --graph-only

# Vectors only
s2t ingest --vectors-only
```

### 5. Query lineage

```bash
# Graph trace without LLM
s2t trace Reporting SendingAgent --column SendingAgentCode

# Natural language → Excel
s2t ask "Map the SendAgent field from CargoWise source to the reporting layer"

# Create empty template
s2t template
```

Output appends to `./output/s2t_mapping.xlsx`.

## Example question

```
Map the SendAgent field from CargoWise source to Reporting.SendingAgent.SendingAgentCode
```

The agent will:

1. Query Kuzu for `SendAgent` / `SendingAgentCode` across layers
2. Walk `READS_FROM` and `DERIVES_FROM` upstream through RawVault → Landing
3. Pull relevant SQL chunks from Qdrant
4. Ask Sonnet to synthesize a complete mapping row
5. Append to Excel with transformation logic and migration notes

## Migration support (DV → Kimball)

Each Excel row includes migration columns:

- `Migration Target Schema/Object/Column` — proposed Kimball-only target
- `Migration Notes` — vault constructs to remove, business rules to preserve

The agent is instructed to flag Data Vault hops (Hub/Sat/Link/PIT) that would be eliminated in the greenfield design.

## Project layout

```
s2t-agent/
├── src/s2t_agent/
│   ├── parser/sql_parser.py    # T-SQL parsing & column extraction
│   ├── graph/kuzu_builder.py   # Lineage graph
│   ├── vector/qdrant_indexer.py
│   ├── agent/graph_rag.py      # Sonnet GraphRAG
│   ├── output/excel_writer.py
│   ├── ingest.py
│   └── cli.py
├── data/lineage.kuzu           # Created on ingest
├── output/s2t_mapping.xlsx     # Created on ask/template
└── docker-compose.yml
```

## Configuration (.env)

| Variable | Default | Description |
|----------|---------|-------------|
| `ANTHROPIC_API_KEY` | — | Sonnet API key |
| `SQL_ROOT` | `../MaintelSynapseDB` | Path to SQL repo |
| `QDRANT_URL` | `http://localhost:6333` | Qdrant endpoint |
| `KUZU_DB_PATH` | `./data/lineage.kuzu` | Graph database path |
| `EXCEL_OUTPUT_PATH` | `./output/s2t_mapping.xlsx` | Default Excel output |
| `SONNET_MODEL` | `claude-sonnet-4-20250514` | Anthropic model |

## Limitations & next steps

The parser uses sqlglot + regex heuristics — it handles the common MaintelSynapseDB patterns (CREATE TABLE, CREATE PROC with SELECT/FROM, CREATE VIEW) but will miss some dynamic SQL and deeply nested expressions. Graph edges improve over time as parser rules are refined.

Recommended next steps:

1. Run full ingest and validate SendAgent / Shipment / Order sample mappings
2. Add batch mode: `s2t map-all Reporting` to populate entire reporting layer
3. Tighten column-level `DERIVES_FROM` for PIT/vault patterns
4. Add a review UI or confidence-based flagging for low-quality mappings
