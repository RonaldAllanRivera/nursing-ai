# ruff: noqa: ASYNC240
"""The two ways to start the server: over standard input, and on this computer's own address."""

import asyncio
import json
import logging
import os
import sys
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx2
import mcp_types
import pytest
from mcp.client.streamable_http import streamable_http_client
from nursing_core.agent.tools import TOOL_SPECS
from nursing_core.clock import FixedClock, SystemClock
from nursing_core.domain.shifts import shift_choices
from nursing_core.storage.grants import IssuedGrant, PgGrantRepository
from nursing_mcp.__main__ import main
from nursing_mcp.http import HOST, make_server
from nursing_mcp.server import build_server
from nursing_mcp.toolboxes import ToolboxOpener
from sqlalchemy.ext.asyncio import AsyncEngine

import mcp

pytestmark = pytest.mark.asyncio

PH_RECORD = "SYN-PH-0012"
US_RECORD = "SYN-US-0004"
JSON_HEADERS = {
    "Accept": "application/json, text/event-stream",
    "Content-Type": "application/json",
}
INITIALIZE: dict[str, Any] = {
    "jsonrpc": "2.0",
    "id": 1,
    "method": "initialize",
    "params": {
        "protocolVersion": "2025-06-18",
        "capabilities": {},
        "clientInfo": {"name": "test", "version": "0"},
    },
}


async def issue(
    engine: AsyncEngine, clock: FixedClock | SystemClock, who: str, record: str
) -> IssuedGrant:
    repo = PgGrantRepository(engine, clock)
    target = await repo.prepare(who, record)
    shift = shift_choices(clock.now(), target.facility)[1]
    return await repo.issue(target.user.id, target.encounter_id, shift, 4)


@dataclass
class Running:
    base: str
    sockets: list[tuple[str, int]]

    @property
    def url(self) -> str:
        return f"{self.base}/mcp"


@asynccontextmanager
async def running(engine: AsyncEngine, clock: FixedClock) -> AsyncGenerator[Running]:
    server = make_server(engine, clock, 0)
    task = asyncio.create_task(server.serve())
    try:
        while not server.started:
            assert not task.done(), "the server stopped before it started"
            await asyncio.sleep(0.01)
        sockets = [
            (name[0], name[1])
            for listener in server.servers
            for sock in listener.sockets
            for name in [sock.getsockname()]
        ]
        yield Running(f"http://{HOST}:{sockets[0][1]}", sockets)
    finally:
        server.should_exit = True
        await task


def bearer(token: str) -> httpx2.AsyncClient:
    return httpx2.AsyncClient(headers={"Authorization": f"Bearer {token}"})


@asynccontextmanager
async def client_for(url: str, token: str) -> AsyncGenerator[mcp.Client]:
    async with bearer(token) as http:
        transport = streamable_http_client(url, http_client=http)
        async with mcp.Client(transport) as client:
            yield client


def text_of(result: mcp_types.CallToolResult) -> str:
    assert len(result.content) == 1
    block = result.content[0]
    assert isinstance(block, mcp_types.TextContent)
    return block.text


async def test_http_without_a_token_is_401(engine: AsyncEngine, clock: FixedClock) -> None:
    issued = await issue(engine, clock, "SN", PH_RECORD)
    async with running(engine, clock) as server, httpx2.AsyncClient() as http:
        none = await http.post(server.url, json=INITIALIZE, headers=JSON_HEADERS)
        wrong = await http.post(
            server.url,
            json=INITIALIZE,
            headers={**JSON_HEADERS, "Authorization": "Bearer not-a-grant"},
        )
        not_bearer = await http.post(
            server.url,
            json=INITIALIZE,
            headers={**JSON_HEADERS, "Authorization": f"Basic {issued.token}"},
        )
        right = await http.post(
            server.url,
            json=INITIALIZE,
            headers={**JSON_HEADERS, "Authorization": f"Bearer {issued.token}"},
        )
    assert [none.status_code, wrong.status_code, not_bearer.status_code] == [401, 401, 401]
    assert right.status_code == 200
    assert issued.token not in not_bearer.text


