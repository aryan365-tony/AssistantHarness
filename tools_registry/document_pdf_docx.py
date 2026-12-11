"""LLM-created tool: document_pdf_docx"""
from langchain_core.tools import StructuredTool
from pydantic import BaseModel, Field
import json, re, os, subprocess, datetime
from pathlib import Path
import httpx

class _Args(BaseModel):
    output_path: str = Field(description="")
    phrase: str = Field(description="")
    docx_path: str | None = Field(default=None, description="")

def run(output_path, phrase, docx_path):
    """Write a PDF with reportlab and a DOCX with python-docx, then extract text to verify a known phrase."""
    from pathlib import Path
    p = Path(pdf_path if False else output_path)
    from reportlab.pdfgen import canvas
    from reportlab.lib.pagesizes import letter
    c = canvas.Canvas(output_path, pagesize=letter)
    c.drawString(100, 750, phrase)
    c.save()
    import pypdf
    r = pypdf.PdfReader(output_path)
    txt = "".join(pg.extract_text() or "" for pg in r.pages)
    result = {"pdf": output_path, "text": txt, "phrase_found": phrase in txt}
    if docx_path:
        import docx
        d = docx.Document()
        d.add_paragraph(phrase)
        d.save(docx_path)
        d2 = docx.Document(docx_path)
        dtext = "\n".join(p.text for p in d2.paragraphs)
        result["docx"] = docx_path
        result["docx_text"] = dtext
        result["docx_phrase_found"] = phrase in dtext
    import json
    return json.dumps(result, default=str)

tool = StructuredTool.from_function(
    func=run, name="document_pdf_docx",
    description="Write a PDF with reportlab and a DOCX with python-docx, then extract text to verify a known phrase.",
    args_schema=_Args,
)
