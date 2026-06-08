"""Parse CargoWise source SQL (.txt) for column-level lineage."""

from __future__ import annotations

import re
from pathlib import Path

from s2t_agent.models import ColumnDef, ColumnMapping, ObjectDependency, ObjectKind, SqlObject
from s2t_agent.parser.sql_parser import (
    _extract_bare_column,
    _normalize_identifier,
    _resolve_expression_source,
    _split_select_list,
    extract_insert_targets,
)

CARGOWISE_PROC_RE = re.compile(
    r"(?:CREATE|ALTER)\s+PROC(?:EDURE)?\s+(?:\[?(?P<schema>\w+)\]?\.)?\[?(?P<name>[\w]+)\]?",
    re.IGNORECASE,
)

INSERT_WITH_COLS_RE = re.compile(
    r"Insert\s+into\s+(?:\[?(?P<schema>\w+)\]?\.)?\[?(?P<table>[\w#]+)\]?\s*"
    r"\(\s*(?P<cols>[^)]+)\)\s*"
    r"Select\s+(?P<select>.+?)\s+from\s+",
    re.IGNORECASE | re.DOTALL,
)

INSERT_SELECT_RE = re.compile(
    r"Insert\s+(?:into\s+)?(?:\[?(?P<schema>\w+)\]?\.)?\[?(?P<table>[\w#]+)\]?\s*"
    r"(?:\(\s*(?P<cols>[^)]+)\)\s*)?"
    r"Select\s+(?P<select>.+?)\s+from\s+",
    re.IGNORECASE | re.DOTALL,
)

UPDATE_SET_RE = re.compile(
    r"Update\s+(?:\[?(?P<target_schema>\w+)\]?\.)?\[?(?P<target_table>[\w#]+)\]?\s+Set\s+"
    r"(?P<assignments>.+?)\s+from\s+(?P<from_clause>.+?)(?:\s+where\b|\s*$|\s*;|\s*--|\s*Update\b|\s*Insert\b|\s*End\b)",
    re.IGNORECASE | re.DOTALL,
)

SELECT_INTO_RE = re.compile(
    r"Select\s+(?P<select>.+?)\s+Into\s+(?:\[?(?P<schema>\w+)\]?\.)?\[?(?P<table>#[\w]+)\]?\s+"
    r"(?:From|from)\s+",
    re.IGNORECASE | re.DOTALL,
)

ASSIGNMENT_RE = re.compile(
    r"(?:\[?(?P<target_col>\w+)\]?|(?P<target_col2>\w+))\s*=\s*(?P<expr>[^,]+?)(?:\s*,\s*|\s*$)",
    re.IGNORECASE,
)

AU_MAO_TABLE_RE = re.compile(r"^AU_MAO_", re.IGNORECASE)

FROM_JOIN_CW_RE = re.compile(
    r"\b(?:FROM|JOIN)\s+(?:\[?(?P<schema>\w+)\]?\.)?\[?(?P<name>#?[\w]+)\]?\s+(?:AS\s+)?\[?(?P<alias>\w*)\]?",
    re.IGNORECASE,
)


def _extract_from_clause_context(sql_text: str, start: int, limit: int = 400) -> str:
    chunk = sql_text[start : start + limit]
    stop = re.search(r"\n\s*(where|insert|update|end)\b", chunk, re.IGNORECASE)
    if stop:
        chunk = chunk[: stop.start()]
    return chunk


def extract_cargowise_table_refs(sql_text: str) -> list[tuple[str, str, str]]:
    if not re.search(r"\bfrom\b", sql_text, re.IGNORECASE):
        sql_text = "from " + sql_text.lstrip()
    refs: list[tuple[str, str, str]] = []
    seen: set[tuple[str, str]] = set()
    for match in FROM_JOIN_CW_RE.finditer(sql_text):
        schema = _normalize_schema(match.group("schema") or "")
        name = _normalize_identifier(match.group("name") or "")
        alias = _normalize_identifier(match.group("alias") or "")
        if name.lower() in {"select", "where", "set", "values", "null", "not", "exists", "top"}:
            continue
        key = (schema, name)
        if key not in seen:
            seen.add(key)
            refs.append((schema, name, alias))
    return refs


