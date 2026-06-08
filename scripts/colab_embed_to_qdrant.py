"""
Embed MaintelSynapseDB (+ optional CargoWise) SQL → Qdrant Cloud (Google Colab)

Setup in Colab:
  1. Runtime → Change runtime type → T4 GPU
  2. Upload MaintelSynapseDB (and optionally CargoWise/) to Google Drive
  3. Set secrets: QDRANT_URL, QDRANT_API_KEY
  4. Run notebooks/colab_embed.ipynb OR this script directly

Expected Drive layout:
  MyDrive/S2T/MaintelSynapseDB/**/*.sql
  MyDrive/S2T/CargoWise/**/*.{sql,txt}   (optional)
"""

from __future__ import annotations

import hashlib
import os
import re
import shutil
import time
import uuid
from pathlib import Path

# ── CONFIG (edit for your Drive path) ──────────────────────────────────────
DRIVE_SQL_ROOT = os.environ.get(
    "SQL_ROOT",
    "/content/drive/MyDrive/S2T/MaintelSynapseDB",
)
DRIVE_CARGOWISE_ROOT = os.environ.get(
    "CARGOWISE_ROOT",
    "/content/drive/MyDrive/S2T/CargoWise",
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
SCAN_PROGRESS_EVERY = int(os.environ.get("SCAN_PROGRESS_EVERY", "25"))
LOCAL_CACHE_ROOT = os.environ.get("LOCAL_CACHE_ROOT", "/content/s2t_sql_cache")
COPY_TO_LOCAL = os.environ.get("COPY_TO_LOCAL", "true").lower() == "true"
REFRESH_LOCAL_CACHE = os.environ.get("REFRESH_LOCAL_CACHE", "false").lower() == "true"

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
ALTER_PROC_RE = re.compile(
    r"ALTER\s+PROC(?:EDURE)?\s+(?:\[?(?P<schema>\w+)\]?\.)?\[?(?P<name>[\w]+)\]?",
    re.IGNORECASE,
)

SCHEMA_TO_LAYER = {
    "landing": "Landing",
    "staging": "Staging",
    "cargowisestaging": "SourceStaging",
    "rawvault": "RawVault",
    "businessvault": "BusinessVault",
    "datamart": "Datamart",
    "dimension": "Dimension",
    "fact": "Fact",
    "reporting": "Reporting",
    "dbo": "CargoWiseSource",
}

FILE_EXTENSIONS = (".sql", ".txt")


def log(msg: str) -> None:
    print(msg, flush=True)


def detect_layer(schema: str, file_path: str) -> str:
    key = schema.lower()
    if key in SCHEMA_TO_LAYER:
        return SCHEMA_TO_LAYER[key]
    path = file_path.lower().replace("\\", "/")
    if "/cargowise/" in path:
        return "CargoWiseSource"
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
        (r"cargowise|au_mao_", "CargoWise"),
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
    if m and m.group("schema") and m.group("name"):
        return m.group(1).upper(), m.group("schema"), m.group("name")
    m = ALTER_PROC_RE.search(text)
    if m and m.group("schema") and m.group("name"):
        return "PROCEDURE", m.group("schema"), m.group("name")
    return None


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


def discover_files(roots: list[tuple[Path, str]]) -> list[tuple[Path, Path]]:
    """Walk Drive folders with periodic progress (rglob on Drive can hang silently)."""
    discovered: list[tuple[Path, Path]] = []
    t0 = time.perf_counter()

    for root, label in roots:
        if not root.exists():
            log(f"  [{label}] skipped — not found: {root}")
            continue

        log(f"  [{label}] scanning {root} ...")
        dirs_seen = 0
        root_count = 0

        for dirpath, _, filenames in os.walk(root):
            dirs_seen += 1
            if dirs_seen % SCAN_PROGRESS_EVERY == 0:
                elapsed = time.perf_counter() - t0
                log(
                    f"    ... {dirs_seen} folders, {len(discovered)} files "
                    f"({elapsed:.0f}s elapsed)"
                )

            for fn in filenames:
                if not fn.lower().endswith(FILE_EXTENSIONS):
                    continue
                fp = Path(dirpath) / fn
                discovered.append((root, fp))
                root_count += 1

        log(f"  [{label}] done — {root_count} files in {dirs_seen} folders")

    discovered.sort(key=lambda x: str(x[1]))
    elapsed = time.perf_counter() - t0
    log(f"Total: {len(discovered)} files to chunk ({elapsed:.1f}s scan time)")
    return discovered


def _is_on_drive(path: Path) -> bool:
    return str(path).startswith("/content/drive")


def mirror_to_local(source: Path, label: str, cache_root: Path) -> Path:
    """Copy a Drive folder to Colab local disk once — chunking then runs 10–50× faster."""
    dest = cache_root / label
    if dest.exists() and not REFRESH_LOCAL_CACHE:
        log(f"  [{label}] local cache ready: {dest} (set REFRESH_LOCAL_CACHE=true to recopy)")
        return dest

    if dest.exists():
        log(f"  [{label}] removing stale cache {dest}")
        shutil.rmtree(dest)

    from tqdm.auto import tqdm

    files: list[Path] = []
    for dirpath, _, filenames in os.walk(source):
        for fn in filenames:
            if fn.lower().endswith(FILE_EXTENSIONS):
                files.append(Path(dirpath) / fn)

    log(f"  [{label}] copying {len(files)} files: {source} → {dest}")
    log("  (Drive → local copy is slow once; chunking/embed after this is much faster)")
    t0 = time.perf_counter()

    for src in tqdm(files, desc=f"Copy {label} to local", unit="file", mininterval=1.0):
        rel = src.relative_to(source)
        tgt = dest / rel
        tgt.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, tgt)

    log(f"  [{label}] copy done in {time.perf_counter() - t0:.1f}s → {dest}")
    return dest


