"""LLM-created tool: spreadsheet_io"""
from langchain_core.tools import StructuredTool
from pydantic import BaseModel, Field
import json, re, os, subprocess, datetime
from pathlib import Path
import httpx

class _Args(BaseModel):
    file_path: str = Field(description="")
    mode: str | None = Field(default=None, description="")
    rows_data: list | None = Field(default=None, description="")

def run(file_path, mode, rows_data):
    """Read or write CSV/XLSX files (csv/openpyxl); returns sheets and cell values/formulas."""
    import openpyxl
    import csv
    path = Path(file_path)
    if mode in (None, "read"):
        if path.suffix.lower() in (".xlsx", ".xlsm"):
            wb = openpyxl.load_workbook(path, data_only=False)
            sheets = {}
            for ws in wb.worksheets:
                rows = list(ws.iter_rows(values_only=True))
                sheets[ws.title] = [list(r) for r in rows]
            data = {"type":"xlsx","sheets": sheets}
        else:
            with open(path, newline="") as f:
                rows = list(csv.reader(f))
            data = {"type":"csv","sheets": {"Sheet1": rows}}
        result = data
    elif mode == "write_csv":
        import csv as _csv
        with open(file_path, "w", newline="") as f:
            _csv.writer(f).writerows(rows_data)
        result = {"written": file_path, "rows": len(rows_data)}
    elif mode == "write_xlsx":
        wb = openpyxl.Workbook()
        ws = wb.active
        ws.title = "Sheet1"
        for r in rows_data: ws.append(r)
        wb.save(file_path)
        result = {"written": file_path, "rows": len(rows_data)}
    return json.dumps(result, default=str)

tool = StructuredTool.from_function(
    func=run, name="spreadsheet_io",
    description="Read or write CSV/XLSX files (csv/openpyxl); returns sheets and cell values/formulas.",
    args_schema=_Args,
)