async def test_http_refuses_an_ended_grant(engine: AsyncEngine, clock: FixedClock) -> None:
    issued = await issue(engine, clock, "SN", PH_RECORD)
    async with running(engine, clock) as server, httpx2.AsyncClient() as http:
        headers = {**JSON_HEADERS, "Authorization": f"Bearer {issued.token}"}
        before = await http.post(server.url, json=INITIALIZE, headers=headers)
        await PgGrantRepository(engine, clock).revoke(issued.grant.id)
        after = await http.post(server.url, json=INITIALIZE, headers=headers)
    assert (before.status_code, after.status_code) == (200, 401)


async def test_http_refuses_a_foreign_host_header(engine: AsyncEngine, clock: FixedClock) -> None:
    issued = await issue(engine, clock, "SN", PH_RECORD)
    async with running(engine, clock) as server, httpx2.AsyncClient() as http:
        headers = {**JSON_HEADERS, "Authorization": f"Bearer {issued.token}"}
        foreign = await http.post(
            server.url, json=INITIALIZE, headers={**headers, "Host": "evil.example"}
        )
        local = await http.post(
            server.url,
            json=INITIALIZE,
            headers={**headers, "Host": f"localhost:{server.sockets[0][1]}"},
        )
    assert foreign.status_code == 421
    assert local.status_code == 200


async def test_http_never_listens_beyond_this_computer(
    engine: AsyncEngine, clock: FixedClock, capsys: pytest.CaptureFixture[str]
) -> None:
    async with running(engine, clock) as server:
        assert server.sockets
        assert {host for host, _ in server.sockets} == {"127.0.0.1"}
    assert HOST == "127.0.0.1"
    for argv in (["http", "--port", "0", "--host", "192.168.1.5"], ["http", "--host", "::"]):
        assert main(argv) == 2
    err = capsys.readouterr().err
    assert err.count("\n") == 2
    assert "--host" in err


async def test_http_lists_the_tools_and_calls_one(engine: AsyncEngine, clock: FixedClock) -> None:
    issued = await issue(engine, clock, "SN", PH_RECORD)
    async with running(engine, clock) as server, client_for(server.url, issued.token) as client:
        listed = (await client.list_tools()).tools
        result = await client.call_tool("patient_summary", {})
    assert [tool.name for tool in listed] == [name.value for name in TOOL_SPECS]
    assert not result.is_error
    assert text_of(result).startswith("<source")


async def test_each_http_call_answers_for_its_own_grant(
    engine: AsyncEngine, clock: FixedClock, token_file: Path
) -> None:
    ph = await issue(engine, clock, "SN", PH_RECORD)
    us = await issue(engine, clock, "EC", US_RECORD)
    # The token file names the other patient's grant; HTTP must ignore it.
    token_file.parent.mkdir(parents=True, exist_ok=True)
    token_file.write_text(us.token)
    opener = ToolboxOpener(engine, clock)
    expected: dict[str, str] = {}
    for label, grant in (("ph", ph), ("us", us)):
        async with mcp.Client(build_server(opener, lambda t=grant.token: t)) as direct:
            expected[label] = text_of(await direct.call_tool("patient_summary", {}))
    assert expected["ph"] != expected["us"]

    async with (
        running(engine, clock) as server,
        client_for(server.url, ph.token) as ph_client,
        client_for(server.url, us.token) as us_client,
    ):
        seen: list[tuple[str, str]] = []
        for label, client in (("ph", ph_client), ("us", us_client), ("ph", ph_client)):
            seen.append((label, text_of(await client.call_tool("patient_summary", {}))))
        together = await asyncio.gather(
            *(
                client.call_tool("patient_summary", {})
                for client in (ph_client, us_client, us_client, ph_client)
            )
        )
    assert all(text == expected[label] for label, text in seen)
    assert [text_of(r) for r in together] == [
        expected["ph"],
        expected["us"],
        expected["us"],
        expected["ph"],
    ]


