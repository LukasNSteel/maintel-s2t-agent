"""Parse T-SQL DDL and DML from MaintelSynapseDB .sql files."""

from __future__ import annotations

import re
from pathlib import Path

import sqlglot
from sqlglot import exp

from s2t_agent.models import ColumnDef, ColumnMapping, ObjectDependency, ObjectKind, SqlObject
from s2t_agent.source_system import detect_layer, detect_region, detect_source_system

CREATE_OBJECT_RE = re.compile(
    r"CREATE\s+(?:OR\s+ALTER\s+)?(TABLE|VIEW|PROC(?:EDURE)?|FUNCTION)\s+"
    r"(?:\[?(?P<schema>\w+)\]?\.)?\[?(?P<name>[\w]+)\]?",
    re.IGNORECASE,
)

QUALIFIED_NAME_RE = re.compile(
    r"(?<![\w\[])(?:\[?(?P<schema>\w+)\]?\.)?\[?(?P<name>[\w]+)\]?(?=\s*(?:\.|\s|,|\)|$|as\b))",
    re.IGNORECASE,
)

COLUMN_DEF_RE = re.compile(
    r"^\s*\[?(?P<name>\w+)\]?\s+"
    r"(?P<type>[A-Z]+(?:\s*\(\s*[\w,\s]+\s*\))?(?:\s*\(\s*[\w,\s]+\s*,\s*[\w,\s]+\s*\))?"
    r"(?:\s+IDENTITY\s*\([^)]+\))?"
    r"(?:\s+NULL|\s+NOT\s+NULL)?)",
    re.IGNORECASE | re.MULTILINE,
)

SELECT_ALIAS_RE = re.compile(
    r"(?P<expr>.*?)\s+AS\s+\[?(?P<alias>\w+)\]?",
    re.IGNORECASE | re.DOTALL,
)

FROM_JOIN_RE = re.compile(
    r"\b(?:FROM|JOIN)\s+(?:\[?(?P<schema>\w+)\]?\.)?\[?(?P<name>[\w]+)\]?\s+(?:AS\s+)?\[?(?P<alias>\w*)\]?",
    re.IGNORECASE,
)

INSERT_INTO_RE = re.compile(
    r"INSERT\s+INTO\s+(?:\[?(?P<schema>\w+)\]?\.)?\[?(?P<name>[\w]+)\]?",
    re.IGNORECASE,
)

SYSTEM_COLUMNS = {
    "vaultcreatedat",
    "vaultbatchid",
    "vaultsourcesystem",
    "vaultdatahash",
    "sysbatchid",
    "syscreatedat",
    "sysmodifiedon",
    "sysdmloperation",
    "syssourcesystem",
    "hub",
    "hash",
    "pit",
    "isdeleted",
}


def _normalize_identifier(value: str | None) -> str:
    if not value:
        return ""
    return value.strip("[]").strip()


def _is_system_column(name: str) -> bool:
    lower = name.lower()
    if lower in SYSTEM_COLUMNS:
        return True
    return lower.endswith("hash") or lower.endswith("id") and "identifier" not in lower and len(lower) < 12


def parse_create_header(sql_text: str) -> tuple[ObjectKind | None, str, str]:
    match = CREATE_OBJECT_RE.search(sql_text)
    if not match:
        return None, "", ""
    kind_raw = match.group(1).upper()
    kind_map = {
        "TABLE": ObjectKind.TABLE,
        "VIEW": ObjectKind.VIEW,
        "PROC": ObjectKind.PROCEDURE,
        "PROCEDURE": ObjectKind.PROCEDURE,
        "FUNCTION": ObjectKind.FUNCTION,
    }
    return kind_map[kind_raw], _normalize_identifier(match.group("schema")), _normalize_identifier(match.group("name"))


