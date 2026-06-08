"""Build and query the lineage graph in Kuzu."""

from __future__ import annotations

import json
from pathlib import Path

import kuzu

from s2t_agent.models import ColumnMapping, ObjectDependency, SqlObject

SCHEMA_DDL = """
CREATE NODE TABLE IF NOT EXISTS SqlObject(
    id STRING,
    name STRING,
    schema STRING,
    kind STRING,
    layer STRING,
    source_system STRING,
    region STRING,
    file_path STRING,
    PRIMARY KEY(id)
);

CREATE NODE TABLE IF NOT EXISTS SqlColumn(
    id STRING,
    name STRING,
    data_type STRING,
    PRIMARY KEY(id)
);

CREATE NODE TABLE IF NOT EXISTS SourceSystem(
    name STRING,
    PRIMARY KEY(name)
);

CREATE NODE TABLE IF NOT EXISTS Layer(
    name STRING,
    PRIMARY KEY(name)
);

CREATE REL TABLE IF NOT EXISTS HAS_COLUMN(
    FROM SqlObject TO SqlColumn
);

CREATE REL TABLE IF NOT EXISTS IN_LAYER(
    FROM SqlObject TO Layer
);

CREATE REL TABLE IF NOT EXISTS FROM_SOURCE(
    FROM SqlObject TO SourceSystem
);

CREATE REL TABLE IF NOT EXISTS READS_FROM(
    FROM SqlObject TO SqlObject,
    via_procedure STRING DEFAULT '',
    via_procedure_schema STRING DEFAULT ''
);

CREATE REL TABLE IF NOT EXISTS WRITES_TO(
    FROM SqlObject TO SqlObject,
    via_procedure STRING DEFAULT '',
    via_procedure_schema STRING DEFAULT ''
);

CREATE REL TABLE IF NOT EXISTS DERIVES_FROM(
    FROM SqlColumn TO SqlColumn,
    expression STRING DEFAULT '',
    via_procedure STRING DEFAULT '',
    via_procedure_schema STRING DEFAULT ''
);
"""


def object_id(schema: str, name: str) -> str:
    return f"{schema}.{name}"


def column_id(schema: str, obj_name: str, col_name: str) -> str:
    return f"{schema}.{obj_name}.{col_name}"


