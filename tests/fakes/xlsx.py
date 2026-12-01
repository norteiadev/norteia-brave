"""Tiny .xlsx fixtures for tests, written with openpyxl.

``write_xlsx(path, {"Sheet": [[cell, ...], ...]})``: sheets in the given order; None and "" are
left empty (Excel omits empty cells, which is what the reader must survive).
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from openpyxl import Workbook


def write_xlsx(path: Path, sheets: dict[str, list[list[Any]]]) -> Path:
    wb = Workbook()
    wb.remove(wb.active)
    for name, rows in sheets.items():
        ws = wb.create_sheet(name)
        for row in rows:
            ws.append([None if v == "" else v for v in row])
    wb.save(path)
    return path