CARGOWISE_OPERATIONAL_TABLES = {
    "jobshipment",
    "jobconsol",
    "jobheader",
    "jobdeclaration",
    "jobconshiplink",
    "jobconsoltransport",
    "jobsailing",
    "jobvoyorigin",
    "jobvoydestination",
    "jobdocaddress",
    "orgheader",
    "orgaddress",
    "acctransactionlines",
    "accchargecode",
    "glbbranch",
    "glbcompany",
    "glbdepartment",
    "glbstaff",
    "glbstaffbranch",
    "glbstaffcompany",
    "glbstaffdepartment",
    "glbstaffrole",
    "glbstaffrolebranch",
    "glbstaffrolecompany",
    "glbstaffroledepartment",
    "glbstaffrolestaff",
    "glbstaffstaff",
    "glbstaffstaffbranch",
    "glbstaffstaffcompany",
    "glbstaffstaffdepartment",
    "glbstaffstaffrole",
    "glbstaffstaffrolebranch",
    "glbstaffstaffrolecompany",
    "glbstaffstaffroledepartment",
    "glbstaffstaffrolestaff",
}

DEFAULT_SCHEMA = "dbo"
CARGOWISE_DATABASE = "OdysseyMFILVE_UserRepository"
CARGOWISE_LAYER = "CargoWiseSource"
CARGOWISE_STAGING_SCHEMA = "CargoWiseStaging"


def _strip_sql_comments(sql_text: str) -> str:
    """Remove line and block comments so regex parsers don't match inside them."""
    sql_text = re.sub(r"/\*.*?\*/", " ", sql_text, flags=re.DOTALL)
    lines = []
    for line in sql_text.splitlines():
        if "--" in line:
            line = line[: line.index("--")]
        lines.append(line)
    return "\n".join(lines)


def discover_cargowise_files(root: Path) -> list[Path]:
    files: list[Path] = []
    for pattern in ("*.txt", "*.sql"):
        files.extend(root.glob(pattern))
    return sorted(files)


def parse_cargowise_header(sql_text: str, file_path: Path | None = None) -> tuple[str, str]:
    match = CARGOWISE_PROC_RE.search(sql_text)
    if not match:
        fallback = file_path.stem if file_path else "Unknown"
        return DEFAULT_SCHEMA, fallback
    schema = _normalize_identifier(match.group("schema") or DEFAULT_SCHEMA)
    name = _normalize_identifier(match.group("name") or "")
    return schema, name


def _normalize_schema(schema: str) -> str:
    schema = _normalize_identifier(schema)
    return schema or DEFAULT_SCHEMA


def _normalize_table(schema: str, table: str) -> tuple[str, str]:
    table = _normalize_identifier(table)
    schema = _normalize_schema(schema)
    if table.startswith("#"):
        return schema, table
    if not schema or schema.lower() == DEFAULT_SCHEMA:
        return DEFAULT_SCHEMA, table
    return schema, table


def _is_au_mao_table(name: str) -> bool:
    return bool(AU_MAO_TABLE_RE.match(name))


def _object_layer(schema: str, name: str) -> str:
    if name.startswith("#"):
        return "Temp"
    if _is_au_mao_table(name):
        return "CargoWiseStaging"
    if schema.lower() == CARGOWISE_STAGING_SCHEMA.lower():
        return "CargoWiseStaging"
    if name.lower() in CARGOWISE_OPERATIONAL_TABLES:
        return CARGOWISE_LAYER
    return CARGOWISE_LAYER


def _source_system_for(schema: str, name: str) -> str:
    if name.startswith("#"):
        return ""
    if _is_au_mao_table(name) or name.lower() in CARGOWISE_OPERATIONAL_TABLES:
        return "CargoWise"
    return "CargoWise"


def _parse_column_list(cols_text: str) -> list[str]:
    cols: list[str] = []
    for part in cols_text.split(","):
        col = _normalize_identifier(part.strip())
        if col:
            cols.append(col)
    return cols


