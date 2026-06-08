"""Detect source system and region from SQL object names and paths."""

from __future__ import annotations

import re
from pathlib import Path

SOURCE_SYSTEM_PATTERNS: list[tuple[str, str]] = [
    (r"cargowise", "CargoWise"),
    (r"carotrans", "CaroTrans"),
    (r"eutransport|eutrans|euwarehousing|eut\b", "EU Transport"),
    (r"mims", "MIMS"),
    (r"maincore", "MainCore"),
    (r"mainsale", "MainSale"),
    (r"mainstreet", "MainStreet"),
    (r"utilisation", "Utilisation"),
    (r"activedirectory", "Active Directory"),
]

REGION_SUFFIX_RE = re.compile(r"(?<![a-z])(AU|NZ|US|EU)(?![a-z])", re.IGNORECASE)

SCHEMA_TO_LAYER: dict[str, str] = {
    "landing": "Landing",
    "utilisationlanding": "Landing",
    "cargowisestaging": "SourceStaging",
    "maincorestaging": "SourceStaging",
    "mimsstaging": "SourceStaging",
    "staging": "Staging",
    "rawvault": "RawVault",
    "businessvault": "BusinessVault",
    "backbone": "Backbone",
    "datamart": "Datamart",
    "dimension": "Dimension",
    "fact": "Fact",
    "reporting": "Reporting",
    "etl": "ETL",
    "security": "Security",
    "permission": "Permission",
    "reference": "Reference",
    "dbo": "Other",
}


def detect_layer(schema: str, file_path: str) -> str:
    schema_key = schema.lower().replace(" ", "")
    if schema_key in SCHEMA_TO_LAYER:
        return SCHEMA_TO_LAYER[schema_key]

    path_lower = file_path.lower().replace("\\", "/")
    for fragment, layer in [
        ("/landing/", "Landing"),
        ("/cargowisestaging/", "SourceStaging"),
        ("/rawvault/", "RawVault"),
        ("/businessvault/", "BusinessVault"),
        ("/backbone/", "Backbone"),
        ("/datamart/", "Datamart"),
        ("/dimension/", "Dimension"),
        ("/fact/", "Fact"),
        ("/reporting/", "Reporting"),
    ]:
        if fragment in path_lower:
            return layer
    return "Other"


def detect_source_system(schema: str, object_name: str, file_path: str) -> str:
    haystack = f"{schema} {object_name} {file_path}".lower()
    for pattern, system in SOURCE_SYSTEM_PATTERNS:
        if re.search(pattern, haystack):
            return system
    return ""


def detect_region(schema: str, object_name: str, file_path: str) -> str:
    for token in (object_name, Path(file_path).stem, schema):
        match = REGION_SUFFIX_RE.search(token)
        if match:
            return match.group(1).upper()
        for part in re.split(r"[_\W]+", token):
            if part.upper() in {"AU", "NZ", "US", "EU"} and len(part) <= 3:
                return part.upper()
    return ""


def parse_vault_source_system_literals(sql_text: str) -> list[str]:
    literals = re.findall(
        r"'([^']*(?:Landing|Staging|RawVault|BusinessVault|CargoWise|MIMS)[^']*)'",
        sql_text,
    )
    return list(dict.fromkeys(literals))
