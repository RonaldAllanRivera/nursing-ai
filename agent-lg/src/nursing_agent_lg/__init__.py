"""The handoff agent built with LangGraph, to compare with the one written by hand.

LangChain brings LangSmith, which sends every prompt and answer to an outside service when an
environment variable turns it on. Importing this package turns it off for the whole process and
for any program it starts, whatever the environment says.
"""

import os

import langsmith

for _name in (
    "LANGSMITH_TRACING",
    "LANGSMITH_TRACING_V2",
    "LANGCHAIN_TRACING",
    "LANGCHAIN_TRACING_V2",
):
    os.environ[_name] = "false"
# LangSmith remembers the variable's first reading, so a change made after that does nothing.
# This setting is read before the environment.
langsmith.configure(enabled=False)