CARGOWISE_COLUMN_PREFIX_TABLE: dict[str, str] = {
    "OH_": "OrgHeader",
    "OA_": "OrgAddress",
    "JS_": "JobShipment",
    "JK_": "JobConsol",
    "JN_": "JobConShipLink",
    "JE_": "JobDeclaration",
    "E2_": "JobDocAddress",
    "AL_": "AccTransactionLines",
    "JH_": "JobHeader",
    "JW_": "JobConsolTransport",
    "JX_": "JobSailing",
    "JA_": "JobVoyOrigin",
    "JB_": "JobVoyDestination",
}


def _resolve_cargowise_source(
    expr: str,
    table_refs: list[tuple[str, str, str]],
    default_schema: str,
    default_table: str,
) -> tuple[str, str, str]:
    source_col, source_schema, source_object = _resolve_expression_source(
        expr, table_refs, default_schema, default_table
    )

    col = source_col or _extract_bare_column(expr)
    if col:
        for prefix, table_name in CARGOWISE_COLUMN_PREFIX_TABLE.items():
            if col.startswith(prefix):
                return col, DEFAULT_SCHEMA, table_name

    if source_col and source_object and not source_object.startswith("#"):
        return source_col, source_schema or DEFAULT_SCHEMA, source_object
    if source_col and source_object:
        return source_col, source_schema or DEFAULT_SCHEMA, source_object
    return source_col, source_schema or DEFAULT_SCHEMA, source_object


def _select_item_to_mapping(
    expr: str,
    target_schema: str,
    target_object: str,
    target_column: str,
    table_refs: list[tuple[str, str, str]],
    default_schema: str,
    default_table: str,
    proc_schema: str,
    proc_name: str,
) -> ColumnMapping:
    source_col, source_schema, source_object = _resolve_cargowise_source(
        expr, table_refs, default_schema, default_table
    )
    return ColumnMapping(
        target_schema=target_schema,
        target_object=target_object,
        target_column=target_column,
        source_schema=source_schema,
        source_object=source_object,
        source_column=source_col,
        expression=expr.strip()[:500],
        via_procedure=proc_name,
        via_procedure_schema=proc_schema,
    )


def extract_insert_column_mappings(
    sql_text: str, proc_schema: str, proc_name: str
) -> list[ColumnMapping]:
    mappings: list[ColumnMapping] = []
    for match in INSERT_WITH_COLS_RE.finditer(sql_text):
        tgt_schema, tgt_table = _normalize_table(match.group("schema") or "", match.group("table") or "")
        if tgt_table.startswith("#"):
            continue
        target_cols = _parse_column_list(match.group("cols") or "")
        select_list = match.group("select") or ""
        context = _extract_from_clause_context(sql_text, match.end())
        table_refs = extract_cargowise_table_refs(context)
        default_schema, default_table = ("", "")
        if table_refs:
            default_schema, default_table, _ = table_refs[0]

        select_parts = _split_select_list(select_list)
        for idx, target_col in enumerate(target_cols):
            if idx >= len(select_parts):
                break
            expr = select_parts[idx].strip()
            alias = _extract_bare_column(expr)
            if re.search(r"\bas\b", expr, re.IGNORECASE):
                alias_match = re.search(r"\bas\s+\[?(\w+)\]?\s*$", expr, re.IGNORECASE)
                if alias_match:
                    alias = _normalize_identifier(alias_match.group(1))
            mapping = _select_item_to_mapping(
                expr,
                tgt_schema,
                tgt_table,
                target_col,
                table_refs,
                default_schema,
                default_table,
                proc_schema,
                proc_name,
            )
            if mapping.source_column or mapping.expression:
                mappings.append(mapping)

    return mappings


