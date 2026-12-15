"""Learning evidence (學習證據): the activity log, feedback and the researcher's xlsx export."""

import io

from openpyxl import Workbook

from app.repositories import Repositories


def export_workbook(repos: Repositories) -> bytes:
    """Every evidence table as one worksheet of an xlsx file."""
    wb = Workbook(write_only=True)
    for name in repos.export.sheets():
        names, rows = repos.export.rows(name)
        ws = wb.create_sheet(name)
        ws.append(names)
        for row in rows:
            ws.append(list(row))
    out = io.BytesIO()
    wb.save(out)
    return out.getvalue()