def parse_table_columns(ddl_block: str) -> list[ColumnDef]:
    columns: list[ColumnDef] = []
    paren_match = re.search(r"\(\s*(.*)\s*\)\s*(?:WITH|$)", ddl_block, re.DOTALL | re.IGNORECASE)
    if not paren_match:
        return columns
    body = paren_match.group(1)
    for line in body.splitlines():
        line = line.strip().rstrip(",")
        if not line or line.upper().startswith(("CONSTRAINT", "PRIMARY", "FOREIGN", "UNIQUE", "CHECK")):
            continue
        col_match = COLUMN_DEF_RE.match(line)
        if col_match:
            columns.append(
                ColumnDef(
                    name=_normalize_identifier(col_match.group("name")),
                    data_type=col_match.group("type").strip(),
                    is_nullable="NOT NULL" not in line.upper(),
                )
            )
    return columns


def _try_sqlglot_tables(sql_text: str) -> list[tuple[str, str]]:
    refs: list[tuple[str, str]] = []
    try:
        for statement in sqlglot.parse(sql_text, read="tsql"):
            if statement is None:
                continue
            for table in statement.find_all(exp.Table):
                schema = _normalize_identifier(table.db or "")
                name = _normalize_identifier(table.name or "")
                if name:
                    refs.append((schema, name))
    except Exception:
        pass
    return refs


def extract_from_join_refs(sql_text: str) -> list[tuple[str, str, str]]:
    refs: list[tuple[str, str, str]] = []
    seen: set[tuple[str, str]] = set()
    for match in FROM_JOIN_RE.finditer(sql_text):
        schema = _normalize_identifier(match.group("schema") or "")
        name = _normalize_identifier(match.group("name") or "")
        alias = _normalize_identifier(match.group("alias") or "")
        if name.lower() in {"select", "where", "set", "values", "null", "not", "exists", "top"}:
            continue
        key = (schema, name)
        if key not in seen:
            seen.add(key)
            refs.append((schema, name, alias))
    for schema, name in _try_sqlglot_tables(sql_text):
        key = (schema, name)
        if key not in seen:
            seen.add(key)
            refs.append((schema, name, ""))
    return refs


def extract_insert_targets(sql_text: str) -> list[tuple[str, str]]:
    targets: list[tuple[str, str]] = []
    for match in INSERT_INTO_RE.finditer(sql_text):
        schema = _normalize_identifier(match.group("schema") or "")
        name = _normalize_identifier(match.group("name") or "")
        targets.append((schema, name))
    return targets


def extract_select_mappings(sql_text: str, proc_schema: str, proc_name: str) -> list[ColumnMapping]:
    """Extract column alias mappings from the outermost SELECT in a proc/view body."""
    mappings: list[ColumnMapping] = []
    select_blocks = re.findall(r"select\b(.*?)(?:\bfrom\b)", sql_text, re.IGNORECASE | re.DOTALL)
    if not select_blocks:
        return mappings

    # Use the last substantial SELECT (often the main output SELECT in procs)
    select_list = select_blocks[-1]
    parts = _split_select_list(select_list)
    table_refs = extract_from_join_refs(sql_text)
    default_schema, default_table = ("", "")
    if table_refs:
        default_schema, default_table, _ = table_refs[0]

    for part in parts:
        part = part.strip()
        if not part:
            continue
        alias_match = SELECT_ALIAS_RE.search(part)
        if alias_match:
            expr = alias_match.group("expr").strip()
            alias = _normalize_identifier(alias_match.group("alias"))
        else:
            expr = part.strip()
            alias = _extract_bare_column(expr)

        if not alias:
            continue

        source_col, source_schema, source_object = _resolve_expression_source(expr, table_refs, default_schema, default_table)
        mappings.append(
            ColumnMapping(
                target_schema=proc_schema,
                target_object=proc_name,
                target_column=alias,
                source_schema=source_schema,
                source_object=source_object,
                source_column=source_col,
                expression=expr[:500],
                via_procedure=proc_name,
                via_procedure_schema=proc_schema,
            )
        )
    return mappings


def _split_select_list(select_list: str) -> list[str]:
    parts: list[str] = []
    depth = 0
    current: list[str] = []
    for char in select_list:
        if char == "(":
            depth += 1
        elif char == ")":
            depth = max(0, depth - 1)
        if char == "," and depth == 0:
            parts.append("".join(current))
            current = []
            continue
        current.append(char)
    if current:
        parts.append("".join(current))
    return parts


