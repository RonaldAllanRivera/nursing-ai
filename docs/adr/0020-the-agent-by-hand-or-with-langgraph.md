# 20. The handoff agent: a loop written by hand, or LangGraph

Date: 2026-12-29

## Status

Proposed, until the measured runs fill the results table.

## Context

At the end of a shift a nurse hands each patient over. The app drafts that handoff, and the result
is an unsigned draft for the nurse to check. One way to draft it is an agent: the model asks for
tools (reads of the shift's notes, the chart and a shorthand glossary), the code runs them, and this
repeats until the model writes the draft.

The agent is built twice: [a loop written by hand](../../core/src/nursing_core/agent/loop.py), and
[a graph in LangGraph](../../agent-lg/src/nursing_agent_lg/graph.py), a library that runs named
steps (nodes) and saves the state between them. Both use the same model interface, audited tools,
limits, prompt and result checks. The graph imports the loop's helpers, including the one that
words a tool's answer, to keep the framework the only difference.

## The comparison

### Code size

| File | All lines (`wc -l`) | Code lines |
|---|---|---|
| `core/src/nursing_core/agent/loop.py` | 155 | 120 |
| `agent-lg/src/nursing_agent_lg/graph.py` | 226 | 187 |

Code lines leave out blank lines, comment lines and docstrings. The two files are not like for like.
`loop.py` also holds helpers that the graph and the one-request drafting path reuse; its
`run_agent` function alone is 64 code lines. `graph.py` also holds resuming, which the loop lacks.

### Control: where a run stops

A run has four limits: 8 model calls, 60,000 tokens, $0.05 and 90 seconds by default. Both agents
ask the same function, `limit_reached`, before every model call: the loop at the top of its `while`,
the graph at the start of its `agent` node.

LangGraph also has a `recursion_limit`, a cap on how many steps a graph may take. It counts graph
steps, not model calls, and hitting it raises an error rather than naming which limit ended the run.
So it is only a backstop here, set to `2 * max_steps + 2`. Left unset, the installed version allows
10,007 steps by default (`langgraph/_internal/_config.py`), so it is no substitute for the
four limits.

### Testing: one contract test for both

[`test_graph.py`](../../agent-lg/tests/test_graph.py) gives both agents one scripted model and
compares the requests sent, the tool calls, the audit rows, the run and the checked draft. Most
other behaviour tests run once for each agent. Errors come out as the same exception; LangGraph adds
a note to it naming the node. One difference is left: an integer over 64 bits in a tool argument
raises `TypeError` when LangGraph saves its state, and the loop by hand carries on.

### Dependencies and install size

Measured on Linux x86_64 with Python 3.13 and uv 0.13.7, each into its own empty directory `DIR`,
from the lock file, with this repo's own packages left out:

```bash
UV_PROJECT_ENVIRONMENT=DIR uv sync --frozen --no-dev --no-install-workspace --package PACKAGE
ls -d DIR/lib/python3.13/site-packages/*.dist-info | wc -l
du -sk DIR/lib/python3.13/site-packages
```

| `PACKAGE` | Third-party packages | Size on disk |
|---|---|---|
| `nursing-core` | 29 | 81,628 KiB |
| `nursing-agent-lg` | 54 | 124,752 KiB |

The LangGraph package adds 25 packages and 43,124 KiB (about 42 MiB) over core alone. The app
installs more than core, `nursing-api`, which already has some of them. The same command, run with
`--package nursing-api` and then with `--package nursing-api --package nursing-agent-lg`, gives:

| Installed | Third-party packages | Size on disk |
|---|---|---|
| the app | 72 | 334,300 KiB |
| the app and the LangGraph package | 89 | 373,304 KiB |

So adding the graph to the app would add 17 packages and 39,004 KiB (about 38 MiB). Today the app's
image holds none of LangGraph, LangChain or LangSmith, and
[a test](../../tests/repo/test_workspace.py) keeps it so.

### Tracing that must be forced off

LangChain, which LangGraph builds on, requires LangSmith. LangSmith can send every prompt and answer
to an outside service when an environment variable says so. Importing the package
[turns it off](../../agent-lg/src/nursing_agent_lg/__init__.py) for the whole process and the
programs it starts, and [a test](../../agent-lg/tests/test_tracing_off.py) checks it against a local
stand-in for the service. The loop by hand has nothing of this kind to switch off.

### Checkpoints: resuming after a failed call

A checkpoint is the state saved between two nodes. With one, a run that failed on its third model
call can go on from there without repeating the first two, and its deadline still counts from the
first start. The loop by hand keeps none, so it has to start again.

The grain is a node, not a tool call. All the tool calls of one model turn run in one node, so when
the second tool fails, resuming runs the first one again and writes it a second audit row. A test
in [test_graph.py](../../agent-lg/tests/test_graph.py) pins this, and the docstring at the top of
[graph.py](../../agent-lg/src/nursing_agent_lg/graph.py) states the rule.

Here the checkpoint is in memory and dropped when the run returns. The app doesn't resume runs.
Resuming after a restart would need a saver that stores checkpoints outside the process, and this
repo installs none. It would also have to keep the run's redaction session (which maps identifiers
to placeholders), because that lives outside the graph's state.

### Pausing for approval

LangGraph's `interrupt` stops a graph inside a node, hands a value to the caller and waits for an
answer. It needs a checkpointer, and on resume the node runs again from its start. So an approval
asked between two tool calls would repeat the first; it belongs before any call, or in a node of its
own.

The loop by hand would need that built: save the messages, the pending turn, the calls, documents,
usage, step count and start time, then add a way back into the loop from that point. Neither agent
pauses today, because no tool changes the chart.

## Results

The four ways of drafting compared (the arms) are described in
[docs/evals/handoffs.md](../evals/handoffs.md), which will hold the measured runs:

| Arm | Fact recall | Critical misses | Cost per handoff | Median seconds | Steps |
|---|---|---|---|---|---|
| **notes**: the shift's notes, one request | to be measured | to be measured | to be measured | to be measured | to be measured |
| **packed**: notes and chart, one request | to be measured | to be measured | to be measured | to be measured | to be measured |
| **hand**: the loop written by hand | to be measured | to be measured | to be measured | to be measured | to be measured |
| **langgraph**: the same agent as a graph | to be measured | to be measured | to be measured | to be measured | to be measured |

The seconds are the model's own time only; the time of the tools and the framework isn't in it.

The two agents send the same requests when the model answers the same way. A live model doesn't
always, so read a gap between their rows against how much one arm varies between repeats.

## Decision

**The app keeps the loop by hand.** The flow is short: ask the model, run its tools, repeat. A run
asks the model nothing more once it has taken 90 seconds or spent $0.05 (the defaults), so starting
again costs little, and no step waits for a person. The graph would add 17 packages to the app and a
tracing switch to guard, for resuming that the app doesn't use.

**LangGraph would be the better choice** when one of these holds:

- a run is long or costly enough that repeating its finished calls after a failure matters;
- a run must pause for a person's approval, above all before a tool that writes;
- the flow grows branches, parallel steps or several agents, and the loop stops being easy to read.

## Consequences

- The agent exists twice. A change to the loop needs the same change in the graph, and the contract
  test fails if the two drift apart on what it compares.
- The graph leans on the loop's helpers in core, so a change to one of them changes both agents.
- LangGraph stays a tool for the comparison and the evals. Its versions are pinned, and an upgrade
  has to pass the contract and tracing tests.
- A later tool that writes would reopen this decision, together with where an approval is asked.
