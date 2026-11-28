"""Test plugin: adds a greeting tool."""
from langchain_core.tools import StructuredTool
from pydantic import BaseModel, Field

PLUGIN_INFO = {"name": "test_plugin", "description": "Adds a greeting tool"}

class GreetArgs(BaseModel):
    name: str = Field(description="Name to greet")

def greet(name: str) -> str:
    """Greet someone by name."""
    return f"Hello, {name}! Welcome to the harness."

def register(registry, ctx):
    tool = StructuredTool.from_function(
        func=greet, name="greet",
        description="Greet someone by name.",
        args_schema=GreetArgs,
    )
    registry.register(tool)
