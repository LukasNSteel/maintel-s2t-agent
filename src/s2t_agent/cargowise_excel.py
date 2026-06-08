"""Load CargoWise S2T Excel workbook into graph-ready structures."""

from __future__ import annotations

from pathlib import Path

import openpyxl

from s2t_agent.models import ColumnDef, ColumnMapping, ObjectKind, SqlObject

MAPPINGS_SHEET = "Mappings Revised"
REFERENCE_SHEET = "Reference Tables From User Repo"


def load_excel_target_objects(excel_path: Path) -> list[SqlObject]:
    """Create SqlObject entries for each target table/column in the S2T workbook."""
    wb = openpyxl.load_workbook(excel_path, read_only=True, data_only=True)
    ws = wb[MAPPINGS_SHEET]
    headers = [cell.value for cell in next(ws.iter_rows(min_row=1, max_row=1))]
    objects: dict[tuple[str, str], SqlObject] = {}

    for row in ws.iter_rows(min_row=2, values_only=True):
        data = dict(zip(headers, row))
        schema = (data.get("Target Schema") or "BusinessVault").strip()
        table = (data.get("Target Table") or "").strip()
        column = (data.get("Target Column") or "").strip()
        layer = (data.get("Target Layer") or "BusinessVault").strip()
        data_type = (data.get("Data Type") or "").strip()
        if not table or not column:
            continue

        key = (schema, table)
        if key not in objects:
            objects[key] = SqlObject(
                name=table,
                schema=schema,
                kind=ObjectKind.TABLE,
                layer=layer,
                file_path=str(excel_path),
                source_system="CargoWise",
                region="AU",
                columns=[],
            )
        objects[key].columns.append(ColumnDef(name=column, data_type=data_type))

    wb.close()
    return list(objects.values())


def load_excel_column_mappings(excel_path: Path) -> list[ColumnMapping]:
    """Load explicit source→target column rows when the workbook has them populated."""
    wb = openpyxl.load_workbook(excel_path, read_only=True, data_only=True)
    ws = wb[MAPPINGS_SHEET]
    headers = [cell.value for cell in next(ws.iter_rows(min_row=1, max_row=1))]
    mappings: list[ColumnMapping] = []

    for row in ws.iter_rows(min_row=2, values_only=True):
        data = dict(zip(headers, row))
        target_col = (data.get("Target Column") or "").strip()
        source_col = (data.get("Source Column") or "").strip()
        source_table = (data.get("Source Table") or "").strip()
        if not target_col or not source_col or not source_table:
            continue
        mappings.append(
            ColumnMapping(
                target_schema=(data.get("Target Schema") or "BusinessVault").strip(),
                target_object=(data.get("Target Table") or "").strip(),
                target_column=target_col,
                source_schema=(data.get("Source Schema") or "dbo").strip(),
                source_object=source_table,
                source_column=source_col,
                expression=(data.get("Source to Target Transformation Calculation if needed") or "").strip(),
                via_procedure="CargoWise S2T Workbook",
                via_procedure_schema="",
            )
        )

    wb.close()
    return mappings


def load_reference_table_columns(excel_path: Path) -> dict[tuple[str, str], list[str]]:
    """Parse AU_MAO table column lists from the reference sheet."""
    wb = openpyxl.load_workbook(excel_path, read_only=True, data_only=True)
    if REFERENCE_SHEET not in wb.sheetnames:
        wb.close()
        return {}

    ws = wb[REFERENCE_SHEET]
    tables: dict[tuple[str, str], list[str]] = {}
    current_table: tuple[str, str] | None = None

    for row in ws.iter_rows(values_only=True):
        first = row[0]
        if isinstance(first, str) and first.startswith("dbo."):
            table_name = first.replace("dbo.", "")
            current_table = ("dbo", table_name)
            tables[current_table] = []
            continue
        if first == "COLUMN_NAME":
            continue
        if current_table and isinstance(first, str) and first not in ("COLUMN_NAME",):
            col = first.strip()
            if col:
                tables[current_table].append(col)

    wb.close()
    return tables