async def test_a_session_cannot_be_reused_with_another_grants_token(
    engine: AsyncEngine, clock: FixedClock
) -> None:
    ph = await issue(engine, clock, "SN", PH_RECORD)
    us = await issue(engine, clock, "EC", US_RECORD)
    async with running(engine, clock) as server, httpx2.AsyncClient() as http:
        opened = await http.post(
            server.url,
            json=INITIALIZE,
            headers={**JSON_HEADERS, "Authorization": f"Bearer {ph.token}"},
        )
        session = opened.headers["mcp-session-id"]
        listing = {"jsonrpc": "2.0", "id": 2, "method": "tools/list"}
        same = await http.post(
            server.url,
            json=listing,
            headers={
                **JSON_HEADERS,
                "Authorization": f"Bearer {ph.token}",
                "Mcp-Session-Id": session,
            },
        )
        other = await http.post(
            server.url,
            json=listing,
            headers={
                **JSON_HEADERS,
                "Authorization": f"Bearer {us.token}",
                "Mcp-Session-Id": session,
            },
        )
    assert (opened.status_code, same.status_code, other.status_code) == (200, 200, 404)


# Test-only hook, put on PYTHONPATH as `sitecustomize`: a library that prints. One print runs when
# `nursing_core.db` is imported (start-up), one when a tool call opens its toolbox (serving), and
# neither is flushed.
STRAY_HOOK = """
import builtins, sys

_import = builtins.__import__
_done = set()

def _hooked(name, *args, **kwargs):
    module = _import(name, *args, **kwargs)
    if name == "nursing_core.db" and "db" not in _done:
        _done.add("db")
        print("STRAY-AT-STARTUP")
    if name == "nursing_mcp.toolboxes" and "tb" not in _done:
        _done.add("tb")
        opener = sys.modules["nursing_mcp.toolboxes"].ToolboxOpener
        call = opener.__call__
        async def noisy(self, token):
            print("STRAY-WHILE-SERVING")
            return await call(self, token)
        opener.__call__ = noisy
    return module

builtins.__import__ = _hooked
"""


@dataclass
class Wire:
    out: str
    err: str
    returncode: int | None


async def stdio_conversation(
    engine: AsyncEngine, database_url: str, token_file: Path, tmp_path: Path, hook: bool = False
) -> Wire:
    """Starts `python -m nursing_mcp stdio` with a real grant and talks to it."""
    issued = await issue(engine, SystemClock(), "SN", PH_RECORD)
    token_file.parent.mkdir(parents=True, exist_ok=True)
    token_file.write_text(issued.token)
    messages: list[dict[str, Any]] = [
        INITIALIZE,
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
        {
            "jsonrpc": "2.0",
            "id": 3,
            "method": "tools/call",
            "params": {"name": "patient_summary", "arguments": {}},
        },
    ]
    env = {
        **os.environ,
        "DATABASE_URL": database_url,
        "NURSING_MCP_TOKEN_FILE": str(token_file),
        "LOG_LEVEL": "debug",
    }
    if hook:
        (tmp_path / "sitecustomize.py").write_text(STRAY_HOOK)
        env["PYTHONPATH"] = os.pathsep.join([str(tmp_path), *filter(None, [env.get("PYTHONPATH")])])
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        "-m",
        "nursing_mcp",
        "stdio",
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        env=env,
    )
    stdin, stdout, stderr = process.stdin, process.stdout, process.stderr
    assert stdin is not None
    assert stdout is not None
    assert stderr is not None
    stderr_task = asyncio.create_task(stderr.read())
    answers: list[str] = []

    async def converse() -> None:
        for message in messages:
            stdin.write((json.dumps(message) + "\n").encode())
            await stdin.drain()
            if "id" in message:  # wait for the answer: closing the input ends the connection
                answers.append((await stdout.readline()).decode())
        stdin.close()

    await asyncio.wait_for(converse(), timeout=60)
    rest = await asyncio.wait_for(stdout.read(), timeout=60)
    await asyncio.wait_for(process.wait(), timeout=60)
    err = (await stderr_task).decode()
    out = "".join(answers) + rest.decode()
    assert issued.token not in out + err
    return Wire(out, err, process.returncode)


