"""LLM-created tool: data_analysis"""
from langchain_core.tools import StructuredTool
from pydantic import BaseModel, Field
import json, re, os, subprocess, datetime
from pathlib import Path
import httpx

class _Args(BaseModel):
    csv_path: str = Field(description="")
    agg: str | None = Field(default=None, description="")
    agg_cols: str | None = Field(default=None, description="")
    chart_path: str | None = Field(default=None, description="")
    chart_x: str | None = Field(default=None, description="")
    chart_y: str | None = Field(default=None, description="")
    chart_title: str | None = Field(default=None, description="")

def run(csv_path, agg, agg_cols, chart_path, chart_x, chart_y, chart_title):
    """Analyze a CSV with pandas and optionally render a matplotlib chart."""
    import pandas as pd
    from pathlib import Path
    p = Path(csv_path)
    df = pd.read_csv(p)
    result = {"shape": list(df.shape), "columns": list(df.columns)}
    if (agg or "mean").startswith("mean"):
        for col in (agg_cols.split(",") if agg_cols else df.select_dtypes("number").columns):
            result[f"mean_{col}"] = float(df[col.strip()].mean())
    elif (agg or "mean") == "sum":
        for col in (agg_cols.split(",") if agg_cols else df.select_dtypes("number").columns):
            result[f"sum_{col}"] = float(df[col.strip()].sum())
    elif (agg or "mean") == "group_mean":
        result["group_mean"] = df.groupby(agg_cols.split(",")[0]).select_dtypes("number").mean().to_dict()
    if chart_path:
        import matplotlib
        matplotlib.use("Agg")
        import matplotlib.pyplot as plt
        numeric = df.select_dtypes("number")
        plt.figure(figsize=(6,4))
        if chart_x and chart_y:
            plt.plot(df[chart_x], df[chart_y])
        else:
            plt.bar(numeric.columns, numeric.mean())
        plt.title(chart_title or "chart")
        plt.tight_layout()
        plt.savefig(chart_path)
        result["chart"] = chart_path
    import json
    return json.dumps(result, indent=2, default=str)

tool = StructuredTool.from_function(
    func=run, name="data_analysis",
    description="Analyze a CSV with pandas and optionally render a matplotlib chart.",
    args_schema=_Args,
)