def extract_positional_insert_mappings(
    sql_text: str,
    proc_schema: str,
    proc_name: str,
    table_columns: dict[tuple[str, str], list[str]],
) -> list[ColumnMapping]:
    mappings: list[ColumnMapping] = []
    for match in INSERT_SELECT_RE.finditer(sql_text):
        if match.group("cols"):
            continue
        tgt_schema, tgt_table = _normalize_table(match.group("schema") or "", match.group("table") or "")
        if tgt_table.startswith("#"):
            continue
        target_cols = table_columns.get((tgt_schema, tgt_table), [])
        if not target_cols:
            continue
        select_list = match.group("select") or ""
        context = _extract_from_clause_context(sql_text, match.end())
        table_refs = extract_cargowise_table_refs(context)
        default_schema, default_table = ("", "")
        if table_refs:
            default_schema, default_table, _ = table_refs[0]

        select_parts = _split_select_list(select_list)
        for idx, target_col in enumerate(target_cols):
            if idx >= len(select_parts):
                break
            expr = select_parts[idx].strip()
            mapping = _select_item_to_mapping(
                expr,
                tgt_schema,
                tgt_table,
                target_col,
                table_refs,
                default_schema,
                default_table,
                proc_schema,
                proc_name,
            )
            if mapping.source_column or len(mapping.expression) > 2:
                mappings.append(mapping)
    return mappings


def extract_update_mappings(sql_text: str, proc_schema: str, proc_name: str) -> list[ColumnMapping]:
    mappings: list[ColumnMapping] = []
    for match in UPDATE_SET_RE.finditer(sql_text):
        tgt_schema, tgt_table = _normalize_table(
            match.group("target_schema") or "", match.group("target_table") or ""
        )
        if tgt_table.startswith("#"):
            continue
        from_clause = match.group("from_clause") or ""
        table_refs = extract_cargowise_table_refs(f"from {from_clause}")
        default_schema, default_table = tgt_schema, tgt_table
        assignments = match.group("assignments") or ""
        for assign_match in ASSIGNMENT_RE.finditer(assignments):
            target_col = _normalize_identifier(assign_match.group("target_col") or assign_match.group("target_col2") or "")
            expr = (assign_match.group("expr") or "").strip()
            if not target_col or not expr:
                continue
            mapping = _select_item_to_mapping(
                expr,
                tgt_schema,
                tgt_table,
                target_col,
                table_refs,
                default_schema,
                default_table,
                proc_schema,
                proc_name,
            )
            if mapping.source_column or mapping.expression:
                mappings.append(mapping)
    return mappings


def extract_select_into_mappings(sql_text: str, proc_schema: str, proc_name: str) -> list[ColumnMapping]:
    mappings: list[ColumnMapping] = []
    for match in SELECT_INTO_RE.finditer(sql_text):
        tgt_schema, tgt_table = _normalize_table(match.group("schema") or "", match.group("table") or "")
        select_list = match.group("select") or ""
        context = _extract_from_clause_context(sql_text, match.end(), limit=6000)
        table_refs = extract_cargowise_table_refs(context)
        default_schema, default_table = ("", "")
        if table_refs:
            default_schema, default_table, _ = table_refs[0]

        for part in _split_select_list(select_list):
            part = part.strip()
            if not part:
                continue
            part = re.sub(r"^distinct\s+", "", part, flags=re.IGNORECASE).strip()
            alias_match = re.search(r"\bas\s+\[?(\w+)\]?\s*$", part, re.IGNORECASE)
            if alias_match:
                target_col = _normalize_identifier(alias_match.group(1))
                expr = part[: alias_match.start()].strip()
            else:
                target_col = _extract_bare_column(part)
                expr = part
            if not target_col:
                continue
            mapping = _select_item_to_mapping(
                expr,
                tgt_schema,
                tgt_table,
                target_col,
                table_refs,
                default_schema,
                default_table,
                proc_schema,
                proc_name,
            )
            if mapping.source_column or mapping.expression:
                mappings.append(mapping)
    return mappings


def bridge_au_mao_to_staging(mapping: ColumnMapping) -> ColumnMapping | None:
    """Mirror dbo.AU_MAO_* column mappings onto CargoWiseStaging.* in MaintelSynapseDB."""
    if not _is_au_mao_table(mapping.target_object):
        return None
    if mapping.target_schema.lower() != DEFAULT_SCHEMA:
        return None
    if not mapping.target_column:
        return None
    return ColumnMapping(
        target_schema=CARGOWISE_STAGING_SCHEMA,
        target_object=mapping.target_object,
        target_column=mapping.target_column,
        source_schema=mapping.target_schema,
        source_object=mapping.target_object,
        source_column=mapping.target_column,
        expression="CargoWise replication",
        via_procedure=mapping.via_procedure,
        via_procedure_schema=mapping.via_procedure_schema,
    )


