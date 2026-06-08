from __future__ import annotations

from enum import Enum
from typing import Literal

from pydantic import BaseModel, Field


class ObjectKind(str, Enum):
    TABLE = "TABLE"
    VIEW = "VIEW"
    PROCEDURE = "PROCEDURE"
    FUNCTION = "FUNCTION"


class Layer(str, Enum):
    LANDING = "Landing"
    SOURCE_STAGING = "SourceStaging"
    STAGING = "Staging"
    RAW_VAULT = "RawVault"
    BUSINESS_VAULT = "BusinessVault"
    BACKBONE = "Backbone"
    DATAMART = "Datamart"
    DIMENSION = "Dimension"
    FACT = "Fact"
    REPORTING = "Reporting"
    ETL = "ETL"
    SECURITY = "Security"
    PERMISSION = "Permission"
    REFERENCE = "Reference"
    OTHER = "Other"


class ColumnDef(BaseModel):
    name: str
    data_type: str = ""
    is_nullable: bool = True


class SqlObject(BaseModel):
    model_config = {"protected_namespaces": ()}

    name: str
    schema: str
    kind: ObjectKind
    layer: str
    file_path: str
    source_system: str = ""
    region: str = ""
    columns: list[ColumnDef] = Field(default_factory=list)
    ddl_snippet: str = ""
    body_snippet: str = ""


class ColumnMapping(BaseModel):
    target_schema: str
    target_object: str
    target_column: str
    source_schema: str = ""
    source_object: str = ""
    source_column: str = ""
    expression: str = ""
    via_procedure: str = ""
    via_procedure_schema: str = ""


class ObjectDependency(BaseModel):
    source_schema: str
    source_object: str
    target_schema: str
    target_object: str
    dependency_type: Literal["READS", "WRITES", "REFERENCES"] = "READS"
    via_procedure: str = ""
    via_procedure_schema: str = ""


class SqlChunk(BaseModel):
    id: str
    file_path: str
    object_schema: str
    object_name: str
    object_kind: str
    layer: str
    source_system: str
    region: str
    content: str
    start_line: int = 0


class LineageHop(BaseModel):
    hop_order: int
    layer: str
    database: str
    region: str
    schema_name: str
    object_name: str
    column_name: str
    transformation: str = ""
    load_object: str = ""
    load_object_schema: str = ""
    source_system: str = ""


class S2TMappingRow(BaseModel):
    """One row in the structured Excel output."""

    # Target (reporting / kimball layer)
    target_database: str = ""
    target_region: str = ""
    target_schema: str = ""
    target_object: str = ""
    target_column: str = ""
    target_data_type: str = ""

    # Source (operational / landing layer)
    source_database: str = ""
    source_region: str = ""
    source_schema: str = ""
    source_object: str = ""
    source_column: str = ""
    source_data_type: str = ""
    source_system: str = ""

    # Lineage metadata
    lineage_path: str = ""
    transformation_logic: str = ""
    load_procedure: str = ""
    load_procedure_schema: str = ""
    layer_hops: str = ""
    vault_layer: str = ""
    notes: str = ""
    confidence: str = "medium"

    # Migration (DV → Kimball)
    migration_target_schema: str = ""
    migration_target_object: str = ""
    migration_target_column: str = ""
    migration_notes: str = ""
