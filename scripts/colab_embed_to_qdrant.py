"""
Embed MaintelSynapseDB SQL files → Qdrant Cloud (Google Colab)

Setup in Colab:
  1. Runtime → Change runtime type → T4 GPU
  2. Upload MaintelSynapseDB folder to Google Drive
  3. Set secrets (left sidebar 🔑): QDRANT_URL, QDRANT_API_KEY
  4. Run cells below OR:  !python /content/drive/MyDrive/.../colab_embed_to_qdrant.py

Expected Drive layout:
  MyDrive/S2T/MaintelSynapseDB/**/*.sql
"""

from __future__ import annotations

import hashlib
import os
import re
import uuid
from pathlib import Path

# ── CONFIG (edit for your Drive path) ──────────────────────────────────────
DRIVE_SQL_ROOT = os.environ.get(
    "SQL_ROOT",
    "/content/drive/MyDrive/S2T/MaintelSynapseDB",
)
QDRANT_URL = os.environ.get("QDRANT_URL", "")
QDRANT_API_KEY = os.environ.get("QDRANT_API_KEY", "")
QDRANT_COLLECTION = os.environ.get("QDRANT_COLLECTION", "SourceToTarget")
EMBEDDING_MODEL = os.environ.get("EMBEDDING_MODEL", "BAAI/bge-large-en-v1.5")
CHUNK_SIZE = int(os.environ.get("CHUNK_SIZE", "1200"))
CHUNK_OVERLAP = int(os.environ.get("CHUNK_OVERLAP", "150"))
EMBED_BATCH_SIZE = int(os.environ.get("EMBED_BATCH_SIZE", "128"))
UPSERT_BATCH_SIZE = int(os.environ.get("UPSERT_BATCH_SIZE", "64"))
RECREATE_COLLECTION = os.environ.get("RECREATE_COLLECTION", "true").lower() == "true"

# Colab secrets fallback
try:
    from google.colab import userdata  # type: ignore

    QDRANT_URL = QDRANT_URL or userdata.get("QDRANT_URL")
    QDRANT_API_KEY = QDRANT_API_KEY or userdata.get("QDRANT_API_KEY")
except Exception:
    pass

CREATE_OBJECT_RE = re.compile(
    r"CREATE\s+(?:OR\s+ALTER\s+)?(TABLE|VIEW|PROC(?:EDURE)?|FUNCTION)\s+"
    r"(?:\[?(?P<schema>\w+)\]?\.)?\[?(?P<name>[\w]+)\]?",
    re.IGNORECASE,
)

SCHEMA_TO_LAYER = {
    "landing": "Landing",
    "staging": "Staging",
    "rawvault": "RawVault",
    "businessvault": "BusinessVault",
    "datamart": "Datamart",
    "dimension": "Dimension",
    "fact": "Fact",
    "reporting": "Reporting",
}


def detect_layer(schema: str, file_path: str) -> str:
    key = schema.lower()
    if key in SCHEMA_TO_LAYER:
        return SCHEMA_TO_LAYER[key]
    path = file_path.lower().replace("\\", "/")
    for frag, layer in [
        ("/landing/", "Landing"),
        ("/rawvault/", "RawVault"),
        ("/reporting/", "Reporting"),
    ]:
        if frag in path:
            return layer
    return "Other"


def detect_source_system(schema: str, name: str, file_path: str) -> str:
    hay = f"{schema} {name} {file_path}".lower()
    for pat, sys in [
        (r"cargowise", "CargoWise"),
        (r"mims", "MIMS"),
        (r"carotrans", "CaroTrans"),
        (r"eutransport", "EU Transport"),
        (r"maincore", "MainCore"),
    ]:
        if re.search(pat, hay):
            return sys
    return ""


def parse_header(text: str) -> tuple[str, str, str] | None:
    m = CREATE_OBJECT_RE.search(text)
    if not m or not m.group("schema") or not m.group("name"):
        return None
    return m.group(1).upper(), m.group("schema"), m.group("name")


def chunk_text(text: str, size: int, overlap: int) -> list[tuple[str, int]]:
    if len(text) <= size:
        return [(text, 0)]
    out, start = [], 0
    while start < len(text):
        end = min(len(text), start + size)
        out.append((text[start:end], start))
        if end >= len(text):
            break
        start = max(0, end - overlap)
    return out