def collect_objects_from_mappings(
    mappings: list[ColumnMapping],
    file_path: str,
    proc_schema: str,
    proc_name: str,
) -> list[SqlObject]:
    seen: set[tuple[str, str]] = set()
    objects: list[SqlObject] = []

    proc_obj = SqlObject(
        name=proc_name,
        schema=proc_schema,
        kind=ObjectKind.PROCEDURE,
        layer=CARGOWISE_LAYER,
        file_path=file_path,
        source_system="CargoWise",
        region="AU",
        columns=[],
    )
    objects.append(proc_obj)

    def add_obj(schema: str, name: str, columns: list[ColumnDef]) -> None:
        if not name:
            return
        key = (schema, name)
        if key in seen:
            if columns:
                for obj in objects:
                    if obj.schema == schema and obj.name == name:
                        existing = {c.name.lower() for c in obj.columns}
                        for col in columns:
                            if col.name.lower() not in existing:
                                obj.columns.append(col)
            return
        seen.add(key)
        objects.append(
            SqlObject(
                name=name,
                schema=schema,
                kind=ObjectKind.TABLE,
                layer=_object_layer(schema, name),
                file_path=file_path,
                source_system=_source_system_for(schema, name),
                region="AU",
                columns=columns,
            )
        )

    for mapping in mappings:
        if mapping.target_object and mapping.target_column:
            add_obj(
                mapping.target_schema,
                mapping.target_object,
                [ColumnDef(name=mapping.target_column)],
            )
        if mapping.source_object and mapping.source_column:
            add_obj(
                mapping.source_schema or DEFAULT_SCHEMA,
                mapping.source_object,
                [ColumnDef(name=mapping.source_column)],
            )

    return objects


def parse_cargowise_file(
    file_path: Path,
    table_columns: dict[tuple[str, str], list[str]] | None = None,
) -> tuple[SqlObject | None, list[ColumnMapping], list[ObjectDependency], list[SqlObject]]:
    sql_text = _strip_sql_comments(file_path.read_text(encoding="utf-8", errors="replace"))
    proc_schema, proc_name = parse_cargowise_header(sql_text, file_path)
    if not proc_name:
        return None, [], [], []

    table_columns = table_columns or {}
    mappings: list[ColumnMapping] = []
    mappings.extend(extract_insert_column_mappings(sql_text, proc_schema, proc_name))
    mappings.extend(extract_update_mappings(sql_text, proc_schema, proc_name))
    mappings.extend(extract_select_into_mappings(sql_text, proc_schema, proc_name))
    mappings.extend(extract_positional_insert_mappings(sql_text, proc_schema, proc_name, table_columns))

    bridged: list[ColumnMapping] = []
    for mapping in mappings:
        bridge = bridge_au_mao_to_staging(mapping)
        if bridge:
            bridged.append(bridge)
    mappings.extend(bridged)

    objects = collect_objects_from_mappings(mappings, str(file_path), proc_schema, proc_name)

    dependencies: list[ObjectDependency] = []
    for src_schema, src_name, _ in extract_cargowise_table_refs(sql_text):
        if src_name.startswith("#") or src_name.lower() == proc_name.lower():
            continue
        dependencies.append(
            ObjectDependency(
                source_schema=_normalize_schema(src_schema),
                source_object=src_name,
                target_schema=proc_schema,
                target_object=proc_name,
                dependency_type="READS",
                via_procedure=proc_name,
                via_procedure_schema=proc_schema,
            )
        )

    for tgt_schema, tgt_name in extract_insert_targets(sql_text):
        if tgt_name.startswith("#"):
            continue
        tgt_schema, tgt_name = _normalize_table(tgt_schema, tgt_name)
        dependencies.append(
            ObjectDependency(
                source_schema=proc_schema,
                source_object=proc_name,
                target_schema=tgt_schema,
                target_object=tgt_name,
                dependency_type="WRITES",
                via_procedure=proc_name,
                via_procedure_schema=proc_schema,
            )
        )

    proc_obj = next((o for o in objects if o.name == proc_name and o.schema == proc_schema), None)
    return proc_obj, mappings, dependencies, objects