def assert_protocol_only(wire: Wire) -> dict[int, dict[str, Any]]:
    """Every standard-output line is a JSON-RPC 2.0 message; returns them by id."""
    lines = wire.out.splitlines()
    assert lines, wire.err
    parsed = [json.loads(line) for line in lines]
    assert all(message["jsonrpc"] == "2.0" for message in parsed), wire.out
    by_id = {message["id"]: message for message in parsed if "id" in message}
    assert set(by_id) == {1, 2, 3}
    assert len(by_id[2]["result"]["tools"]) == len(TOOL_SPECS)
    assert "result" in by_id[3], (by_id[3], wire.err)
    assert by_id[3]["result"]["isError"] is False
    assert by_id[3]["result"]["content"][0]["text"].startswith("<source")
    return by_id


async def test_stdio_prints_only_protocol_messages(
    engine: AsyncEngine, database_url: str, token_file: Path, tmp_path: Path
) -> None:
    wire = await stdio_conversation(engine, database_url, token_file, tmp_path)
    assert_protocol_only(wire)
    assert wire.err.strip(), "debug logging should have written something to standard error"
    assert wire.returncode == 0


async def test_a_stray_print_while_serving_goes_to_standard_error(
    engine: AsyncEngine, database_url: str, token_file: Path, tmp_path: Path
) -> None:
    wire = await stdio_conversation(engine, database_url, token_file, tmp_path, hook=True)
    assert_protocol_only(wire)
    assert "STRAY-WHILE-SERVING" not in wire.out
    assert "STRAY-WHILE-SERVING" in wire.err
    assert wire.returncode == 0


async def test_a_stray_print_at_start_up_goes_to_standard_error(
    engine: AsyncEngine, database_url: str, token_file: Path, tmp_path: Path
) -> None:
    wire = await stdio_conversation(engine, database_url, token_file, tmp_path, hook=True)
    assert_protocol_only(wire)
    assert "STRAY-AT-STARTUP" not in wire.out
    assert "STRAY-AT-STARTUP" in wire.err


async def test_stdio_without_a_database_address_is_one_line_on_stderr() -> None:
    env = {k: v for k, v in os.environ.items() if k != "DATABASE_URL"}
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        "-m",
        "nursing_mcp",
        "stdio",
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        env=env,
    )
    out, err = await asyncio.wait_for(process.communicate(), timeout=60)
    assert (out, process.returncode) == (b"", 2)
    assert err.decode().strip() == "DATABASE_URL is not set"


async def test_a_failing_grant_check_is_a_bare_503_and_logs_only_the_type(
    engine: AsyncEngine,
    clock: FixedClock,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    issued = await issue(engine, clock, "SN", PH_RECORD)

    async def failing(self: PgGrantRepository, token: str) -> None:
        raise RuntimeError(f"select ... where token_hash = 'hunter2' db.internal.example {token}")

    monkeypatch.setattr(PgGrantRepository, "find", failing)
    with caplog.at_level(logging.DEBUG):
        async with running(engine, clock) as server, httpx2.AsyncClient() as http:
            response = await http.post(
                server.url,
                json=INITIALIZE,
                headers={**JSON_HEADERS, "Authorization": f"Bearer {issued.token}"},
            )
    assert response.status_code == 503
    for secret in ("hunter2", "db.internal.example", issued.token, "RuntimeError"):
        assert secret not in response.text
    logged = " ".join(record.getMessage() for record in caplog.records)
    assert "RuntimeError" in logged
    assert "hunter2" not in logged
    assert issued.token not in logged
    assert not any(record.exc_info for record in caplog.records)