def build_records(root: Path) -> list[dict]:
    from tqdm.auto import tqdm

    records: list[dict] = []
    files = sorted(root.rglob("*.sql"))
    print(f"Found {len(files)} .sql files — chunking (Drive can be slow)...", flush=True)
    for fp in tqdm(files, desc="Chunking SQL files"):
        text = fp.read_text(encoding="utf-8", errors="replace")
        parsed = parse_header(text)
        if not parsed:
            continue
        kind, schema, name = parsed
        rel = str(fp.relative_to(root))
        layer = detect_layer(schema, rel)
        source = detect_source_system(schema, name, rel)
        for idx, (body, offset) in enumerate(chunk_text(text, CHUNK_SIZE, CHUNK_OVERLAP)):
            header = (
                f"-- Object: [{schema}].[{name}] ({kind})\n"
                f"-- Layer: {layer} | Source: {source or 'N/A'}\n"
                f"-- File: {rel}\n\n"
            )
            chunk_id = hashlib.sha256(f"{rel}:{idx}".encode()).hexdigest()[:24]
            records.append(
                {
                    "id": chunk_id,
                    "content": header + body,
                    "file_path": rel,
                    "object_schema": schema,
                    "object_name": name,
                    "object_kind": kind,
                    "layer": layer,
                    "source_system": source,
                    "region": "",
                    "start_line": text[:offset].count("\n") + 1,
                }
            )
    return records


def main() -> None:
    import torch
    from qdrant_client import QdrantClient
    from qdrant_client.models import Distance, PointStruct, VectorParams
    from sentence_transformers import SentenceTransformer
    from tqdm.auto import tqdm

    if not QDRANT_URL or not QDRANT_API_KEY:
        raise SystemExit(
            "Set QDRANT_URL and QDRANT_API_KEY.\n"
            "In Colab: load secrets in the NOTEBOOK cell (not inside !python), e.g.\n"
            "  from google.colab import userdata\n"
            "  os.environ['QDRANT_URL'] = userdata.get('QDRANT_URL')\n"
            "  os.environ['QDRANT_API_KEY'] = userdata.get('QDRANT_API_KEY')\n"
            "Then run: !python scripts/colab_embed_to_qdrant.py"
        )

    root = Path(DRIVE_SQL_ROOT)
    if not root.exists():
        raise SystemExit(f"SQL root not found: {root}\nMount Drive and fix DRIVE_SQL_ROOT")

    device = "cuda" if torch.cuda.is_available() else "cpu"
    print(f"Device: {device}")
    if device == "cpu":
        print("Warning: no GPU detected — enable T4 in Runtime → Change runtime type")

    print(f"Loading {EMBEDDING_MODEL}...")
    model = SentenceTransformer(EMBEDDING_MODEL, device=device)
    dim = model.get_sentence_embedding_dimension()
    print(f"Vector size: {dim}")

    client = QdrantClient(url=QDRANT_URL, api_key=QDRANT_API_KEY)
    if RECREATE_COLLECTION and client.collection_exists(QDRANT_COLLECTION):
        print(f"Recreating collection {QDRANT_COLLECTION}")
        client.delete_collection(QDRANT_COLLECTION)
    if not client.collection_exists(QDRANT_COLLECTION):
        client.create_collection(
            collection_name=QDRANT_COLLECTION,
            vectors_config=VectorParams(size=dim, distance=Distance.COSINE),
        )

    print(f"Chunking SQL under {root}...")
    records = build_records(root)
    print(f"Chunks to embed: {len(records)}")

    for i in tqdm(range(0, len(records), EMBED_BATCH_SIZE), desc="Embed + upsert"):
        batch = records[i : i + EMBED_BATCH_SIZE]
        texts = [r["content"] for r in batch]
        vectors = model.encode(
            texts,
            batch_size=EMBED_BATCH_SIZE,
            show_progress_bar=False,
            convert_to_numpy=True,
            normalize_embeddings=True,
        )
        points = [
            PointStruct(
                id=str(uuid.uuid5(uuid.NAMESPACE_URL, r["id"])),
                vector=vec.tolist(),
                payload={k: v for k, v in r.items() if k != "content"},
            )
            for r, vec in zip(batch, vectors)
        ]
        # store content in payload for RAG (agent needs SQL text)
        for p, r in zip(points, batch):
            p.payload["content"] = r["content"]

        client.upsert(collection_name=QDRANT_COLLECTION, points=points)

    print(f"Done — {len(records)} vectors in '{QDRANT_COLLECTION}' ({dim}d)")


if __name__ == "__main__":
    main()