class KuzuLineageGraph:
    def __init__(self, db_path: Path):
        db_path.parent.mkdir(parents=True, exist_ok=True)
        self.db = kuzu.Database(str(db_path))
        self.conn = kuzu.Connection(self.db)
        self._objects_seen: set[str] = set()
        self._columns_seen: set[str] = set()
        self._has_column_seen: set[str] = set()
        self._derives_seen: set[str] = set()
        self._reads_seen: set[str] = set()
        self._writes_seen: set[str] = set()
        self._layers_seen: set[str] = set()
        self._sources_seen: set[str] = set()
        self._in_layer_seen: set[str] = set()
        self._from_source_seen: set[str] = set()
        self._init_schema()

    def warm_caches(self) -> None:
        """Load existing node and relationship keys so additive ingest can merge safely."""
        for label, cache, field in (
            ("SqlObject", self._objects_seen, "id"),
            ("SqlColumn", self._columns_seen, "id"),
            ("Layer", self._layers_seen, "name"),
            ("SourceSystem", self._sources_seen, "name"),
        ):
            result = self.conn.execute(f"MATCH (n:{label}) RETURN n.{field}")
            while result.has_next():
                cache.add(result.get_next()[0])

        result = self.conn.execute("MATCH (o:SqlObject)-[:HAS_COLUMN]->(c:SqlColumn) RETURN o.id, c.id")
        while result.has_next():
            oid, cid = result.get_next()
            self._has_column_seen.add(f"{oid}|{cid}")

        res = self.conn.execute("MATCH (t:SqlObject)-[r:READS_FROM]->(s:SqlObject) RETURN t.id, s.id, r.via_procedure")
        while res.has_next():
            t_id, s_id, proc = res.get_next()
            self._reads_seen.add(f"R|{t_id}|{s_id}|{proc or ''}")

        res = self.conn.execute("MATCH (s:SqlObject)-[r:WRITES_TO]->(t:SqlObject) RETURN s.id, t.id, r.via_procedure")
        while res.has_next():
            s_id, t_id, proc = res.get_next()
            self._writes_seen.add(f"W|{s_id}|{t_id}|{proc or ''}")

        res = self.conn.execute(
            "MATCH (tc:SqlColumn)-[r:DERIVES_FROM]->(sc:SqlColumn) RETURN tc.id, sc.id, r.via_procedure"
        )
        while res.has_next():
            tc, sc, proc = res.get_next()
            self._derives_seen.add(f"{tc}|{sc}|{proc or ''}")

        res = self.conn.execute("MATCH (o:SqlObject)-[:IN_LAYER]->(l:Layer) RETURN o.id, l.name")
        while res.has_next():
            oid, layer = res.get_next()
            self._in_layer_seen.add(f"{oid}|{layer}")

        res = self.conn.execute("MATCH (o:SqlObject)-[:FROM_SOURCE]->(s:SourceSystem) RETURN o.id, s.name")
        while res.has_next():
            oid, src = res.get_next()
            self._from_source_seen.add(f"{oid}|{src}")

    def _init_schema(self) -> None:
        for statement in SCHEMA_DDL.strip().split(";"):
            statement = statement.strip()
            if statement:
                self.conn.execute(statement)

    def clear(self) -> None:
        for rel in ("DERIVES_FROM", "WRITES_TO", "READS_FROM", "HAS_COLUMN", "IN_LAYER", "FROM_SOURCE"):
            self.conn.execute(f"MATCH ()-[r:{rel}]->() DELETE r")
        for node in ("SqlColumn", "SqlObject", "SourceSystem", "Layer"):
            self.conn.execute(f"MATCH (n:{node}) DELETE n")
        self._objects_seen.clear()
        self._columns_seen.clear()
        self._has_column_seen.clear()
        self._derives_seen.clear()
        self._reads_seen.clear()
        self._writes_seen.clear()
        self._layers_seen.clear()
        self._sources_seen.clear()
        self._in_layer_seen.clear()
        self._from_source_seen.clear()

    def _ensure_object(
        self,
        oid: str,
        name: str,
        schema: str,
        kind: str = "UNKNOWN",
        layer: str = "Other",
        source_system: str = "",
        region: str = "",
        file_path: str = "",
    ) -> None:
        if oid in self._objects_seen:
            return
        existing = self.conn.execute(
            "MATCH (o:SqlObject {id: $id}) RETURN o.id",
            parameters={"id": oid},
        )
        if existing.has_next():
            self._objects_seen.add(oid)
            return
        self.conn.execute(
            """
            CREATE (o:SqlObject {
                id: $id, name: $name, schema: $schema, kind: $kind,
                layer: $layer, source_system: $source_system, region: $region, file_path: $file_path
            })
            """,
            parameters={
                "id": oid,
                "name": name,
                "schema": schema,
                "kind": kind,
                "layer": layer,
                "source_system": source_system,
                "region": region,
                "file_path": file_path,
            },
        )
        self._objects_seen.add(oid)

    def _ensure_column(self, cid: str, name: str, data_type: str = "") -> None:
        if cid in self._columns_seen:
            return
        self.conn.execute(
            "CREATE (c:SqlColumn {id: $id, name: $name, data_type: $data_type})",
            parameters={"id": cid, "name": name, "data_type": data_type},
        )
        self._columns_seen.add(cid)

    def _ensure_has_column(self, oid: str, cid: str) -> None:
        key = f"{oid}|{cid}"
        if key in self._has_column_seen:
            return
        self.conn.execute(
            """
            MATCH (o:SqlObject {id: $oid}), (c:SqlColumn {id: $cid})
            CREATE (o)-[:HAS_COLUMN]->(c)
            """,
            parameters={"oid": oid, "cid": cid},
        )
        self._has_column_seen.add(key)

    def upsert_object(self, obj: SqlObject) -> None:
        oid = object_id(obj.schema, obj.name)
        layer_name = obj.layer.value if hasattr(obj.layer, "value") else str(obj.layer)
        self._ensure_object(
            oid,
            obj.name,
            obj.schema,
            obj.kind.value,
            layer_name,
            obj.source_system,
            obj.region,
            obj.file_path,
        )

        if layer_name not in self._layers_seen:
            self.conn.execute("CREATE (l:Layer {name: $name})", parameters={"name": layer_name})
            self._layers_seen.add(layer_name)
        layer_key = f"{oid}|{layer_name}"
        if layer_key not in self._in_layer_seen:
            self.conn.execute(
                """
                MATCH (o:SqlObject {id: $oid}), (l:Layer {name: $layer})
                CREATE (o)-[:IN_LAYER]->(l)
                """,
                parameters={"oid": oid, "layer": layer_name},
            )
            self._in_layer_seen.add(layer_key)

        if obj.source_system:
            if obj.source_system not in self._sources_seen:
                self.conn.execute(
                    "CREATE (s:SourceSystem {name: $name})",
                    parameters={"name": obj.source_system},
                )
                self._sources_seen.add(obj.source_system)
            src_key = f"{oid}|{obj.source_system}"
            if src_key not in self._from_source_seen:
                self.conn.execute(
                    """
                    MATCH (o:SqlObject {id: $oid}), (s:SourceSystem {name: $src})
                    CREATE (o)-[:FROM_SOURCE]->(s)
                    """,
                    parameters={"oid": oid, "src": obj.source_system},
                )
                self._from_source_seen.add(src_key)

        for col in obj.columns:
            cid = column_id(obj.schema, obj.name, col.name)
            self._ensure_column(cid, col.name, col.data_type)
            self._ensure_has_column(oid, cid)

    def add_dependency(self, dep: ObjectDependency) -> None:
        src_id = object_id(dep.source_schema, dep.source_object)
        tgt_id = object_id(dep.target_schema, dep.target_object)
        self._ensure_object(src_id, dep.source_object, dep.source_schema)
        self._ensure_object(tgt_id, dep.target_object, dep.target_schema)

        if dep.dependency_type == "WRITES":
            key = f"W|{tgt_id}|{src_id}|{dep.via_procedure}"
            if key in self._writes_seen:
                return
            self.conn.execute(
                """
                MATCH (s:SqlObject {id: $src}), (t:SqlObject {id: $tgt})
                CREATE (s)-[:WRITES_TO {via_procedure: $proc, via_procedure_schema: $proc_schema}]->(t)
                """,
                parameters={
                    "src": src_id,
                    "tgt": tgt_id,
                    "proc": dep.via_procedure,
                    "proc_schema": dep.via_procedure_schema,
                },
            )
            self._writes_seen.add(key)
        else:
            key = f"R|{tgt_id}|{src_id}|{dep.via_procedure}"
            if key in self._reads_seen:
                return
            self.conn.execute(
                """
                MATCH (t:SqlObject {id: $tgt}), (s:SqlObject {id: $src})
                CREATE (t)-[:READS_FROM {via_procedure: $proc, via_procedure_schema: $proc_schema}]->(s)
                """,
                parameters={
                    "src": src_id,
                    "tgt": tgt_id,
                    "proc": dep.via_procedure,
                    "proc_schema": dep.via_procedure_schema,
                },
            )
            self._reads_seen.add(key)

    def add_column_mapping(self, mapping: ColumnMapping) -> None:
        if not mapping.target_column:
            return
        tgt_cid = column_id(mapping.target_schema, mapping.target_object, mapping.target_column)
        tgt_oid = object_id(mapping.target_schema, mapping.target_object)

        self._ensure_object(tgt_oid, mapping.target_object, mapping.target_schema)
        self._ensure_column(tgt_cid, mapping.target_column)
        self._ensure_has_column(tgt_oid, tgt_cid)

        if mapping.source_column and mapping.source_object:
            src_cid = column_id(mapping.source_schema, mapping.source_object, mapping.source_column)
            self._ensure_object(
                object_id(mapping.source_schema, mapping.source_object),
                mapping.source_object,
                mapping.source_schema,
            )
            self._ensure_column(src_cid, mapping.source_column)

            key = f"{tgt_cid}|{src_cid}|{mapping.via_procedure}"
            if key in self._derives_seen:
                return
            self.conn.execute(
                """
                MATCH (tc:SqlColumn {id: $tgt}), (sc:SqlColumn {id: $src})
                CREATE (tc)-[:DERIVES_FROM {
                    expression: $expr,
                    via_procedure: $proc,
                    via_procedure_schema: $proc_schema
                }]->(sc)
                """,
                parameters={
                    "tgt": tgt_cid,
                    "src": src_cid,
                    "expr": mapping.expression[:1000],
                    "proc": mapping.via_procedure,
                    "proc_schema": mapping.via_procedure_schema,
                },
            )
            self._derives_seen.add(key)

    def trace_column_upstream(
        self,
        schema: str,
        object_name: str,
        column_name: str,
        max_hops: int = 12,
    ) -> list[dict]:
        """Walk DERIVES_FROM and READS_FROM upstream from a target column."""
        start_id = column_id(schema, object_name, column_name)
        query = """
        MATCH path = (start:SqlColumn {id: $start_id})-[:DERIVES_FROM*0..12]-(upstream:SqlColumn)
        OPTIONAL MATCH (upstream)<-[:HAS_COLUMN]-(obj:SqlObject)
        OPTIONAL MATCH (obj)-[:IN_LAYER]->(layer:Layer)
        OPTIONAL MATCH (obj)-[:FROM_SOURCE]->(src:SourceSystem)
        RETURN DISTINCT
            upstream.id AS column_id,
            upstream.name AS column_name,
            obj.id AS object_id,
            obj.schema AS schema,
            obj.name AS object_name,
            obj.layer AS layer,
            obj.region AS region,
            obj.source_system AS source_system,
            obj.file_path AS file_path,
            length(path) AS hop_distance
        ORDER BY hop_distance
        """
        result = self.conn.execute(query, parameters={"start_id": start_id})
        rows = []
        while result.has_next():
            row = result.get_next()
            rows.append(
                {
                    "column_id": row[0],
                    "column_name": row[1],
                    "object_id": row[2],
                    "schema": row[3],
                    "object_name": row[4],
                    "layer": row[5],
                    "region": row[6],
                    "source_system": row[7],
                    "file_path": row[8],
                    "hop_distance": row[9],
                }
            )
        return rows

    def find_objects_by_column_name(self, column_name: str, layer: str | None = None) -> list[dict]:
        query = """
        MATCH (o:SqlObject)-[:HAS_COLUMN]->(c:SqlColumn)
        WHERE lower(c.name) = lower($col)
        """
        if layer:
            query += " AND lower(o.layer) = lower($layer)"
        query += """
        OPTIONAL MATCH (o)-[:FROM_SOURCE]->(src:SourceSystem)
        RETURN o.id, o.schema, o.name, o.layer, o.region, c.name, o.file_path, src.name
        LIMIT 50
        """
        params: dict = {"col": column_name}
        if layer:
            params["layer"] = layer
        result = self.conn.execute(query, parameters=params)
        rows = []
        while result.has_next():
            row = result.get_next()
            rows.append(
                {
                    "object_id": row[0],
                    "schema": row[1],
                    "object_name": row[2],
                    "layer": row[3],
                    "region": row[4],
                    "column_name": row[5],
                    "file_path": row[6],
                    "source_system": row[7] or "",
                }
            )
        return rows

    def object_read_chain(self, schema: str, object_name: str, depth: int = 8) -> list[dict]:
        """BFS upstream object dependencies via READS_FROM."""
        start_id = object_id(schema, object_name)
        query = f"""
        MATCH path = (start:SqlObject {{id: $start_id}})-[:READS_FROM*1..{depth}]->(upstream:SqlObject)
        RETURN DISTINCT
            upstream.id AS id,
            upstream.schema AS schema,
            upstream.name AS name,
            upstream.layer AS layer,
            upstream.region AS region,
            upstream.source_system AS source_system,
            upstream.file_path AS file_path,
            length(path) AS hops
        ORDER BY hops
        """
        result = self.conn.execute(query, parameters={"start_id": start_id})
        rows = []
        while result.has_next():
            row = result.get_next()
            rows.append(
                {
                    "object_id": row[0],
                    "schema": row[1],
                    "object_name": row[2],
                    "layer": row[3],
                    "region": row[4],
                    "source_system": row[5],
                    "file_path": row[6],
                    "hops": row[7],
                }
            )
        return rows

    def stats(self) -> dict:
        counts = {}
        for label in ("SqlObject", "SqlColumn", "SourceSystem", "Layer"):
            result = self.conn.execute(f"MATCH (n:{label}) RETURN count(n)")
            counts[label] = result.get_next()[0]
        for rel in ("READS_FROM", "WRITES_TO", "DERIVES_FROM", "HAS_COLUMN"):
            result = self.conn.execute(f"MATCH ()-[r:{rel}]->() RETURN count(r)")
            counts[rel] = result.get_next()[0]
        return counts

    def export_subgraph_json(self, schema: str, object_name: str, depth: int = 6) -> str:
        start_id = object_id(schema, object_name)
        objects = self.object_read_chain(schema, object_name, depth)
        objects.insert(
            0,
            {
                "object_id": start_id,
                "schema": schema,
                "object_name": object_name,
                "layer": "",
                "region": "",
                "source_system": "",
                "file_path": "",
                "hops": 0,
            },
        )
        return json.dumps(objects, indent=2)
