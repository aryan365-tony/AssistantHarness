"""LLM-created tool: word_count"""
from langchain_core.tools import StructuredTool
from pydantic import BaseModel, Field
import json, re, os, subprocess, datetime
from pathlib import Path
import httpx

class _Args(BaseModel):
    text: str = Field(description="The text to count words in.")

def run(text):
    """Count the number of words in a given text."""
    words = text.split()
    return str(len(words))

tool = StructuredTool.from_function(
    func=run, name="word_count",
    description="Count the number of words in a given text.",
    args_schema=_Args,
)