def resolve_read_roots(
    sql_root: Path,
    cargowise_root: Path,
) -> list[tuple[Path, str]]:
    """Pick Drive paths or fast local cache paths for scanning/chunking."""
    cache_root = Path(LOCAL_CACHE_ROOT)
    roots: list[tuple[Path, str]] = []

    for source, label in [
        (sql_root, "MaintelSynapseDB"),
        (cargowise_root, "CargoWise"),
    ]:
        if not source.exists():
            continue
        if COPY_TO_LOCAL and _is_on_drive(source):
            roots.append((mirror_to_local(source, label, cache_root), label))
        else:
            roots.append((source, label))

    return roots


def build_records(file_entries: list[tuple[Path, Path]]) -> list[dict]:
    from tqdm.auto import tqdm

    records: list[dict] = []
    skipped = 0
    t0 = time.perf_counter()

    for root, fp in tqdm(file_entries, desc="Chunking files", unit="file", mininterval=1.0):
        try:
            text = fp.read_text(encoding="utf-8", errors="replace")
        except OSError as exc:
            log(f"  Warning: could not read {fp}: {exc}")
            skipped += 1
            continue

        parsed = parse_header(text)
        if not parsed:
            skipped += 1
            continue

        kind, schema, name = parsed
        rel = str(fp.relative_to(root))
        layer = detect_layer(schema, rel)
        source = detect_source_system(schema, name, rel)
        origin = root.name

        for idx, (body, offset) in enumerate(chunk_text(text, CHUNK_SIZE, CHUNK_OVERLAP)):
            header = (
                f"-- Object: [{schema}].[{name}] ({kind})\n"
                f"-- Layer: {layer} | Source: {source or 'N/A'} | Origin: {origin}\n"
                f"-- File: {rel}\n\n"
            )
            chunk_id = hashlib.sha256(f"{origin}/{rel}:{idx}".encode()).hexdigest()[:24]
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
                    "origin": origin,
                    "start_line": text[:offset].count("\n") + 1,
                }
            )

    elapsed = time.perf_counter() - t0
    log(
        f"Chunking complete: {len(records)} chunks from "
        f"{len(file_entries) - skipped} objects ({skipped} files skipped, {elapsed:.1f}s)"
    )
    return records


