"""Learning evidence (#10): the activity log, 「這裡不符合實際」 feedback and the xlsx export, at the business-operation seam."""

import io

import openpyxl

from app.services.evidence import export_workbook

SHEETS = [
    "movements", "documents", "document_lines", "items",
    "gtin_bindings", "photos", "activity_log", "feedback",
]


def load(repos):
    return openpyxl.load_workbook(io.BytesIO(export_workbook(repos)))


def sheet_rows(wb, name):
    """The sheet as a list of dicts keyed by its header row."""
    rows = list(wb[name].iter_rows(values_only=True))
    return [dict(zip(rows[0], r)) for r in rows[1:]]


def test_export_has_the_eight_sheets_in_order_even_when_empty(repos):
    wb = load(repos)
    assert wb.sheetnames == SHEETS
    for name in SHEETS:
        assert wb[name].max_row >= 1  # a header row at least