def _extract_bare_column(expr: str) -> str:
    expr = expr.strip()
    if re.match(r"^[\w\[\]\.]+\.[\w\[\]]+$", expr):
        return _normalize_identifier(expr.split(".")[-1])
    if re.match(r"^[\w\[\]]+$", expr):
        return _normalize_identifier(expr)
    return ""


def _resolve_expression_source(
    expr: str,
    table_refs: list[tuple[str, str, str]],
    default_schema: str,
    default_table: str,
) -> tuple[str, str, str]:
    expr = expr.strip()
    alias_map = {alias.lower(): (schema, name) for schema, name, alias in table_refs if alias}
    alias_map.update({name.lower(): (schema, name) for schema, name, _ in table_refs})

    dot_match = re.match(r"(?:\[?(\w+)\]?\.)?(?:\[?(\w+)\]?\.)?\[?(\w+)\]?", expr)
    if dot_match:
        a, b, c = dot_match.groups()
        if c and b and a:
            return c, b, a  # alias.col → resolve below
        if c and b:
            key = b.lower()
            if key in alias_map:
                schema, obj = alias_map[key]
                return c, schema, obj
            return c, default_schema, b
        if c:
            return c, default_schema, default_table

    col_match = re.match(r"\[?(\w+)\]?", expr)
    if col_match and len(expr) < 40:
        return col_match.group(1), default_schema, default_table
    return "", "", ""


def parse_sql_file(file_path: Path) -> tuple[SqlObject | None, list[ColumnMapping], list[ObjectDependency]]:
    sql_text = file_path.read_text(encoding="utf-8", errors="replace")
    kind, schema, name = parse_create_header(sql_text)
    if kind is None or not schema or not name:
        return None, [], []

    rel_path = str(file_path)
    layer = detect_layer(schema, rel_path)
    source_system = detect_source_system(schema, name, rel_path)
    region = detect_region(schema, name, rel_path)

    columns: list[ColumnDef] = []
    if kind == ObjectKind.TABLE:
        columns = parse_table_columns(sql_text)
    elif kind in (ObjectKind.VIEW, ObjectKind.PROCEDURE, ObjectKind.FUNCTION):
        # For views/procs, infer output columns from SELECT aliases where possible
        for mapping in extract_select_mappings(sql_text, schema, name):
            if mapping.target_column and not _is_system_column(mapping.target_column):
                columns.append(ColumnDef(name=mapping.target_column, data_type=""))

    obj = SqlObject(
        name=name,
        schema=schema,
        kind=kind,
        layer=layer,
        file_path=rel_path,
        source_system=source_system,
        region=region,
        columns=columns,
        ddl_snippet=sql_text[:2000],
        body_snippet=sql_text[2000:4000] if len(sql_text) > 2000 else "",
    )

    mappings = extract_select_mappings(sql_text, schema, name) if kind != ObjectKind.TABLE else []
    dependencies: list[ObjectDependency] = []

    for src_schema, src_name, _ in extract_from_join_refs(sql_text):
        if src_name.lower() in {name.lower(), "dual"}:
            continue
        dependencies.append(
            ObjectDependency(
                source_schema=src_schema,
                source_object=src_name,
                target_schema=schema,
                target_object=name,
                dependency_type="READS",
                via_procedure=name if kind == ObjectKind.PROCEDURE else "",
                via_procedure_schema=schema if kind == ObjectKind.PROCEDURE else "",
            )
        )

    for tgt_schema, tgt_name in extract_insert_targets(sql_text):
        dependencies.append(
            ObjectDependency(
                source_schema=schema,
                source_object=name,
                target_schema=tgt_schema,
                target_object=tgt_name,
                dependency_type="WRITES",
                via_procedure=name if kind == ObjectKind.PROCEDURE else "",
                via_procedure_schema=schema if kind == ObjectKind.PROCEDURE else "",
            )
        )

    return obj, mappings, dependencies


def discover_sql_files(root: Path) -> list[Path]:
    return sorted(root.rglob("*.sql"))
