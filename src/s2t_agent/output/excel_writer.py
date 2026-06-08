"""Write source-to-target mappings to structured Excel."""

from __future__ import annotations

from pathlib import Path

from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter

from s2t_agent.models import S2TMappingRow

HEADERS = [
    ("Target Database", "target_database"),
    ("Target Region", "target_region"),
    ("Target Schema", "target_schema"),
    ("Target Object", "target_object"),
    ("Target Column", "target_column"),
    ("Target Data Type", "target_data_type"),
    ("Source Database", "source_database"),
    ("Source Region", "source_region"),
    ("Source Schema", "source_schema"),
    ("Source Object", "source_object"),
    ("Source Column", "source_column"),
    ("Source Data Type", "source_data_type"),
    ("Source System", "source_system"),
    ("Lineage Path", "lineage_path"),
    ("Transformation Logic", "transformation_logic"),
    ("Load Procedure", "load_procedure"),
    ("Load Procedure Schema", "load_procedure_schema"),
    ("Layer Hops", "layer_hops"),
    ("Vault Layer", "vault_layer"),
    ("Notes", "notes"),
    ("Confidence", "confidence"),
    ("Migration Target Schema", "migration_target_schema"),
    ("Migration Target Object", "migration_target_object"),
    ("Migration Target Column", "migration_target_column"),
    ("Migration Notes", "migration_notes"),
]

HEADER_FILL = PatternFill("solid", fgColor="1F4E79")
HEADER_FONT = Font(color="FFFFFF", bold=True)


def create_template(path: Path) -> None:
    """Create an empty S2T Excel template with headers."""
    path.parent.mkdir(parents=True, exist_ok=True)
    wb = Workbook()
    ws = wb.active
    ws.title = "S2T Mapping"
    for col_idx, (header, _) in enumerate(HEADERS, start=1):
        cell = ws.cell(row=1, column=col_idx, value=header)
        cell.fill = HEADER_FILL
        cell.font = HEADER_FONT
        cell.alignment = Alignment(wrap_text=True, vertical="center")
        ws.column_dimensions[get_column_letter(col_idx)].width = max(16, len(header) + 2)
    ws.freeze_panes = "A2"
    wb.save(path)


def append_rows(path: Path, rows: list[S2TMappingRow]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        from openpyxl import load_workbook

        wb = load_workbook(path)
        ws = wb["S2T Mapping"]
    else:
        create_template(path)
        from openpyxl import load_workbook

        wb = load_workbook(path)
        ws = wb["S2T Mapping"]

    start_row = ws.max_row + 1
    for row_idx, row in enumerate(rows, start=start_row):
        for col_idx, (_, field) in enumerate(HEADERS, start=1):
            value = getattr(row, field, "")
            ws.cell(row=row_idx, column=col_idx, value=value)
            ws.cell(row=row_idx, column=col_idx).alignment = Alignment(wrap_text=True, vertical="top")
    wb.save(path)


def write_rows(path: Path, rows: list[S2TMappingRow], sheet_name: str = "S2T Mapping") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    wb = Workbook()
    ws = wb.active
    ws.title = sheet_name
    for col_idx, (header, _) in enumerate(HEADERS, start=1):
        cell = ws.cell(row=1, column=col_idx, value=header)
        cell.fill = HEADER_FILL
        cell.font = HEADER_FONT
        ws.column_dimensions[get_column_letter(col_idx)].width = max(16, len(header) + 2)
    for row_idx, row in enumerate(rows, start=2):
        for col_idx, (_, field) in enumerate(HEADERS, start=1):
            ws.cell(row=row_idx, column=col_idx, value=getattr(row, field, ""))
    ws.freeze_panes = "A2"
    wb.save(path)
