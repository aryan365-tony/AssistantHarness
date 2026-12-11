"""LLM-created tool: pptx_tool"""
from langchain_core.tools import StructuredTool
from pydantic import BaseModel, Field
import json, re, os, subprocess, datetime
from pathlib import Path
import httpx

class _Args(BaseModel):
    input_path: str | None = Field(default=None, description="")
    out_path: str = Field(description="")
    title: str | None = Field(default=None, description="")
    add_title: bool | None = Field(default=None, description="")

def run(input_path, out_path, title, add_title):
    """Create/edit PPTX with python-pptx; add a slide and verify content."""
    from pptx import Presentation
    from pptx.util import Inches
    prs = Presentation(input_path) if input_path else Presentation()
    if add_title:
        slide = prs.slides.add_slide(prs.slide_layouts[5])
        if title:
            tx = slide.shapes.title
            if tx is None:
                # fallback: add textbox
                tx = slide.shapes.add_textbox(Inches(1), Inches(1), Inches(8), Inches(1)).text_frame
                tx.text = title
            else:
                tx.text = title
    if out_path:
        prs.save(out_path)
    prs2 = Presentation(out_path or input_path)
    texts = []
    for i, slide in enumerate(prs2.slides):
        for shape in slide.shapes:
            if shape.has_text_frame:
                texts.append({"slide": i+1, "text": shape.text_frame.text})
    import json
    return json.dumps({"slides": len(prs2.slides.__iter__.__self__._sldIdLst) if False else len(list(prs2.slides)), "texts": texts}, default=str)

tool = StructuredTool.from_function(
    func=run, name="pptx_tool",
    description="Create/edit PPTX with python-pptx; add a slide and verify content.",
    args_schema=_Args,
)
