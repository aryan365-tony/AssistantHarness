"""LLM-created tool: image_ocr"""
from langchain_core.tools import StructuredTool
from pydantic import BaseModel, Field
import json, re, os, subprocess, datetime
from pathlib import Path
import httpx

class _Args(BaseModel):
    image_path: str = Field(description="")
    phrase: str | None = Field(default=None, description="")

def run(image_path, phrase):
    """Pillow resize and Tesseract OCR; verify a resize and OCR a known phrase."""
    from PIL import Image
    import pytesseract
    img = Image.open(image_path)
    resized = img.resize((max(1,img.size[0]//2), max(1,img.size[1]//2)))
    resized.save(image_path.rsplit('.',1)[0] + "_small." + image_path.rsplit('.',1)[-1])
    text = pytesseract.image_to_string(img)
    import json
    return json.dumps({"original_size": img.size, "resized_size": resized.size, "ocr_text": text, "phrase_found": (phrase.lower() in text.lower()) if phrase else None})

tool = StructuredTool.from_function(
    func=run, name="image_ocr",
    description="Pillow resize and Tesseract OCR; verify a resize and OCR a known phrase.",
    args_schema=_Args,
)
