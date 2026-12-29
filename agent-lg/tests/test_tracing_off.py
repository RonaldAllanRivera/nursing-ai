"""LangChain can send every prompt and answer to an outside service when an environment variable
says so. Importing this package must turn that off, whatever the environment holds.

Each case runs in its own process against a small server on this computer that stands in for the
service, so nothing is sent anywhere else.
"""

import os
import subprocess
import sys
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, HTTPServer
from threading import Thread

import pytest

ASKS_FOR_TRACING = {
    "LANGSMITH_TRACING": "true",
    "LANGSMITH_TRACING_V2": "true",
    "LANGCHAIN_TRACING": "true",
    "LANGCHAIN_TRACING_V2": "true",
    "LANGSMITH_API_KEY": "not-a-real-key",
    "LANGCHAIN_API_KEY": "not-a-real-key",
}
RUN_A_STEP = """
from langchain_core.runnables import RunnableLambda
from langchain_core.tracers.langchain import wait_for_all_tracers
assert RunnableLambda(lambda note: note + "!").invoke("[PATIENT_1] weak") == "[PATIENT_1] weak!"
wait_for_all_tracers()
"""
# The agent's own graph, with a tool call and an answer, on a scripted model.
RUN_THE_AGENT = """
import asyncio
from decimal import Decimal
from langchain_core.tracers.langchain import wait_for_all_tracers
from nursing_agent_lg.graph import run_agent
from nursing_core.agent.fakes import FakeToolbox, ScriptedAgentModel
from nursing_core.agent.tools import ToolName
from nursing_core.clock import SystemClock
from nursing_core.domain.agent import (
    AgentLimits, AgentMessage, AgentStop, AgentTurn, ToolCall, ToolOutcome,
)
from nursing_core.domain.handoff import ModelHandoffDraft
from nursing_core.domain.notes import GenerationInfo

spent = GenerationInfo(provider="fake", model="m", prompt_version="handoff-v1",
    input_tokens=1, output_tokens=1, cost_usd=Decimal(0), latency_ms=0)
draft = ModelHandoffDraft(situation=[], background=[], assessment=[], recommendation=[])
asks = ToolCall(id="t1", name=ToolName.SHIFT_NOTES, arguments={})
model = ScriptedAgentModel([
    AgentTurn(blocks=[{"type": "text", "text": "[PATIENT_1] weak"}], tool_calls=[asks],
              output=None, generation=spent),
    AgentTurn(blocks=[{"type": "text", "text": "done"}], tool_calls=[], output=draft,
              generation=spent),
])
toolbox = FakeToolbox({ToolName.SHIFT_NOTES: ToolOutcome("[PATIENT_1] weak")})
run = asyncio.run(run_agent(
    model, toolbox, AgentMessage(role="user", blocks=[{"type": "text", "text": "go"}]),
    prompt_version="handoff-v1", limits=AgentLimits(), clock=SystemClock(),
))
assert run.stop is AgentStop.DONE and len(toolbox.calls) == 1
wait_for_all_tracers()
"""


class Service:
    """Counts what arrives at the address the traces would go to."""

    def __init__(self) -> None:
        self.bodies: list[bytes] = []
        service = self

        class Handler(BaseHTTPRequestHandler):
            def _answer(self) -> None:
                length = int(self.headers.get("Content-Length", 0))
                service.bodies.append(self.rfile.read(length))
                self.send_response(200)
                self.send_header("Content-Length", "2")
                self.end_headers()
                self.wfile.write(b"{}")

            do_GET = do_POST = do_PATCH = _answer  # the names http.server looks for

            def log_message(self, format: str, *args: object) -> None:
                del format, args

        self._server = HTTPServer(("127.0.0.1", 0), Handler)
        self.address = f"http://127.0.0.1:{self._server.server_port}"
        self._thread = Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join()


@pytest.fixture
def service() -> Iterator[Service]:
    running = Service()
    yield running
    running.close()


def _run(code: str, service: Service) -> None:
    endpoints = {"LANGSMITH_ENDPOINT": service.address, "LANGCHAIN_ENDPOINT": service.address}
    env = {**os.environ, **ASKS_FOR_TRACING, **endpoints}
    done = subprocess.run(  # noqa: S603 - this Python, with the code written above
        [sys.executable, "-c", code], env=env, capture_output=True, text=True, timeout=60
    )
    assert done.returncode == 0, done.stderr


def test_without_this_package_the_environment_turns_tracing_on(service: Service) -> None:
    # The control: it shows that the stand-in would see a trace.
    _run(RUN_A_STEP, service)
    assert service.bodies


@pytest.mark.parametrize(
    "before",
    [
        pytest.param("", id="imported first"),
        # langsmith remembers the variable's first reading, so changing it later is not enough.
        pytest.param(
            "from langsmith.utils import tracing_is_enabled\nassert tracing_is_enabled()\n",
            id="imported after tracing was already on",
        ),
    ],
)
def test_langsmith_tracing_is_off_even_when_the_environment_asks(
    service: Service, before: str
) -> None:
    _run(before + "import nursing_agent_lg\n" + RUN_A_STEP, service)
    assert service.bodies == []


def test_programs_it_starts_do_not_trace_either(service: Service) -> None:
    child = f"subprocess.run([sys.executable, '-c', {RUN_A_STEP!r}], check=True)\n"
    _run("import subprocess, sys\nimport nursing_agent_lg\n" + child, service)
    assert service.bodies == []


def test_a_run_of_the_agent_sends_no_trace(service: Service) -> None:
    _run(RUN_THE_AGENT, service)
    assert service.bodies == []


def test_the_same_run_would_be_traced_with_tracing_back_on(service: Service) -> None:
    # The control: the stand-in does see the graph's own traces.
    back_on = "import langsmith, nursing_agent_lg\nlangsmith.configure(enabled=True)\n"
    _run(back_on + RUN_THE_AGENT, service)
    assert service.bodies