def embedding_dimension(model) -> int:
    if hasattr(model, "get_embedding_dimension"):
        return model.get_embedding_dimension()
    return model.get_sentence_embedding_dimension()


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

    sql_root = Path(DRIVE_SQL_ROOT)
    cargowise_root = Path(DRIVE_CARGOWISE_ROOT)

    if not sql_root.exists() and not cargowise_root.exists():
        raise SystemExit(
            f"No SQL roots found.\n"
            f"  SQL_ROOT={sql_root}\n"
            f"  CARGOWISE_ROOT={cargowise_root}\n"
            "Mount Drive and upload at least one folder."
        )

    device = "cuda" if torch.cuda.is_available() else "cpu"
    log(f"Device: {device}")
    if device == "cpu":
        log("Warning: no GPU detected — enable T4 in Runtime → Change runtime type")

    log(f"Loading {EMBEDDING_MODEL}...")
    t_load = time.perf_counter()
    model = SentenceTransformer(EMBEDDING_MODEL, device=device)
    dim = embedding_dimension(model)
    log(f"Vector size: {dim} (model loaded in {time.perf_counter() - t_load:.1f}s)")

    client = QdrantClient(url=QDRANT_URL, api_key=QDRANT_API_KEY)
    if RECREATE_COLLECTION and client.collection_exists(QDRANT_COLLECTION):
        log(f"Recreating collection {QDRANT_COLLECTION}")
        client.delete_collection(QDRANT_COLLECTION)
    if not client.collection_exists(QDRANT_COLLECTION):
        client.create_collection(
            collection_name=QDRANT_COLLECTION,
            vectors_config=VectorParams(size=dim, distance=Distance.COSINE),
        )

    log("Discovering SQL files (Drive scan — progress prints every "
        f"{SCAN_PROGRESS_EVERY} folders)...")
    read_roots = resolve_read_roots(sql_root, cargowise_root)
    if not read_roots:
        raise SystemExit(
            f"No SQL roots found.\n"
            f"  SQL_ROOT={sql_root}\n"
            f"  CARGOWISE_ROOT={cargowise_root}"
        )

    file_entries = discover_files(read_roots)
    if not file_entries:
        raise SystemExit("No .sql or .txt files found under configured roots.")

    records = build_records(file_entries)
    if not records:
        raise SystemExit("No chunks produced — check that files contain CREATE/ALTER PROC headers.")

    log(f"Embedding {len(records)} chunks → Qdrant '{QDRANT_COLLECTION}'...")
    t_embed = time.perf_counter()
    uploaded = 0

    for i in tqdm(
        range(0, len(records), EMBED_BATCH_SIZE),
        desc="Embed + upsert",
        unit="batch",
        mininterval=1.0,
    ):
        batch = records[i : i + EMBED_BATCH_SIZE]
        texts = [r["content"] for r in batch]
        vectors = model.encode(
            texts,
            batch_size=min(EMBED_BATCH_SIZE, len(texts)),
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
        for p, r in zip(points, batch):
            p.payload["content"] = r["content"]

        client.upsert(collection_name=QDRANT_COLLECTION, wait=True, points=points)
        uploaded += len(points)

    elapsed = time.perf_counter() - t_embed
    log(
        f"Done — {uploaded} vectors in '{QDRANT_COLLECTION}' ({dim}d) "
        f"[embed+upsert {elapsed:.1f}s, {uploaded / max(elapsed, 1):.1f} vec/s]"
    )


if __name__ == "__main__":
    main()
